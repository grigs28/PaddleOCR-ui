"""中心租约客户端契约测试（Task 2）。

固定要求：
- acquire body 精确为 ``{domain,gpus,workers,ttl_s,wait_s}``，``gpus=[settings.gpu]``。
- 200 解析 ``lease_id/epoch/server_id/gpus/workers/expires_at``；``expires_at`` 为 Unix 秒（int/float）。
- renew/release 回传同一 ``lease_id/epoch/domain``。
- 中心错误读取 ``detail``，401/403/404/409/504 绝不伪装成功。
- 复用同一 lease 只返回信息，不设置“独占”标志。
- 真实写动作必须经过统一动作闸门。
"""

import json
import os
import unittest
from unittest import mock

import httpx

from controller.actions import ActionDenied, ActionGate
from controller.config import ControllerSettings
from controller.lease import (
    MAX_RESPONSE_BYTES,
    LeaseClient,
    LeaseConflict,
    LeaseError,
    LeaseInfo,
    LeaseProtocolError,
    LeaseWaitTimeout,
)

LEASE_PAYLOAD = {
    "lease_id": "lease-abc",
    "epoch": 7,
    "server_id": "server-71",
    "gpus": [0],
    "workers": 1,
    "expires_at": 1765500000,
}


def make_settings(**overrides) -> ControllerSettings:
    values = {"enabled": True, "dry_run": False, "takeover": True}
    values.update(overrides)
    with mock.patch.dict(os.environ, {}, clear=True):
        return ControllerSettings(**values)


def make_lease(**overrides) -> LeaseInfo:
    values = {
        "lease_id": "lease-abc",
        "epoch": 7,
        "server_id": "server-71",
        "gpus": [0],
        "workers": 1,
        "expires_at": 1765500000,
    }
    values.update(overrides)
    return LeaseInfo(**values)


class ChunkedStream(httpx.AsyncByteStream):
    """可观测的分块响应流：统计已消费块数并记录 close。"""

    def __init__(self, chunks):
        self._chunks = chunks
        self.yielded = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            self.yielded += 1
            yield chunk

    async def aclose(self):
        self.closed = True


class RecordingHttp:
    """记录 build_request 参数（含逐请求 timeout），不经过真实网络。"""

    def __init__(self, responses):
        self.requests: list[dict] = []
        self._responses = responses

    def build_request(self, method: str, url: str, **kwargs):
        record = {"method": method, "url": url, **kwargs}
        self.requests.append(record)
        return record

    async def send(self, request, **kwargs) -> httpx.Response:
        key = request["url"].rsplit("/", 1)[-1]
        return self._responses[key]()


class AcquireContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_acquire_posts_exact_body_and_parses_lease(self):
        seen = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)

        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(request.url.path, "/api/cluster/lease/acquire")
        self.assertEqual(
            json.loads(request.content),
            {
                "domain": "PADDLEOCR",
                "gpus": [0],
                "workers": 1,
                "ttl_s": 3600,
                "wait_s": 600,
            },
        )
        self.assertEqual(
            lease,
            LeaseInfo(
                lease_id="lease-abc",
                epoch=7,
                server_id="server-71",
                gpus=[0],
                workers=1,
                expires_at=1765500000,
            ),
        )
        self.assertIsInstance(lease.expires_at, int)
        self.assertFalse(hasattr(lease, "exclusive"))

    async def test_acquire_wraps_httpx_timeouts_as_retryable_lease_error(self):
        for error in (
            httpx.ConnectTimeout("connect timed out"),
            httpx.ReadTimeout("read timed out"),
            httpx.ConnectError("connection refused"),
        ):
            with self.subTest(error=type(error).__name__):

                def handler(request: httpx.Request, exc=error) -> httpx.Response:
                    raise exc

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = LeaseClient(
                        make_settings(),
                        "https://center.example",
                        client=http,
                    )
                    with self.assertRaises(LeaseError) as raised:
                        await client.acquire(600)
                    self.assertNotIsInstance(raised.exception, LeaseProtocolError)

    async def test_acquire_clamps_wait_to_configured_chunk(self):
        bodies = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            await client.acquire(99999)

        self.assertEqual(bodies[0]["wait_s"], 600)

    async def test_acquire_wait_never_exceeds_600_even_if_chunk_larger(self):
        bodies = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(lease_wait_chunk_s=700),
                "https://center.example",
                client=http,
            )
            await client.acquire(99999)

        self.assertEqual(bodies[0]["wait_s"], 600)

    async def test_acquire_uses_configured_gpu_as_single_element(self):
        bodies = []

        def handler(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            return httpx.Response(200, json=dict(LEASE_PAYLOAD, gpus=[2]))

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(gpu=2), "https://center.example", client=http
            )
            await client.acquire(600)

        self.assertEqual(bodies[0]["gpus"], [2])
        self.assertEqual(bodies[0]["workers"], 1)

    async def test_shared_lease_response_is_not_an_exclusivity_marker(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(10)

        self.assertIsInstance(lease, LeaseInfo)
        self.assertNotIn("exclusive", lease.__dataclass_fields__)
        self.assertNotIn("owner", lease.__dataclass_fields__)


class RenewReleaseContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_renew_and_release_echo_same_identity(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            requests.append((request.url.path, body))
            if request.url.path.endswith("/acquire"):
                return httpx.Response(200, json=LEASE_PAYLOAD)
            if request.url.path.endswith("/renew"):
                payload = dict(LEASE_PAYLOAD, expires_at=1765503600)
                return httpx.Response(200, json=payload)
            return httpx.Response(204)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)
            renewed = await client.renew(lease)
            released = await client.release(renewed)

        self.assertIsNone(released)
        paths = [path for path, _body in requests]
        self.assertEqual(
            paths,
            [
                "/api/cluster/lease/acquire",
                "/api/cluster/lease/renew",
                "/api/cluster/lease/release",
            ],
        )
        for path, body in requests[1:]:
            with self.subTest(path=path):
                self.assertEqual(body["domain"], "PADDLEOCR")
                self.assertEqual(body["lease_id"], "lease-abc")
                self.assertEqual(body["epoch"], 7)
        self.assertEqual(requests[1][1]["ttl_s"], 3600)
        self.assertEqual(renewed.expires_at, 1765503600)
        self.assertEqual(renewed.lease_id, lease.lease_id)
        self.assertEqual(renewed.epoch, lease.epoch)

    async def test_renew_identity_mismatch_is_protocol_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/renew"):
                return httpx.Response(
                    200, json=dict(LEASE_PAYLOAD, lease_id="other-lease")
                )
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)
            with self.assertRaises(LeaseProtocolError):
                await client.renew(lease)

        # 失败不改变调用方持有的租约信息。
        self.assertEqual(lease.lease_id, "lease-abc")
        self.assertEqual(lease.expires_at, 1765500000)

    async def test_renew_accepts_only_ok_and_expires_at(self):
        """上游 renew 实际只返回 ok/expires_at；其余字段沿用 acquire。"""

        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/renew"):
                return httpx.Response(
                    200, json={"ok": True, "expires_at": 1765503600}
                )
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)
            renewed = await client.renew(lease)

        self.assertEqual(renewed.lease_id, "lease-abc")
        self.assertEqual(renewed.epoch, 7)
        self.assertEqual(renewed.server_id, "server-71")
        self.assertEqual(renewed.gpus, [0])
        self.assertEqual(renewed.workers, 1)
        self.assertEqual(renewed.expires_at, 1765503600)

    async def test_renew_rejects_out_of_range_expires_at(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/renew"):
                return httpx.Response(
                    200, json={"ok": True, "expires_at": 1e300}
                )
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)
            with self.assertRaises(LeaseProtocolError):
                await client.renew(lease)

    async def test_renew_accepts_float_expires_at(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/renew"):
                return httpx.Response(
                    200, json={"ok": True, "expires_at": 1765503600.25}
                )
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)
            renewed = await client.renew(lease)

        self.assertEqual(renewed.expires_at, 1765503600.25)

    async def test_renew_missing_expires_at_is_protocol_error(self):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/renew"):
                return httpx.Response(200, json={"ok": True})
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.acquire(600)
            with self.assertRaises(LeaseProtocolError):
                await client.renew(lease)

    async def test_release_accepts_202_and_204(self):
        for status in (202, 204):
            with self.subTest(status=status):

                def handler(request: httpx.Request) -> httpx.Response:
                    return httpx.Response(status)

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = LeaseClient(
                        make_settings(), "https://center.example", client=http
                    )
                    self.assertIsNone(await client.release(make_lease()))


