"""WebUI 后端访问 Aster 50 /paddleocr 路由的 API Key 鉴权测试。

覆盖：
1. OCR_API_KEY 配置默认空、可从环境读取。
2. VL /layout-parsing 与 PP-OCRv6 /ocr 请求在配置 key 时携带 X-Api-Key，空 key 不带。
3. health_check 携带 X-Api-Key。
4. 管理面板 test-connection 对 ocr / ppocrv6 携带 X-Api-Key，MinerU 保持无鉴权。
5. key 不出现在异常消息、日志、结果，也不暴露到管理面板 settings 返回值。
"""

import logging
import os
import tempfile
import types
import unittest
from unittest import mock

import httpx

import backend.api.admin_settings_router as admin_settings_router
import backend.services.ocr_client as ocr_client
from backend.config import Settings


class FakeResponse:
    def __init__(self, status, payload=None, text=""):
        self.status = status
        self._payload = payload if payload is not None else {}
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def text(self):
        return self._text

    async def json(self):
        return self._payload


class FakeClientSession:
    def __init__(self, responses, calls):
        self.responses = list(responses)
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, **kwargs):
        self.calls.append({"method": "POST", "url": url, "kwargs": kwargs})
        return self.responses.pop(0)

    def get(self, url, **kwargs):
        self.calls.append({"method": "GET", "url": url, "kwargs": kwargs})
        return self.responses.pop(0)


def _session_factory(calls, responses):
    def make_session(*_args, **_kwargs):
        return FakeClientSession(list(responses), calls)
    return make_session


def _settings(**overrides):
    values = dict(
        _env_file=None,
        ocr_service_url="https://192.168.0.50:8443/paddleocr",
        ppocrv6_service_url="https://192.168.0.50:8443/paddleocr",
        ocr_api_key="",
        ocr_retry_attempts=1,
    )
    values.update(overrides)
    return Settings(**values)


class ApiKeyConfigTest(unittest.TestCase):
    def test_default_empty(self):
        self.assertEqual(Settings.model_fields["ocr_api_key"].default, "")

    def test_reads_env(self):
        with mock.patch.dict(os.environ, {"OCR_API_KEY": "ak_from_env"}, clear=False):
            s = Settings(_env_file=None)
        self.assertEqual(s.ocr_api_key, "ak_from_env")

    def test_env_example_has_empty_key(self):
        from pathlib import Path
        root = Path(__file__).resolve().parents[2]
        content = (root / ".env.example").read_text(encoding="utf-8")
        self.assertIn("OCR_API_KEY=\n", content)
        self.assertIn("OCR_API_ALLOWED_ORIGINS=", content)
        self.assertIn("PPOCRV6_SERVICE_URL", content)

    def test_allowed_origins_default_and_env(self):
        self.assertEqual(
            Settings.model_fields["ocr_api_allowed_origins"].default,
            "https://192.168.0.50:8443",
        )
        with mock.patch.dict(os.environ, {
            "OCR_API_ALLOWED_ORIGINS": "https://a.example.com,https://b.example.com:8443",
        }, clear=False):
            s = Settings(_env_file=None)
        self.assertEqual(
            s.ocr_api_allowed_origins,
            "https://a.example.com,https://b.example.com:8443",
        )


