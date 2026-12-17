"""租约后清卡单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import httpx

from controller.card_cleanup import (
    CLEANUP_TOKEN_HEADER,
    CardCleaner,
    CardCleanupError,
    load_cleanup_ca,
    validate_cleanup_url,
)
from controller.config import ControllerSettings

TEST_CA_PEM = """-----BEGIN CERTIFICATE-----
MIIDFTCCAf2gAwIBAgIUfkW2OGdA+OT2Sm70AjWat5gQpBswDQYJKoZIhvcNAQEL
BQAwGjEYMBYGA1UEAwwPdGVzdC1jbGVhbnVwLWNhMB4XDTI2MTIxNjIzNTIzNFoX
DTM2MTIxMzIzNTIzNFowGjEYMBYGA1UEAwwPdGVzdC1jbGVhbnVwLWNhMIIBIjAN
BgkqhkiG9w0BAQEFAAOCAQ8AMIIBCgKCAQEAtx0FO3Ox+3VO35mZnLBYmuUSLCsY
kYvihWLEWqQ5AklLOInsW7vaemx1UrQnpBSvfJZBGzWzjmxCNKPV7a3cMZ1//SDY
PjBy9OIjg3oOmTYF0aXmTKHhkSuVB8pnkOtgaoMqt1FyB0YHkQAFw084tM37XwMr
Wb5OoNmrlt189N9zBTkNBRAGgdgqglEGe8k4xt2uZNI7gmf3ZoiX41VetxmHIlGo
6n5AQDAJOxqer+JvjesIAdscgxM6xv38nka/F0jqOcp4T724Q+KG2qXG2mZvbFpo
ehKjVbg3D9H1yJ1d1KLOwhAvVv45RSZrcelQyviUgJoJ/PplXIZFOVp0IwIDAQAB
o1MwUTAdBgNVHQ4EFgQUvThKiCtX5C8FSxAIvDiCCz4TBlcwHwYDVR0jBBgwFoAU
vThKiCtX5C8FSxAIvDiCCz4TBlcwDwYDVR0TAQH/BAUwAwEB/zANBgkqhkiG9w0B
AQsFAAOCAQEASON8HGlvakGMuYWJHLMxYzGi7bxIbop1trWyQbxaNTbp2+B8Z27K
i+SBttvv/e5axnTCrhuFl4mCFw928qowFbGQpBkS55QzFkPrw2L8sANinN4xBcr6
UUj0ij1i2OaIOSkxknrr1kwHPZqURLaGbRMe0zDtcoAunzCKKFniPZzBiPTdeT5o
n1lu0MojtlK+rlsWfZgn03ODEwBsxey6ZPpUq6BNS++XRIHDhALLEcAlw2iXz3rp
TzRm+Ik89ZRAzydHvMexq6CEpRd5OUw6zA9Rwba0seK6fghJM208CcARQLG0AAnt
uO/WhzwTYr7Dac8T2XWOlwRnifIOp41qLg==
-----END CERTIFICATE-----
"""


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class SequenceAgent:
    def __init__(self, values) -> None:
        self.values = list(values)
        self.calls: list[int] = []

    async def gpu_used_mb(self, gpu_index):
        self.calls.append(gpu_index)
        if len(self.values) == 1:
            return self.values[0]
        return self.values.pop(0)


class ErrorAgent:
    async def gpu_used_mb(self, gpu_index):
        raise RuntimeError("agent down")


def make_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class ConfigTest(unittest.TestCase):
    def test_cleanup_settings_defaults_and_env_parse(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = ControllerSettings.from_env()
        self.assertEqual(settings.card_cleanup_url, "")
        self.assertIsNone(settings.card_cleanup_token_file)
        self.assertEqual(settings.card_cleanup_ca_file, "")
        self.assertEqual(settings.card_cleanup_timeout_s, 30.0)
        self.assertEqual(settings.card_cleanup_wait_s, 30.0)

        env = {
            "PADDLEOCR_CTRL_CARD_CLEANUP_URL": (
                "https://127.0.0.1:5569/api/internal/image/release"
            ),
            "PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE": (
                "/etc/paddleocr/imagehub-node.token"
            ),
            "PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE": "/etc/paddleocr/ca.pem",
            "PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S": "12.5",
            "PADDLEOCR_CTRL_CARD_CLEANUP_WAIT_S": "7",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = ControllerSettings.from_env()
        self.assertEqual(
            settings.card_cleanup_url, env["PADDLEOCR_CTRL_CARD_CLEANUP_URL"]
        )
        self.assertEqual(
            str(settings.card_cleanup_token_file),
            "/etc/paddleocr/imagehub-node.token",
        )
        self.assertEqual(settings.card_cleanup_ca_file, "/etc/paddleocr/ca.pem")
        self.assertEqual(settings.card_cleanup_timeout_s, 12.5)
        self.assertEqual(settings.card_cleanup_wait_s, 7.0)

    def test_blank_cleanup_token_file_is_unset(self):
        for value in ("", "   ", ".", "./"):
            with self.subTest(value=repr(value)):
                with mock.patch.dict(
                    os.environ,
                    {"PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE": value},
                    clear=True,
                ):
                    settings = ControllerSettings.from_env()
                self.assertIsNone(settings.card_cleanup_token_file)

    def test_invalid_cleanup_numeric_values_normalized_without_url(self):
        cases = {
            "PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S": (
                "card_cleanup_timeout_s",
                ("0", "-1", "not-a-number"),
            ),
            "PADDLEOCR_CTRL_CARD_CLEANUP_WAIT_S": (
                "card_cleanup_wait_s",
                ("0", "-1", "not-a-number"),
            ),
        }
        for key, (attr, values) in cases.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with mock.patch.dict(
                        os.environ, {key: value}, clear=True
                    ):
                        settings = ControllerSettings.from_env()
                    self.assertEqual(getattr(settings, attr), 30.0)


class CleanupUrlValidationTest(unittest.TestCase):
    def test_accepts_https_and_loopback_http(self):
        accepted = (
            "https://127.0.0.1:5569/api/internal/image/release",
            "https://imagehub.local/api/internal/image/release",
            "http://127.0.0.1:5569/api/internal/image/release",
            "http://localhost:5569/release",
            "http://[::1]:5569/release",
        )
        for url in accepted:
            with self.subTest(url=url):
                self.assertEqual(validate_cleanup_url(url), url)

    def test_rejects_unsafe_or_malformed_urls(self):
        rejected = (
            "http://10.0.0.5:5569/release",
            "http://example.com:5569/release",
            "ftp://127.0.0.1/release",
            "https://user:pw@127.0.0.1:5569/release",
            "https://127.0.0.1:5569/release?token=1",
            "https://127.0.0.1:5569/release#frag",
            "https://127.0.0.1:5569/release?",
            "https://127.0.0.1:5569/release#",
            "https://",
            "https://127.0.0.1:99999/release",
            "https://127.0.0.1:5569/re lease",
            "https://127.0.0.1:5569\\release",
            "",
        )
        for url in rejected:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    validate_cleanup_url(url)

    def test_constructor_validates_url_and_token(self):
        with self.assertRaises(ValueError):
            CardCleaner(
                "https://127.0.0.1:5569/release", ""
            )
        with self.assertRaises(ValueError):
            CardCleaner("http://10.0.0.5/release", "secret")
        cleaner = CardCleaner("", None)
        self.assertEqual(cleaner._url, "")


class CardCleanerPrepareTest(unittest.IsolatedAsyncioTestCase):
    async def test_gpu_idle_does_not_post(self):
        seen = []

        def handler(request):
            seen.append(request)
            return httpx.Response(200)

        async with make_client(handler) as client:
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/api/internal/image/release",
                "node-secret",
                http_client=client,
            )
            agent = SequenceAgent([1024])
            await cleaner.prepare(0, agent, 1024)

        self.assertEqual(seen, [])
        self.assertEqual(agent.calls, [0])

    async def test_occupied_posts_with_token_and_polls_until_free(self):
        seen = []
        clock = FakeClock()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock.advance(seconds)

        def handler(request):
            seen.append(request)
            return httpx.Response(200, json={"ok": True})

        async with make_client(handler) as client:
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/api/internal/image/release",
                "node-secret",
                http_client=client,
                wait_s=5,
                poll_interval_s=0.5,
                clock=clock,
                sleep=fake_sleep,
            )
            agent = SequenceAgent([2048, 1800, 1500, 0])
            await cleaner.prepare(1, agent, 1024)

        self.assertEqual(len(seen), 1)
        request = seen[0]
        self.assertEqual(request.method, "POST")
        self.assertEqual(
            str(request.url),
            "https://127.0.0.1:5569/api/internal/image/release",
        )
        self.assertEqual(
            request.headers.get(CLEANUP_TOKEN_HEADER), "node-secret"
        )
        self.assertEqual(json.loads(request.content), {})
        self.assertEqual(agent.calls, [1, 1, 1, 1])
        self.assertEqual(sleeps, [0.5, 0.5])

    async def test_busy_409_raises_sanitized_code(self):
        clock = FakeClock()

        def handler(request):
            return httpx.Response(409, text="busy node-secret")

        async with make_client(handler) as client:
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/release",
                "node-secret",
                http_client=client,
                clock=clock,
                wait_s=5,
            )
            agent = SequenceAgent([4096])
            with self.assertRaises(CardCleanupError) as ctx:
                await cleaner.prepare(0, agent, 1024)

        self.assertEqual(ctx.exception.code, "card_cleanup_busy")
        self.assertNotIn("node-secret", str(ctx.exception))
        self.assertEqual(agent.calls, [0])

    async def test_timeout_when_gpu_never_frees(self):
        clock = FakeClock()

        async def fake_sleep(seconds):
            clock.advance(seconds)

        def handler(request):
            return httpx.Response(200)

        async with make_client(handler) as client:
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/release",
                "node-secret",
                http_client=client,
                wait_s=2,
                poll_interval_s=1,
                clock=clock,
                sleep=fake_sleep,
            )
            agent = SequenceAgent([5000])
            with self.assertRaises(CardCleanupError) as ctx:
                await cleaner.prepare(0, agent, 1024)

        self.assertEqual(ctx.exception.code, "card_cleanup_timeout")

    async def test_http_error_and_network_error_are_sanitized(self):
        token = "node-secret-0123456789"

        def error_handler(request):
            return httpx.Response(
                500, text=f"failed with token {token} node-secret-0123456789"
            )

        async with make_client(error_handler) as client:
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/release",
                token,
                http_client=client,
            )
            with self.assertRaises(CardCleanupError) as ctx:
                await cleaner.prepare(0, SequenceAgent([2048]), 1024)
        self.assertEqual(
            ctx.exception.code, "card_cleanup_failed_http_500"
        )
        self.assertNotIn(token, str(ctx.exception))

        def raise_handler(request):
            raise httpx.ConnectError(f"boom {token}")

        async with make_client(raise_handler) as client:
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/release",
                token,
                http_client=client,
            )
            with self.assertRaises(CardCleanupError) as ctx:
                await cleaner.prepare(0, SequenceAgent([2048]), 1024)
        self.assertEqual(ctx.exception.code, "card_cleanup_failed")
        self.assertNotIn(token, str(ctx.exception))

    async def test_prepare_wait_override_caps_timeout(self):
        clock = FakeClock()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock.advance(seconds)

        def handler(request):
            return httpx.Response(200)

        async with make_client(handler) as client:
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/release",
                "node-secret",
                http_client=client,
                wait_s=30,
                poll_interval_s=0.5,
                clock=clock,
                sleep=fake_sleep,
            )
            with self.assertRaises(CardCleanupError) as ctx:
                await cleaner.prepare(
                    0, SequenceAgent([2048]), 1024, wait_s=2
                )

        self.assertEqual(ctx.exception.code, "card_cleanup_timeout")
        self.assertEqual(sleeps, [0.5, 0.5, 0.5, 0.5])
        with self.assertRaises(ValueError):
            await cleaner.prepare(
                0, SequenceAgent([2048]), 1024, wait_s=-1
            )

    async def test_occupied_without_url_rejected(self):
        cleaner = CardCleaner("", None)
        with self.assertRaises(CardCleanupError) as ctx:
            await cleaner.prepare(0, SequenceAgent([2048]), 1024)
        self.assertEqual(ctx.exception.code, "card_occupied_no_cleaner")

    async def test_agent_error_is_sanitized(self):
        cleaner = CardCleaner("", None)
        with self.assertRaises(CardCleanupError) as ctx:
            await cleaner.prepare(0, ErrorAgent(), 1024)
        self.assertEqual(ctx.exception.code, "card_cleanup_failed_gpu")

    async def test_default_client_uses_ssl_context_and_no_env_proxy(self):
        calls = []
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        ca_path = Path(tmp.name) / "imagehub.crt"
        ca_path.write_text(TEST_CA_PEM, encoding="utf-8")
        os.chmod(ca_path, 0o644)

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(
                self, url, json=None, headers=None, timeout=None
            ):
                return mock.Mock(status_code=200)

        with mock.patch(
            "controller.card_cleanup.httpx.AsyncClient",
            new=FakeAsyncClient,
        ):
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/release",
                "node-secret",
                ca_file=str(ca_path),
                timeout_s=12,
                wait_s=30,
            )
            await cleaner.prepare(0, SequenceAgent([2048, 0]), 1024)

        self.assertEqual(len(calls), 1)
        self.assertIsInstance(calls[0]["verify"], ssl.SSLContext)
        self.assertIs(calls[0]["verify"], cleaner._ssl_context)
        self.assertFalse(calls[0]["follow_redirects"])
        self.assertFalse(calls[0]["trust_env"])
        self.assertAlmostEqual(calls[0]["timeout"], 12.0, delta=0.1)

    async def test_injected_client_disables_redirects(self):
        calls = []

        class FakeClient:
            async def post(
                self,
                url,
                json=None,
                headers=None,
                follow_redirects=None,
                timeout=None,
            ):
                calls.append(
                    {
                        "url": url,
                        "json": json,
                        "headers": headers,
                        "follow_redirects": follow_redirects,
                        "timeout": timeout,
                    }
                )
                return mock.Mock(status_code=200)

        cleaner = CardCleaner(
            "https://127.0.0.1:5569/release",
            "node-secret",
            http_client=FakeClient(),
        )
        await cleaner.prepare(0, SequenceAgent([2048, 0]), 1024)
        self.assertEqual(len(calls), 1)
        self.assertIs(calls[0]["follow_redirects"], False)
        self.assertAlmostEqual(calls[0]["timeout"], 30.0, delta=0.1)
        self.assertEqual(
            calls[0]["headers"], {CLEANUP_TOKEN_HEADER: "node-secret"}
        )

    async def test_post_timeout_capped_by_remaining_budget(self):
        clock = FakeClock()

        async def fake_sleep(seconds):
            clock.advance(seconds)

        class RecordingClient:
            def __init__(self):
                self.timeouts = []

            async def post(
                self,
                url,
                json=None,
                headers=None,
                follow_redirects=None,
                timeout=None,
            ):
                self.timeouts.append(timeout)
                return mock.Mock(status_code=200)

        client = RecordingClient()
        cleaner = CardCleaner(
            "https://127.0.0.1:5569/release",
            "node-secret",
            http_client=client,
            timeout_s=10,
            wait_s=30,
            clock=clock,
            sleep=fake_sleep,
        )
        with self.assertRaises(CardCleanupError) as ctx:
            await cleaner.prepare(
                0, SequenceAgent([2048]), 1024, wait_s=0.75
            )
        self.assertEqual(ctx.exception.code, "card_cleanup_timeout")
        self.assertEqual(client.timeouts, [0.75])
        self.assertLessEqual(clock.now, 1000.75 + 1e-9)

    async def test_slow_post_does_not_extend_polling_deadline(self):
        clock = FakeClock()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock.advance(seconds)

        class SlowClient:
            def __init__(self):
                self.timeouts = []

            async def post(
                self,
                url,
                json=None,
                headers=None,
                follow_redirects=None,
                timeout=None,
            ):
                self.timeouts.append(timeout)
                clock.advance(1.5)
                return mock.Mock(status_code=200)

        client = SlowClient()
        cleaner = CardCleaner(
            "https://127.0.0.1:5569/release",
            "node-secret",
            http_client=client,
            timeout_s=30,
            wait_s=30,
            poll_interval_s=0.5,
            clock=clock,
            sleep=fake_sleep,
        )
        with self.assertRaises(CardCleanupError) as ctx:
            await cleaner.prepare(
                0, SequenceAgent([2048]), 1024, wait_s=2
            )
        self.assertEqual(ctx.exception.code, "card_cleanup_timeout")
        self.assertEqual(client.timeouts, [2.0])
        self.assertEqual(sleeps, [0.5])
        self.assertLessEqual(clock.now, 1002.0 + 1e-9)

    async def test_poll_sleep_clamped_to_remaining_deadline(self):
        clock = FakeClock()
        sleeps = []

        async def fake_sleep(seconds):
            sleeps.append(seconds)
            clock.advance(seconds)

        class FastClient:
            async def post(
                self,
                url,
                json=None,
                headers=None,
                follow_redirects=None,
                timeout=None,
            ):
                return mock.Mock(status_code=200)

        cleaner = CardCleaner(
            "https://127.0.0.1:5569/release",
            "node-secret",
            http_client=FastClient(),
            timeout_s=30,
            wait_s=30,
            poll_interval_s=1,
            clock=clock,
            sleep=fake_sleep,
        )
        with self.assertRaises(CardCleanupError) as ctx:
            await cleaner.prepare(
                0, SequenceAgent([2048]), 1024, wait_s=0.3
            )
        self.assertEqual(ctx.exception.code, "card_cleanup_timeout")
        self.assertEqual(len(sleeps), 1)
        self.assertAlmostEqual(sleeps[0], 0.3, places=3)
        self.assertLessEqual(clock.now, 1000.3 + 1e-9)


class CleanupCaSecurityTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.ca = self.tmp / "imagehub.crt"
        self.ca.write_text(TEST_CA_PEM, encoding="utf-8")
        os.chmod(self.ca, 0o644)

    def test_loads_valid_ca_into_ssl_context(self):
        ctx = load_cleanup_ca(str(self.ca))
        self.assertIsInstance(ctx, ssl.SSLContext)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)

    def test_rejects_symlink_ca(self):
        link = self.tmp / "link.crt"
        link.symlink_to(self.ca)
        with self.assertRaises(ValueError):
            load_cleanup_ca(str(link))

    def test_rejects_writable_ca_permissions(self):
        for mode in (0o664, 0o646, 0o666):
            with self.subTest(mode=oct(mode)):
                self.ca.write_text(TEST_CA_PEM, encoding="utf-8")
                os.chmod(self.ca, mode)
                with self.assertRaises(ValueError):
                    load_cleanup_ca(str(self.ca))

    def test_rejects_unexpected_owner(self):
        import stat as stat_module

        euid = os.geteuid()
        fake_uid = 54321 if euid != 54321 else 54322
        info = mock.Mock(
            st_mode=stat_module.S_IFREG | 0o644,
            st_uid=fake_uid,
            st_size=os.path.getsize(self.ca),
        )
        with mock.patch(
            "controller.card_cleanup.os.fstat", return_value=info
        ):
            with self.assertRaises(ValueError):
                load_cleanup_ca(str(self.ca))

    def test_rejects_relative_missing_invalid_and_oversized(self):
        with self.assertRaises(ValueError):
            load_cleanup_ca("relative/imagehub.crt")
        with self.assertRaises(ValueError):
            load_cleanup_ca(str(self.tmp / "missing.crt"))
        bad = self.tmp / "bad.crt"
        bad.write_text("not a certificate\n", encoding="utf-8")
        os.chmod(bad, 0o644)
        with self.assertRaises(ValueError):
            load_cleanup_ca(str(bad))
        huge = self.tmp / "huge.crt"
        huge.write_bytes(b"A" * (1024 * 1024 + 1))
        os.chmod(huge, 0o644)
        with self.assertRaises(ValueError):
            load_cleanup_ca(str(huge))
        directory = self.tmp / "dir.crt"
        directory.mkdir()
        with self.assertRaises(ValueError):
            load_cleanup_ca(str(directory))


if __name__ == "__main__":
    unittest.main()
