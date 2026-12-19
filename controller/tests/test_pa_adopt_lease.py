"""PA 中心 adopt / 模型级心跳契约测试。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import unittest
from dataclasses import replace
from unittest import mock

import httpx

from controller.center_config import (
    AllowedConfig,
    lease_shape_for_gpus,
    make_group_id,
    placement_group_id,
)
from controller.config import ControllerSettings
from controller.lease import (
    LeaseClient,
    LeaseConflict,
    LeaseError,
    LeaseInfo,
    LeaseProtocolError,
)
from controller.multicard import MultiCardService
from controller.multicard_config import CardEngineSpec, CardSpec, CardSpecs
from controller.pa_heartbeat import HeartbeatLoop
from controller.tests.test_multicard_service import ServiceHarness

TOKEN = "center-agent-token-secret-0123456789"


def make_settings(**overrides) -> ControllerSettings:
    values = {"enabled": True, "dry_run": False, "takeover": True}
    values.update(overrides)
    with mock.patch.dict(os.environ, {}, clear=True):
        return ControllerSettings(**values)


def adopt_body(**overrides) -> dict:
    body = {
        "placement_id": "plc_abc123",
        "request_id": "req-1",
        "attempt_id": "att-1",
        "domain": "PADDLEOCR",
        "model": "vl",
        "group_id": placement_group_id([0]),
        "gpus": [0],
        "workers": 1,
        "mem_budget_mb": 0,
    }
    body.update(overrides)
    return body


def adopt_response(body: dict, **overrides) -> dict:
    shape = lease_shape_for_gpus(body["gpus"])
    payload = {
        "ok": True,
        "lease_id": "lease-adopt-1",
        "epoch": 5,
        "server_id": "server-70",
        "domain": "PADDLEOCR",
        "model": body["model"],
        "group_id": body["group_id"],
        "gpus": list(body["gpus"]),
        "workers": body["workers"],
        "mem_budget_mb": body["mem_budget_mb"],
        "expires_at": 1765500000.5,
        "state": "active",
        "created_new": True,
        "shape": shape,
        "lease_shape": shape,
    }
    payload.update(overrides)
    return payload


class GroupIdAndShapeTest(unittest.TestCase):
    def test_group_id_matches_center_domain_algorithm(self):
        for gpus in ([0], [1], [0, 1], [3, 1]):
            with self.subTest(gpus=gpus):
                key = json.dumps(
                    ["PADDLEOCR", sorted(gpus)],
                    ensure_ascii=False,
                    separators=(",", ":"),
                )
                expected = (
                    "grp-"
                    + hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]
                )
                self.assertEqual(make_group_id("PADDLEOCR", gpus), expected)
                self.assertEqual(
                    placement_group_id(gpus), expected
                )

    def test_group_id_rejects_invalid_gpus(self):
        for bad in ([], [True], [-1], ["0"], [0, 0], None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    make_group_id("PADDLEOCR", bad)

    def test_single_card_canonical_lease_shape(self):
        self.assertEqual(
            lease_shape_for_gpus([0]),
            {
                "gpus": [0],
                "workers": 1,
                "mem_budget_mb": 0,
                "cards": 1,
                "capacity": 1,
                "workers_map": {"0": 1},
            },
        )

    def test_service_cards_use_domain_group_id(self):
        h = ServiceHarness()
        self.assertEqual(
            h.service._cards[0].group_id, placement_group_id([0])
        )
        self.assertEqual(
            h.service._cards[1].group_id, placement_group_id([1])
        )


class AdoptContractTest(unittest.IsolatedAsyncioTestCase):
    async def test_adopt_posts_exact_fields_and_agent_token(self):
        seen = []
        body = adopt_body()

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(200, json=adopt_response(body))

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(),
                "https://center.example",
                token=TOKEN,
                client=http,
            )
            lease = await client.adopt(dict(body, server_id="ignored", extra=1))

        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.url.path, "/api/cluster/lease/adopt")
        self.assertEqual(request.headers.get("X-Agent-Token"), TOKEN)
        self.assertIsNone(request.headers.get("Authorization"))
        sent = json.loads(request.content)
        self.assertEqual(
            list(sent),
            [
                "placement_id",
                "request_id",
                "attempt_id",
                "domain",
                "model",
                "group_id",
                "gpus",
                "workers",
                "mem_budget_mb",
            ],
        )
        self.assertNotIn("server_id", sent)
        self.assertNotIn("extra", sent)
        self.assertEqual(sent["domain"], "PADDLEOCR")
        self.assertEqual(lease.lease_id, "lease-adopt-1")
        self.assertEqual(lease.epoch, 5)
        self.assertEqual(lease.server_id, "server-70")
        self.assertEqual(lease.gpus, [0])
        self.assertEqual(lease.group_id, body["group_id"])
        self.assertEqual(lease.workers, 1)
        self.assertEqual(lease.expires_at, 1765500000.5)

    async def test_adopt_failure_statuses_are_sanitized_and_never_acquire(self):
        calls = []

        for status in (400, 404, 409, 410, 503):
            with self.subTest(status=status):
                seen = []

                def handler(
                    request: httpx.Request, status=status, seen=seen
                ) -> httpx.Response:
                    seen.append(request)
                    return httpx.Response(
                        status,
                        json={"detail": f"secret center body {TOKEN}"},
                    )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = LeaseClient(
                        make_settings(),
                        "https://center.example",
                        token=TOKEN,
                        client=http,
                    )
                    with self.assertRaises(LeaseError) as raised:
                        await client.adopt(adopt_body())

                calls.append(raised.exception.status)
                self.assertEqual(seen[0].url.path, "/api/cluster/lease/adopt")
                self.assertEqual(len(seen), 1)
                text = f"{raised.exception} {raised.exception.detail}"
                self.assertNotIn(TOKEN, text)
                self.assertNotIn("secret center body", text)
                if status == 409:
                    self.assertIsInstance(raised.exception, LeaseConflict)

        self.assertEqual(calls, [400, 404, 409, 410, 503])

    async def test_adopt_network_and_protocol_errors_do_not_leak_token(self):
        def raise_timeout(request):
            raise httpx.ReadTimeout("timeout", request=request)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(raise_timeout)
        ) as http:
            client = LeaseClient(
                make_settings(),
                "https://center.example",
                token=TOKEN,
                client=http,
            )
            with self.assertRaises(LeaseError) as raised:
                await client.adopt(adopt_body())
        self.assertNotIn(TOKEN, f"{raised.exception} {raised.exception.detail}")

        body = adopt_body()

        def invalid(request):
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(invalid)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            with self.assertRaises(LeaseProtocolError):
                await client.adopt(adopt_body())

    async def test_adopt_response_strict_validation(self):
        body = adopt_body()
        mutations = [
            {"lease_id": ""},
            {"epoch": -1},
            {"epoch": True},
            {"server_id": ""},
            {"domain": "IMG"},
            {"model": "v6"},
            {"group_id": placement_group_id([1])},
            {"gpus": [1]},
            {"gpus": [0, 1]},
            {"gpus": ["0"]},
            {"workers": 0},
            {"workers": 2},
            {"mem_budget_mb": -1},
            {"mem_budget_mb": 1},
            {"expires_at": -1},
            {"expires_at": float("inf")},
            {"ok": False},
            {"ok": "true"},
            {"lease_shape": {"gpus": [0]}},
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutation):
                payload = adopt_response(body, **mutation)

                def handler(request, payload=payload):
                    return httpx.Response(
                        200,
                        content=json.dumps(payload).encode("utf-8"),
                        headers={"content-type": "application/json"},
                    )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = LeaseClient(
                        make_settings(),
                        "https://center.example",
                        client=http,
                    )
                    with self.assertRaises(LeaseProtocolError):
                        await client.adopt(body)


    async def test_adopt_accepts_model_profile_different_from_canonical_shape(self):
        body = adopt_body(workers=2, mem_budget_mb=128)
        payload = adopt_response(
            body,
            workers=2,
            mem_budget_mb=128,
            cards=1,
            capacity=1,
            workers_map={"0": 2},
            lease_shape=lease_shape_for_gpus([0]),
        )

        def handler(request):
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.adopt(body)
        self.assertEqual(lease.workers, 2)
        self.assertEqual(lease.gpus, [0])

    async def test_adopt_requires_ok_and_attaches_lease_info_on_bad_shape(self):
        body = adopt_body()

        def missing_ok(request):
            payload = adopt_response(body)
            payload.pop("ok")
            return httpx.Response(200, json=payload)

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(missing_ok)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            with self.assertRaises(LeaseProtocolError):
                await client.adopt(body)

        def bad_workers_map(request):
            return httpx.Response(
                200,
                json=adopt_response(
                    body, workers_map={"0": 2}, cards=1, capacity=1
                ),
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(bad_workers_map)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            with self.assertRaises(LeaseProtocolError) as raised:
                await client.adopt(body)
        self.assertIsNotNone(raised.exception.lease_info)
        self.assertEqual(raised.exception.lease_info.lease_id, "lease-adopt-1")
        self.assertEqual(raised.exception.lease_info.epoch, 5)

    async def test_adopt_profile_self_consistency_validation(self):
        body = adopt_body()
        invalid_profiles = [
            {"cards": 0},
            {"cards": True},
            {"capacity": 0},
            {"capacity": -1},
            {"workers_map": {"0": 0}},
            {"workers_map": {"1": 1}},
            {"workers_map": {"0": 1, "1": 0}},
            {"workers_map": {"00": 1}},
            {"workers_map": {"0": -1}},
            {"workers_map": "0:1"},
            {"workers_map": {"0": True}},
        ]
        for mutation in invalid_profiles:
            with self.subTest(mutation=mutation):
                payload = adopt_response(body, **mutation)

                def handler(request, payload=payload):
                    return httpx.Response(200, json=payload)

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = LeaseClient(
                        make_settings(),
                        "https://center.example",
                        client=http,
                    )
                    with self.assertRaises(LeaseProtocolError) as raised:
                        await client.adopt(body)
                self.assertIsNotNone(raised.exception.lease_info)

    async def test_adopt_expires_at_zero_is_parsed_client_side(self):
        body = adopt_body()

        def handler(request):
            return httpx.Response(
                200, json=adopt_response(body, expires_at=0)
            )

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            lease = await client.adopt(body)
        self.assertEqual(lease.expires_at, 0)

    async def test_adopt_lease_shape_rejects_bool_and_float_fields(self):
        body = adopt_body()
        canonical = lease_shape_for_gpus([0])
        invalid_shapes = [
            {**canonical, "gpus": [False]},
            {**canonical, "workers": 1.0},
            {**canonical, "mem_budget_mb": 0.0},
            {**canonical, "cards": 1.0},
            {**canonical, "capacity": 1.0},
            {**canonical, "workers_map": {"0": 1.0}},
            {**canonical, "workers_map": {"0": True}},
            {**canonical, "extra": 1},
        ]
        for shape in invalid_shapes:
            with self.subTest(shape=shape):
                payload = adopt_response(body, lease_shape=shape)

                def handler(request, payload=payload):
                    return httpx.Response(200, json=payload)

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = LeaseClient(
                        make_settings(),
                        "https://center.example",
                        client=http,
                    )
                    with self.assertRaises(LeaseProtocolError):
                        await client.adopt(body)

    async def test_non_2xx_compressed_or_oversize_keeps_status_mapping(self):
        body = adopt_body()
        for headers in (
            {"content-encoding": "gzip"},
            {"content-length": str(1024 * 1024 + 1)},
        ):
            with self.subTest(headers=headers):

                def handler(request, headers=headers):
                    return httpx.Response(
                        400, headers=headers, content=b"x"
                    )

                async with httpx.AsyncClient(
                    transport=httpx.MockTransport(handler)
                ) as http:
                    client = LeaseClient(
                        make_settings(),
                        "https://center.example",
                        client=http,
                    )
                    with self.assertRaises(LeaseError) as raised:
                        await client.adopt(body)
                self.assertNotIsInstance(
                    raised.exception, LeaseProtocolError
                )
                self.assertEqual(raised.exception.status, 400)
                self.assertEqual(raised.exception.code, "adopt_rejected")

        # acquire 的既有错误详情语义保留，同时压缩/超大非 2xx 不抛 ProtocolError。
        for headers in (
            {"content-encoding": "gzip"},
            {"content-length": str(1024 * 1024 + 1)},
        ):
            with self.subTest(acquire_headers=headers):

                def handler(request, headers=headers):
                    return httpx.Response(
                        400, headers=headers, content=b"x"
                    )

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
                self.assertNotIsInstance(
                    raised.exception, LeaseProtocolError
                )
                self.assertEqual(raised.exception.status, 400)

    async def test_adopt_request_validation_and_dry_run_gate(self):
        calls = []

        def handler(request):
            calls.append(request)
            return httpx.Response(200, json=adopt_response(adopt_body()))

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(dry_run=True),
                "https://center.example",
                client=http,
            )
            with self.assertRaises(Exception):
                await client.adopt(adopt_body())
        self.assertEqual(calls, [])

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(), "https://center.example", client=http
            )
            for bad in (
                {"gpus": []},
                {"gpus": [-1]},
                {"workers": 0},
                {"mem_budget_mb": -1},
                {"domain": "IMG"},
                {"model": ""},
            ):
                with self.subTest(bad=bad):
                    with self.assertRaises(ValueError):
                        await client.adopt(adopt_body(**bad))


class HeartbeatClientTest(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_posts_agent_token_without_gate(self):
        seen = []
        payload = {
            "domain": "PADDLEOCR",
            "lease_id": "",
            "epoch": 0,
            "active_jobs": 0,
            "queue_depth": 0,
            "oldest_wait_s": 0.0,
            "loaded_models": [],
            "gpu_usage": {},
            "models": [],
        }

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"ok": True})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(handler)
        ) as http:
            client = LeaseClient(
                make_settings(dry_run=True),
                "https://center.example",
                token=TOKEN,
                client=http,
            )
            result = await client.heartbeat(payload)

        self.assertEqual(result, {"ok": True})
        self.assertEqual(seen[0].url.path, "/api/cluster/lease/heartbeat")
        self.assertEqual(seen[0].headers.get("X-Agent-Token"), TOKEN)
        self.assertIsNone(seen[0].headers.get("Authorization"))
        self.assertEqual(json.loads(seen[0].content), payload)


class HeartbeatPayloadTest(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_payload_shape_types_and_state_changes(self):
        h = ServiceHarness(gpus=(0, 1))
        service = await h.start()
        empty = service.heartbeat_payload()
        self.assertEqual(empty["domain"], "PADDLEOCR")
        self.assertEqual(empty["lease_id"], "")
        self.assertEqual(empty["epoch"], 0)
        self.assertEqual(empty["active_jobs"], 0)
        self.assertEqual(empty["queue_depth"], 0)
        self.assertIsInstance(empty["oldest_wait_s"], float)
        self.assertEqual(empty["loaded_models"], [])
        self.assertEqual(empty["gpu_usage"], {})
        self.assertEqual(len(empty["models"]), 4)

        await service.ensure("vl", "req-vl", 5)
        payload = service.heartbeat_payload()
        # 多单卡租约场景顶层 lease_id/epoch 固定空串/0（中心推荐）。
        self.assertEqual(payload["lease_id"], "")
        self.assertEqual(payload["epoch"], 0)
        self.assertEqual(payload["active_jobs"], 1)
        self.assertEqual(payload["loaded_models"], ["vl"])
        models = {(m["model"], tuple(m["actual_gpus"])): m for m in payload["models"]}
        self.assertEqual(len(payload["models"]), 4)
        for entry in payload["models"]:
            self.assertIn(entry["model"], ("vl", "v6"))
            self.assertIs(type(entry["available"]), bool)
            self.assertIs(type(entry["loaded"]), bool)
            self.assertIs(type(entry["placement_adopt"]), int)
            self.assertIs(type(entry["center_placement"]), int)
            self.assertEqual(entry["placement_adopt"], 1)
            self.assertEqual(entry["center_placement"], 1)
            self.assertEqual(entry["workers"], 1)
            self.assertIsInstance(entry["group_id"], str)
            self.assertTrue(entry["group_id"].startswith("grp-"))
            self.assertIsInstance(entry["actual_gpus"], list)
            self.assertGreaterEqual(entry["active"], 0)
            self.assertGreaterEqual(entry["queue"], 0)
            self.assertGreaterEqual(entry["oldest_wait_s"], 0)
            if entry["loaded"]:
                self.assertEqual(len(entry["actual_gpus"]), 1)
            else:
                self.assertEqual(entry["actual_gpus"], [])
        vl0 = next(
            m for m in payload["models"]
            if m["model"] == "vl" and m["actual_gpus"] == [0]
        )
        self.assertTrue(vl0["loaded"])
        self.assertEqual(vl0["active"], 1)
        # 同卡 vl/v6 必须共享域级 group_id。
        groups = {m["group_id"] for m in payload["models"]}
        self.assertEqual(
            groups,
            {placement_group_id([0]), placement_group_id([1])},
        )

        # 卡进入 stop_failed 后 available=false。
        card = service._cards[0]
        card.vl.state = "stop_failed"
        payload = service.heartbeat_payload()
        entries0 = [
            m for m in payload["models"]
            if m["group_id"] == placement_group_id([0])
        ]
        self.assertEqual(len(entries0), 2)
        self.assertTrue(all(m["available"] is False for m in entries0))
        self.assertTrue(all(m["loaded"] is False for m in entries0))

    async def test_heartbeat_payload_models_empty_when_config_missing(self):
        from controller.tests.test_multicard_service import FakeCenterConfig

        h = ServiceHarness()
        h.center_config = FakeCenterConfig(
            AllowedConfig(last_error="center unreachable")
        )
        h.service._center_config = h.center_config
        await h.service.refresh_config(force=True)
        payload = h.service.heartbeat_payload()
        self.assertEqual(payload["models"], [])

    async def test_heartbeat_payload_queue_and_oldest_wait(self):
        h = ServiceHarness(gpus=(0,))
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        slot = service._cards[0].vl
        slot.active_rids.clear()
        service._request_slots.clear()
        service._request_seen.clear()
        slot.pending_placements["plc:p:r:a"] = h.clock.now - 3.0
        h.clock.advance(1.0)
        payload = service.heartbeat_payload()
        entry = payload["models"][0]
        self.assertEqual(entry["model"], "vl")
        self.assertEqual(entry["queue"], 1)
        self.assertAlmostEqual(entry["oldest_wait_s"], 4.0, places=3)
        self.assertEqual(payload["queue_depth"], 1)


class HeartbeatLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_loop_sends_immediately_and_stops_and_sanitizes_failure(self):
        service = ServiceHarness().service
        sent = []
        fail = False

        class FakeClient:
            async def heartbeat(self, payload):
                if fail:
                    raise LeaseError(
                        f"leak {TOKEN}", status=503, detail=f"leak {TOKEN}"
                    )
                sent.append(payload)
                return {"ok": True}

        gate = asyncio.Event()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            await gate.wait()

        loop = HeartbeatLoop(
            service,
            FakeClient(),
            interval_s=5.0,
            sleep=fake_sleep,
        )
        await loop.start()
        for _ in range(50):
            if sent:
                break
            await asyncio.sleep(0.005)
        self.assertEqual(len(sent), 1)
        self.assertTrue(loop.started)
        self.assertIsNone(loop.last_error)

        fail = True
        # 触发第二轮（先取消 sleep 重新等待，模拟间隔到达）。
        loop._task.cancel()
        try:
            await loop._task
        except asyncio.CancelledError:
            pass
        loop._task = None
        await loop.stop()
        self.assertFalse(loop.started)

        # 直接 run_once 验证失败脱敏且不泄漏 token。
        ok = await loop.run_once()
        self.assertFalse(ok)
        self.assertIsNotNone(loop.last_error)
        self.assertNotIn(TOKEN, loop.last_error or "")
        self.assertEqual(loop.last_error, "LeaseError:http_503")
        self.assertAlmostEqual(sleeps[0], 5.0, places=2)


class HeartbeatCadenceAndMonitorTest(unittest.IsolatedAsyncioTestCase):
    class FakeClock:
        def __init__(self):
            self.now = 100.0

        def __call__(self):
            return self.now

        def advance(self, seconds):
            self.now += seconds

    async def test_absolute_deadline_excludes_send_duration(self):
        clock = self.FakeClock()
        sent = []

        class Client:
            async def heartbeat(self, payload):
                sent.append(payload)
                clock.advance(3.0)
                return {"ok": True}

        gate = asyncio.Event()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            await gate.wait()

        service = ServiceHarness().service
        loop = HeartbeatLoop(
            service,
            Client(),
            interval_s=5.0,
            sleep=fake_sleep,
            clock=clock,
        )
        await loop.start()
        for _ in range(100):
            if sent and sleeps:
                break
            await asyncio.sleep(0.005)
        self.assertEqual(len(sent), 1)
        # 发送耗时 3s 后，下一节拍应在 2s 后（而不是 5s 后）。
        self.assertAlmostEqual(sleeps[0], 2.0, places=3)
        await loop.stop()
        self.assertFalse(loop.started)

    async def test_unexpected_task_exit_is_recorded_visible(self):
        recorded = []

        class Service:
            def record_heartbeat(self, error=None):
                recorded.append(error)

        loop = HeartbeatLoop(Service(), object(), interval_s=5.0)

        async def boom():
            raise RuntimeError("secret detail")

        loop.run_once = boom
        await loop.start()
        for _ in range(100):
            if not loop.started:
                break
            await asyncio.sleep(0.005)
        self.assertFalse(loop.started)
        self.assertEqual(loop.last_error, "RuntimeError")
        self.assertEqual(recorded, ["RuntimeError"])
        self.assertNotIn("secret detail", loop.last_error or "")


if __name__ == "__main__":
    unittest.main()