class OcrClientHeaderTest(unittest.IsolatedAsyncioTestCase):
    async def test_vl_layout_parsing_sends_api_key(self):
        calls = []
        settings = _settings(ocr_api_key="ak-vl-secret")
        responses = [FakeResponse(200, payload={"errorCode": 0, "result": {}})]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            data = await ocr_client.ocr_client._call_layout_parsing(
                "Zm9v", file_type=0, timeout=10,
            )
        self.assertEqual(data["errorCode"], 0)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0]["url"],
            "https://192.168.0.50:8443/paddleocr/layout-parsing",
        )
        self.assertEqual(calls[0]["kwargs"]["headers"], {"X-Api-Key": "ak-vl-secret"})
        self.assertIs(calls[0]["kwargs"]["allow_redirects"], False)

    async def test_http_target_never_sends_api_key(self):
        calls = []
        settings = _settings(
            ocr_service_url="http://192.168.0.50:8443/paddleocr",
            ppocrv6_service_url="http://192.168.0.50:8443/paddleocr",
            ocr_api_key="ak-http-secret",
        )
        responses = [FakeResponse(200, payload={"errorCode": 0, "result": {}})]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            await ocr_client.ocr_client._call_layout_parsing("Zm9v", file_type=0, timeout=10)
        self.assertNotIn("headers", calls[0]["kwargs"])
        # health_check 同样不带
        calls = []
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(
                                      calls, [FakeResponse(200, payload={"errorCode": 0})])):
            self.assertTrue(await ocr_client.ocr_client.health_check())
        self.assertNotIn("headers", calls[0]["kwargs"])
        # PP-OCRv6 同样不带
        calls = []
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-image")
            path = f.name
        try:
            with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=_session_factory(
                                          calls, [FakeResponse(200, payload={"errorCode": 0, "result": {"ocrResults": []}})])):
                await ocr_client.ocr_client.recognize_ppocrv6(path, is_pdf=False)
        finally:
            os.unlink(path)
        self.assertNotIn("headers", calls[0]["kwargs"])

    async def test_non_allowlist_https_host_gets_no_api_key(self):
        base = "https://evil.example.com/paddleocr"
        settings = _settings(
            ocr_service_url=base,
            ppocrv6_service_url=base,
            ocr_api_key="ak-evil-secret",
        )
        calls = []
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(
                                      calls, [FakeResponse(200, payload={"errorCode": 0})])):
            await ocr_client.ocr_client._call_layout_parsing("Zm9v", file_type=0, timeout=10)
        self.assertNotIn("headers", calls[0]["kwargs"])
        self.assertNotIn("ak-evil-secret", repr(calls[0]))
        calls = []
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(
                                      calls, [FakeResponse(200, payload={"errorCode": 0})])):
            await ocr_client.ocr_client.health_check()
        self.assertNotIn("headers", calls[0]["kwargs"])
        calls = []
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-image")
            path = f.name
        try:
            with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=_session_factory(
                                          calls, [FakeResponse(200, payload={"errorCode": 0, "result": {"ocrResults": []}})])):
                await ocr_client.ocr_client.recognize_ppocrv6(path, is_pdf=False)
        finally:
            os.unlink(path)
        self.assertNotIn("headers", calls[0]["kwargs"])

    async def test_origin_match_ignores_url_path_and_uses_comma_list(self):
        # 允许列表多条 + URL 带路径，origin 仍严格匹配
        settings = _settings(
            ocr_service_url="https://192.168.0.50:8443/paddleocr/v1/",
            ppocrv6_service_url="https://192.168.0.50:8443/paddleocr/",
            ocr_api_key="ak-path-secret",
            ocr_api_allowed_origins=(
                "https://other.example.com, https://192.168.0.50:8443"
            ),
        )
        calls = []
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(
                                      calls, [FakeResponse(200, payload={"errorCode": 0})])):
            await ocr_client.ocr_client._call_layout_parsing("Zm9v", file_type=0, timeout=10)
        self.assertEqual(calls[0]["kwargs"]["headers"], {"X-Api-Key": "ak-path-secret"})
        # 子域名或不同端口不算匹配
        not_allowed = _settings(
            ocr_service_url="https://192.168.0.50:8444/paddleocr",
            ocr_api_key="ak-path-secret",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        calls = []
        with mock.patch.object(ocr_client, "get_settings", return_value=not_allowed), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(
                                      calls, [FakeResponse(200, payload={"errorCode": 0})])):
            await ocr_client.ocr_client._call_layout_parsing("Zm9v", file_type=0, timeout=10)
        self.assertNotIn("headers", calls[0]["kwargs"])

    async def test_vl_without_key_sends_no_auth_header(self):
        calls = []
        settings = _settings(ocr_api_key="")
        responses = [FakeResponse(200, payload={"errorCode": 0, "result": {}})]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            await ocr_client.ocr_client._call_layout_parsing(
                "Zm9v", file_type=0, timeout=10,
            )
        self.assertNotIn("headers", calls[0]["kwargs"])

    async def test_trailing_slash_urls_have_no_double_slash(self):
        base = "https://192.168.0.50:8443/paddleocr/"
        settings = _settings(
            ocr_service_url=base,
            ppocrv6_service_url=base,
            ocr_api_key="ak-slash",
            ocr_retry_attempts=1,
        )
        # VL /layout-parsing
        calls = []
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(
                                      calls, [FakeResponse(200, payload={"errorCode": 0})])):
            await ocr_client.ocr_client._call_layout_parsing("Zm9v", file_type=0, timeout=10)
        self.assertEqual(calls[0]["url"],
                         "https://192.168.0.50:8443/paddleocr/layout-parsing")
        # health_check
        calls = []
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(
                                      calls, [FakeResponse(200, payload={"errorCode": 0})])):
            self.assertTrue(await ocr_client.ocr_client.health_check())
        self.assertEqual(calls[0]["url"], "https://192.168.0.50:8443/paddleocr/health")
        # PP-OCRv6 /ocr
        calls = []
        ok_payload = {"errorCode": 0, "result": {"ocrResults": []}}
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-image")
            path = f.name
        try:
            with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=_session_factory(
                                          calls, [FakeResponse(200, payload=ok_payload)])):
                await ocr_client.ocr_client.recognize_ppocrv6(path, is_pdf=False)
        finally:
            os.unlink(path)
        self.assertEqual(calls[0]["url"], "https://192.168.0.50:8443/paddleocr/ocr")
        for url in (
            "https://192.168.0.50:8443/paddleocr/layout-parsing",
            "https://192.168.0.50:8443/paddleocr/health",
            "https://192.168.0.50:8443/paddleocr/ocr",
        ):
            self.assertNotIn("//", url[len("https://"):])

    async def test_retries_keep_api_key_on_every_attempt(self):
        calls = []
        settings = _settings(ocr_api_key="ak-retry", ocr_retry_attempts=3,
                             ocr_retry_backoff=1)
        pending = [
            FakeResponse(503, text="lease_unavailable"),
            FakeResponse(504, text="engine_load_timeout"),
            FakeResponse(200, payload={"errorCode": 0, "result": {}}),
        ]

        def make_session(*_args, **_kwargs):
            return FakeClientSession([pending.pop(0)], calls)

        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=make_session), \
                mock.patch.object(ocr_client.asyncio, "sleep", new=mock.AsyncMock()):
            data = await ocr_client.ocr_client._call_layout_parsing(
                "Zm9v", file_type=0, timeout=10,
            )
        self.assertEqual(data["errorCode"], 0)
        self.assertEqual(len(calls), 3)
        for call in calls:
            self.assertEqual(call["kwargs"]["headers"], {"X-Api-Key": "ak-retry"})

    async def test_v6_ocr_sends_api_key(self):
        calls = []
        settings = _settings(ocr_api_key="ak-v6-secret")
        ok_payload = {
            "errorCode": 0,
            "result": {"ocrResults": [{"prunedResult": {"rec_texts": ["ok"]}}]},
        }
        responses = [FakeResponse(200, payload=ok_payload)]
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-image")
            path = f.name
        try:
            with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=_session_factory(calls, responses)):
                result = await ocr_client.ocr_client.recognize_ppocrv6(
                    path, is_pdf=False,
                )
        finally:
            os.unlink(path)
        self.assertEqual(result["markdown"], "ok")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]["url"], "https://192.168.0.50:8443/paddleocr/ocr")
        self.assertEqual(calls[0]["kwargs"]["headers"], {"X-Api-Key": "ak-v6-secret"})

    async def test_health_check_sends_api_key(self):
        calls = []
        settings = _settings(ocr_api_key="ak-health-secret")
        responses = [FakeResponse(200, payload={"errorCode": 0})]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            ok = await ocr_client.ocr_client.health_check()
        self.assertTrue(ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0]["url"],
            "https://192.168.0.50:8443/paddleocr/health",
        )
        self.assertEqual(calls[0]["kwargs"]["headers"], {"X-Api-Key": "ak-health-secret"})
        self.assertIs(calls[0]["kwargs"]["allow_redirects"], False)

    async def test_health_check_without_key_sends_no_auth_header(self):
        calls = []
        settings = _settings(ocr_api_key="")
        responses = [FakeResponse(200, payload={"errorCode": 0})]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            self.assertTrue(await ocr_client.ocr_client.health_check())
        self.assertNotIn("headers", calls[0]["kwargs"])

    async def test_health_check_non_200_returns_false_without_key_leak(self):
        secret = "ak-health-non200-secret"
        calls = []
        settings = _settings(ocr_api_key=secret)
        responses = [FakeResponse(401, payload={"detail": "unauthorized"})]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            with self.assertNoLogs(ocr_client.logger, level=logging.WARNING):
                ok = await ocr_client.ocr_client.health_check()
        self.assertFalse(ok)
        self.assertEqual(calls[0]["kwargs"]["headers"], {"X-Api-Key": secret})

    async def test_health_check_exception_returns_false_without_key_leak(self):
        secret = "ak-health-exc-secret"
        settings = _settings(ocr_api_key=secret)
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=RuntimeError("secret-connection-failed")):
            with self.assertNoLogs(ocr_client.logger, level=logging.WARNING):
                ok = await ocr_client.ocr_client.health_check()
        self.assertFalse(ok)

    async def test_error_and_logs_do_not_leak_key(self):
        secret = "ak-very-secret-value"
        calls = []
        settings = _settings(
            ocr_api_key=secret, ocr_retry_attempts=2, ocr_retry_backoff=1,
        )
        responses = [FakeResponse(503, text="busy"), FakeResponse(503, text="busy")]
        with self.assertLogs(ocr_client.logger, level=logging.WARNING) as logs:
            with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=_session_factory(calls, responses)), \
                    mock.patch.object(ocr_client.asyncio, "sleep",
                                      new=mock.AsyncMock()):
                with self.assertRaises(Exception) as ctx:
                    await ocr_client.ocr_client._call_layout_parsing(
                        "Zm9v", file_type=0, timeout=10,
                    )
        self.assertNotIn(secret, str(ctx.exception))
        self.assertNotIn(secret, "\n".join(logs.output))

    async def test_success_result_does_not_contain_key(self):
        secret = "ak-result-secret"
        calls = []
        settings = _settings(ocr_api_key=secret)
        ok_payload = {
            "errorCode": 0,
            "result": {"ocrResults": [{"prunedResult": {"rec_texts": ["hi"]}}]},
        }
        responses = [FakeResponse(200, payload=ok_payload)]
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-image")
            path = f.name
        try:
            with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=_session_factory(calls, responses)):
                result = await ocr_client.ocr_client.recognize_ppocrv6(
                    path, is_pdf=False,
                )
        finally:
            os.unlink(path)
        self.assertNotIn(secret, repr(result))


class FakeHttpxResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class FakeHttpxClient:
    calls = []
    init_kwargs = []

    def __init__(self, timeout=None, follow_redirects=None):
        self.timeout = timeout
        self.follow_redirects = follow_redirects
        FakeHttpxClient.init_kwargs.append({
            "timeout": timeout,
            "follow_redirects": follow_redirects,
        })

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, headers=None):
        FakeHttpxClient.calls.append({"url": url, "headers": headers})
        return FakeHttpxResponse(200, {"errorCode": 0, "queue_status": "running"})


class _FakeJsonRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class AdminTestConnectionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        FakeHttpxClient.calls = []
        FakeHttpxClient.init_kwargs = []

    async def _call(self, service, settings):
        with mock.patch.object(admin_settings_router, "_require_admin",
                               mock.AsyncMock()), \
                mock.patch.object(admin_settings_router, "get_settings",
                                  return_value=settings), \
                mock.patch.object(httpx, "AsyncClient", FakeHttpxClient):
            return await admin_settings_router.test_service_connection(
                _FakeJsonRequest({"service": service}),
            )

    async def test_ocr_test_connection_sends_api_key(self):
        settings = types.SimpleNamespace(
            ocr_service_url="https://192.168.0.50:8443/paddleocr",
            ppocrv6_service_url="https://192.168.0.50:8443/paddleocr",
            mineru_service_url="http://192.168.0.71:5555",
            ocr_api_key="ak-admin-ocr",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        res = await self._call("ocr", settings)
        self.assertTrue(res["ok"])
        self.assertEqual(FakeHttpxClient.calls[0]["url"],
                         "https://192.168.0.50:8443/paddleocr/health")
        self.assertEqual(FakeHttpxClient.calls[0]["headers"],
                         {"X-Api-Key": "ak-admin-ocr"})
        self.assertIs(FakeHttpxClient.init_kwargs[0]["follow_redirects"], False)

    async def test_ppocrv6_test_connection_sends_api_key(self):
        settings = types.SimpleNamespace(
            ocr_service_url="https://192.168.0.50:8443/paddleocr",
            ppocrv6_service_url="https://192.168.0.50:8443/paddleocr",
            mineru_service_url="http://192.168.0.71:5555",
            ocr_api_key="ak-admin-v6",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        res = await self._call("ppocrv6", settings)
        self.assertTrue(res["ok"])
        self.assertEqual(FakeHttpxClient.calls[0]["url"],
                         "https://192.168.0.50:8443/paddleocr/health")
        self.assertEqual(FakeHttpxClient.calls[0]["headers"],
                         {"X-Api-Key": "ak-admin-v6"})
        self.assertIs(FakeHttpxClient.init_kwargs[0]["follow_redirects"], False)

    async def test_ocr_test_connection_http_target_has_no_key(self):
        settings = types.SimpleNamespace(
            ocr_service_url="http://192.168.0.50:8443/paddleocr",
            ppocrv6_service_url="http://192.168.0.50:8443/paddleocr",
            mineru_service_url="http://192.168.0.71:5555",
            ocr_api_key="ak-admin-http",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        res = await self._call("ocr", settings)
        self.assertTrue(res["ok"])
        self.assertEqual(FakeHttpxClient.calls[0]["headers"], {})

    async def test_ocr_test_connection_non_allowlist_host_has_no_key(self):
        settings = types.SimpleNamespace(
            ocr_service_url="https://evil.example.com/paddleocr",
            ppocrv6_service_url="https://evil.example.com/paddleocr",
            mineru_service_url="http://192.168.0.71:5555",
            ocr_api_key="ak-admin-evil",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        res = await self._call("ocr", settings)
        self.assertTrue(res["ok"])
        self.assertEqual(FakeHttpxClient.calls[0]["headers"], {})
        self.assertNotIn("ak-admin-evil", repr(FakeHttpxClient.calls[0]))

    async def test_mineru_test_connection_has_no_api_key(self):
        settings = types.SimpleNamespace(
            ocr_service_url="https://192.168.0.50:8443/paddleocr",
            ppocrv6_service_url="https://192.168.0.50:8443/paddleocr",
            mineru_service_url="http://192.168.0.71:5555",
            ocr_api_key="ak-should-not-go-to-mineru",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        res = await self._call("mineru", settings)
        self.assertTrue(res["ok"])
        self.assertEqual(FakeHttpxClient.calls[0]["url"],
                         "http://192.168.0.71:5555/api/queue/status")
        self.assertIsNone(FakeHttpxClient.calls[0]["headers"])
        self.assertNotIn("ak-should-not-go-to-mineru", repr(FakeHttpxClient.calls[0]))
        self.assertIs(FakeHttpxClient.init_kwargs[0]["follow_redirects"], False)

    async def test_ocr_without_key_sends_no_auth_header(self):
        settings = types.SimpleNamespace(
            ocr_service_url="http://localhost:5564",
            ppocrv6_service_url="http://localhost:5561",
            mineru_service_url="http://192.168.0.71:5555",
            ocr_api_key="",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        res = await self._call("ocr", settings)
        self.assertTrue(res["ok"])
        self.assertEqual(FakeHttpxClient.calls[0]["headers"], {})

    async def test_admin_settings_does_not_expose_api_key(self):
        settings = _settings(ocr_api_key="ak-hidden")
        with mock.patch.object(admin_settings_router, "_require_admin",
                               mock.AsyncMock()), \
                mock.patch.object(admin_settings_router, "get_settings",
                                  return_value=settings):
            res = await admin_settings_router.get_admin_settings(object())
        self.assertNotIn("ocr_api_key", res["settings"])
        self.assertNotIn("ocr_api_allowed_origins", res["settings"])
        self.assertNotIn("ak-hidden", repr(res))


    async def test_health_check_accepts_new_gateway_health_without_error_code(self):
        calls = []
        settings = _settings(ocr_api_key="ak-health-secret")
        payload = {
            "ok": True, "gateway": "0.4.0", "domain": "PADDLEOCR",
            "controller": {"ok": True, "state": "idle"},
            "engines_state": "known",
            "engines": {"vl": {"ready": False, "state": "idle"},
                        "v6": {"ready": False, "state": "idle"}},
            "serving": 0, "waiting": 0, "oldest_wait_s": 0.0,
        }
        responses = [FakeResponse(200, payload=payload)]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            self.assertTrue(await ocr_client.ocr_client.health_check())
        self.assertEqual(calls[0]["url"], "https://192.168.0.50:8443/paddleocr/health")
        self.assertEqual(calls[0]["kwargs"]["headers"], {"X-Api-Key": "ak-health-secret"})

    async def test_health_check_non_2xx_with_error_code_zero_is_false(self):
        calls = []
        settings = _settings(ocr_api_key="ak-health-secret")
        responses = [FakeResponse(500, payload={"errorCode": 0})]
        with mock.patch.object(ocr_client, "get_settings", return_value=settings), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                  side_effect=_session_factory(calls, responses)):
            self.assertFalse(await ocr_client.ocr_client.health_check())

if __name__ == "__main__":
    unittest.main()
