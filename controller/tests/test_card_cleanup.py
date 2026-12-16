"""租约后清卡单元测试。"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest import mock

import httpx

from controller.card_cleanup import (
    CLEANUP_TOKEN_HEADER,
    CardCleaner,
    CardCleanupError,
    validate_cleanup_url,
)
from controller.config import ControllerSettings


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

    def test_invalid_cleanup_numeric_values_rejected(self):
        for key, values in {
            "PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S": ("0", "-1"),
            "PADDLEOCR_CTRL_CARD_CLEANUP_WAIT_S": ("0", "-1"),
        }.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with mock.patch.dict(
                        os.environ, {key: value}, clear=True
                    ):
                        with self.assertRaises(ValueError):
                            ControllerSettings.from_env()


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

    async def test_default_client_uses_ca_and_timeout_and_no_redirect(self):
        calls = []

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                calls.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, json=None, headers=None):
                return mock.Mock(status_code=200)

        with mock.patch(
            "controller.card_cleanup.httpx.AsyncClient",
            new=FakeAsyncClient,
        ):
            cleaner = CardCleaner(
                "https://127.0.0.1:5569/release",
                "node-secret",
                ca_file="/etc/paddleocr/ca.pem",
                timeout_s=12,
                wait_s=3,
            )
            await cleaner.prepare(0, SequenceAgent([2048, 0]), 1024)

        self.assertEqual(
            calls,
            [
                {
                    "verify": "/etc/paddleocr/ca.pem",
                    "follow_redirects": False,
                    "timeout": 12.0,
                }
            ],
        )


if __name__ == "__main__":
    unittest.main()