class CenterErrorTest(unittest.IsolatedAsyncioTestCase):
    async def _client_for(self, status: int, detail: str = "center detail"):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status, json={"detail": detail})

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http.aclose)
        return LeaseClient(
            make_settings(), "https://center.example", client=http
        )

    async def test_error_statuses_raise_with_detail(self):
        for status in (401, 403, 404, 409, 504):
            with self.subTest(status=status):
                client = await self._client_for(status, f"detail-{status}")
                with self.assertRaises(LeaseError) as raised:
                    await client.acquire(600)

                self.assertEqual(raised.exception.status, status)
                self.assertEqual(raised.exception.detail, f"detail-{status}")
                if status == 504:
                    self.assertIsInstance(raised.exception, LeaseWaitTimeout)
                if status == 409:
                    self.assertIsInstance(raised.exception, LeaseConflict)

    async def test_non_json_error_body_still_raises(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(502, text="bad gateway")

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            with self.assertRaises(LeaseError) as raised:
                await client.acquire(600)

        self.assertEqual(raised.exception.status, 502)
        self.assertIn("502", raised.exception.detail)

    async def test_redirect_is_not_treated_as_success(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(302, headers={"location": "/elsewhere"})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            with self.assertRaises(LeaseError) as raised:
                await client.acquire(600)

        self.assertEqual(raised.exception.status, 302)


class ResponseValidationTest(unittest.IsolatedAsyncioTestCase):
    async def _acquire_with(self, payload):
        def handler(request: httpx.Request) -> httpx.Response:
            # 允许 NaN/Infinity 字面量，验证非有限值被拒绝。
            return httpx.Response(
                200,
                content=json.dumps(payload).encode("utf-8"),
                headers={"content-type": "application/json"},
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            return await client.acquire(600)

    async def test_missing_required_fields_are_rejected(self):
        for field in ("lease_id", "epoch", "server_id", "expires_at"):
            with self.subTest(field=field):
                payload = dict(LEASE_PAYLOAD)
                payload.pop(field)
                with self.assertRaises(LeaseProtocolError):
                    await self._acquire_with(payload)

    async def test_expires_at_accepts_finite_float_and_rejects_invalid(self):
        lease = await self._acquire_with(
            dict(LEASE_PAYLOAD, expires_at=1765500000.75)
        )
        self.assertEqual(lease.expires_at, 1765500000.75)
        self.assertIsInstance(lease.expires_at, float)

        for value in (
            "1765500000",
            True,
            -1,
            0,
            float("nan"),
            float("inf"),
            float("-inf"),
            1e300,
        ):
            with self.subTest(value=repr(value)):
                with self.assertRaises(LeaseProtocolError):
                    await self._acquire_with(
                        dict(LEASE_PAYLOAD, expires_at=value)
                    )

    async def test_gpus_must_be_integer_list(self):
        for value in ("0", [0, "1"], None):
            with self.subTest(value=repr(value)):
                with self.assertRaises(LeaseProtocolError):
                    await self._acquire_with(dict(LEASE_PAYLOAD, gpus=value))

    async def test_response_larger_than_one_mib_is_rejected(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"x" * (1024 * 1024 + 1))

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            with self.assertRaises(LeaseProtocolError):
                await client.acquire(600)


class ActionGateTest(unittest.IsolatedAsyncioTestCase):
    async def test_dry_run_denies_all_lease_writes_before_http(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json=LEASE_PAYLOAD)

        settings = make_settings(enabled=True, dry_run=True, takeover=True)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                settings, "https://center.example", client=http
            )
            with self.assertRaises(ActionDenied):
                await client.acquire(600)
            with self.assertRaises(ActionDenied):
                await client.renew(make_lease())
            with self.assertRaises(ActionDenied):
                await client.release(make_lease())

        self.assertEqual(calls, [])
        self.assertFalse(settings.real_actions_allowed)

    async def test_explicit_gate_must_allow_real_actions(self):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json=LEASE_PAYLOAD)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            denied = LeaseClient(
                make_settings(),
                "https://center.example",
                client=http,
                gate=ActionGate(False),
            )
            with self.assertRaises(ActionDenied):
                await denied.acquire(600)

            allowed = LeaseClient(
                make_settings(),
                "https://center.example",
                client=http,
                gate=ActionGate(True),
            )
            self.assertEqual((await allowed.acquire(600)).lease_id, "lease-abc")

    async def test_explicit_allow_gate_cannot_bypass_dry_run(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            return httpx.Response(200, json=LEASE_PAYLOAD)

        settings = make_settings(enabled=True, dry_run=True, takeover=True)
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                settings,
                "https://center.example",
                client=http,
                gate=ActionGate(True),
            )
            with self.assertRaises(ActionDenied):
                await client.acquire(600)
            with self.assertRaises(ActionDenied):
                await client.renew(make_lease())
            with self.assertRaises(ActionDenied):
                await client.release(make_lease())

        self.assertEqual(calls, [])


class RequestTimeoutTest(unittest.IsolatedAsyncioTestCase):
    async def test_acquire_timeout_covers_wait_plus_network_margin(self):
        fake = RecordingHttp(
            {
                "acquire": lambda: httpx.Response(200, json=LEASE_PAYLOAD),
                "renew": lambda: httpx.Response(
                    200, json={"ok": True, "expires_at": 1765503600}
                ),
                "release": lambda: httpx.Response(204),
            }
        )
        client = LeaseClient(
            make_settings(), "https://center.example", client=fake, timeout=15
        )

        lease = await client.acquire(600)
        await client.renew(lease)
        await client.release(lease)

        timeouts = [request["timeout"] for request in fake.requests]
        self.assertEqual(timeouts[0], 630)
        self.assertEqual(timeouts[1], 15)
        self.assertEqual(timeouts[2], 15)

    async def test_short_wait_still_gets_network_margin(self):
        fake = RecordingHttp(
            {"acquire": lambda: httpx.Response(200, json=LEASE_PAYLOAD)}
        )
        client = LeaseClient(
            make_settings(), "https://center.example", client=fake
        )

        await client.acquire(10)

        self.assertEqual(fake.requests[0]["timeout"], 40)


class StreamingResponseLimitTest(unittest.IsolatedAsyncioTestCase):
    def _client(self, stream, headers=None, capture=None):
        def handler(request: httpx.Request) -> httpx.Response:
            if capture is not None:
                capture.append(request)
            return httpx.Response(200, headers=headers, stream=stream)

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(http.aclose)
        return LeaseClient(
            make_settings(), "https://center.example", client=http
        )

    async def test_request_declares_identity_encoding(self):
        payload = json.dumps(LEASE_PAYLOAD).encode("utf-8")
        stream = ChunkedStream([payload])
        capture = []
        client = self._client(stream, capture=capture)

        await client.acquire(600)

        self.assertEqual(len(capture), 1)
        self.assertEqual(
            capture[0].headers.get("accept-encoding"), "identity"
        )

    async def test_content_length_over_limit_rejected_before_read(self):
        stream = ChunkedStream([b'{"lease_id":"should-not-be-read"}'])
        client = self._client(
            stream, headers={"Content-Length": str(MAX_RESPONSE_BYTES + 1)}
        )

        with self.assertRaises(LeaseProtocolError):
            await client.acquire(600)

        self.assertEqual(stream.yielded, 0)
        self.assertTrue(stream.closed)

    async def test_compressed_response_rejected_before_read(self):
        for encoding in ("gzip", "br", "deflate", "zstd"):
            with self.subTest(encoding=encoding):
                stream = ChunkedStream([b"not-a-real-compressed-body"])
                client = self._client(
                    stream, headers={"Content-Encoding": encoding}
                )

                with self.assertRaises(LeaseProtocolError):
                    await client.acquire(600)

                self.assertEqual(stream.yielded, 0)
                self.assertTrue(stream.closed)

    async def test_single_chunk_over_limit_rejected_without_extend(self):
        stream = ChunkedStream(
            [b"x" * (MAX_RESPONSE_BYTES + 1), b"must-not-be-consumed"]
        )
        client = self._client(stream)

        with self.assertRaises(LeaseProtocolError):
            await client.acquire(600)

        # 第一块已超限，第二块不得被消费；close 必须执行。
        self.assertEqual(stream.yielded, 1)
        self.assertTrue(stream.closed)

    async def test_identity_content_encoding_is_allowed(self):
        payload = json.dumps(LEASE_PAYLOAD).encode("utf-8")
        stream = ChunkedStream([payload])
        client = self._client(
            stream, headers={"Content-Encoding": "identity"}
        )

        lease = await client.acquire(600)

        self.assertEqual(lease.lease_id, "lease-abc")
        self.assertTrue(stream.closed)

    async def test_streaming_over_limit_aborts_before_extra_chunks(self):
        stream = ChunkedStream(
            [
                b"x" * 500_000,
                b"x" * 500_000,
                b"x" * 100_000,
                b"x" * 10,
            ]
        )
        client = self._client(stream)

        with self.assertRaises(LeaseProtocolError):
            await client.acquire(600)

        # 前两块共 1,000,000 < 1 MiB；第三块后立即超限，第四块不得被消费。
        self.assertEqual(stream.yielded, 3)
        self.assertTrue(stream.closed)

    async def test_streaming_under_limit_parses_json_and_closes(self):
        payload = json.dumps(LEASE_PAYLOAD).encode("utf-8")
        stream = ChunkedStream(
            [payload[:10], payload[10:20], payload[20:]]
        )
        client = self._client(stream)

        lease = await client.acquire(600)

        self.assertEqual(lease.lease_id, "lease-abc")
        self.assertEqual(lease.expires_at, 1765500000)
        self.assertTrue(stream.closed)


class ClientConfigTest(unittest.IsolatedAsyncioTestCase):
    async def test_center_requires_https(self):
        with self.assertRaises(ValueError):
            LeaseClient(make_settings(), "http://center.example")

    async def test_owned_client_uses_ca_and_no_redirects(self):
        created = {}

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                created.update(kwargs)
                self.follow_redirects = kwargs.get("follow_redirects")

            async def aclose(self):
                return None

        with mock.patch("controller.lease.httpx.AsyncClient", FakeAsyncClient):
            client = LeaseClient(
                make_settings(),
                "https://center.example",
                ca_file="/etc/pki/center-ca.pem",
            )
            await client.aclose()

        self.assertIs(created["follow_redirects"], False)
        self.assertEqual(created["verify"], "/etc/pki/center-ca.pem")


if __name__ == "__main__":
    unittest.main()
