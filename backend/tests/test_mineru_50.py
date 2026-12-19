"""Aster 50 MinerU `/ocr/mineru` 入口适配与 API 任务保留配置测试。

覆盖：
1. MINERU_API_KEY / API_TASK_RETENTION_SECONDS 配置默认值、env 读取、不暴露设置。
2. MinerU 请求：尾斜杠、HTTPS 白名单附 key、HTTP/非白名单不带 key、
   allow_redirects=False、队列 status 404 不 POST start、200 idle 才 start。
3. 中心模式全局对象 ID：object_ids/task_ids 轮询、zip_ids -> object_id 下载、
   旧响应 task_ids 兼容、zip_urls 同源/相对解析与不安全回退。
4. ZIP 流式临时文件、空响应/非 200/非法 zip/zip slip 拒绝与临时文件清理、
   错误/日志不泄漏 key。
5. 管理面板 test-connection mineru 走 /health、带 key、禁重定向、错误脱敏。
6. task_engine API 任务 retention=0 保留文件/结果/DB（不调度清理），
   retention>0 调度并按配置延迟清理；Web 任务不受影响。
"""

import asyncio
import glob
import io
import os
import tempfile
import time
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import httpx

import backend.api.admin_settings_router as admin_settings_router
import backend.services.mineru_client as mineru_client
import backend.services.task_engine as task_engine
from backend.config import Settings

ROOT = Path(__file__).resolve().parents[2]


# ---------- fake aiohttp ----------

class _FakeContent:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.iter_chunked_called = False

    async def iter_chunked(self, size):
        self.iter_chunked_called = True
        for c in self._chunks:
            yield c


class _FakeResp:
    def __init__(self, status=200, payload=None, text="", chunks=None):
        self.status = status
        self._payload = payload if payload is not None else {}
        self._text = text
        self.content = _FakeContent(chunks or [])

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def json(self):
        return self._payload

    async def text(self):
        return self._text


class _FakeSession:
    def __init__(self, router, calls):
        self.router = router
        self.calls = calls

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def get(self, url, **kwargs):
        self.calls.append({"method": "GET", "url": url, "kwargs": kwargs})
        return self.router("GET", url, kwargs)

    def post(self, url, **kwargs):
        self.calls.append({"method": "POST", "url": url, "kwargs": kwargs})
        return self.router("POST", url, kwargs)


def _make_zip(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _settings(**overrides):
    values = dict(
        _env_file=None,
        mineru_service_url="https://192.168.0.50:8443/ocr/mineru",
        mineru_api_key="ak-mineru-secret",
        ocr_api_allowed_origins="https://192.168.0.50:8443",
        mineru_poll_interval=1,
        mineru_poll_timeout=5,
        mineru_query_timeout=5,
        mineru_upload_timeout=10,
        api_task_retention_seconds=30,
    )
    values.update(overrides)
    return Settings(**values)


class ConfigTest(unittest.IsolatedAsyncioTestCase):
    def test_mineru_api_key_default_and_env(self):
        self.assertEqual(Settings.model_fields["mineru_api_key"].default, "")
        with mock.patch.dict(os.environ, {"MINERU_API_KEY": "ak_menu_env"}, clear=False):
            s = Settings(_env_file=None)
        self.assertEqual(s.mineru_api_key, "ak_menu_env")

    def test_retention_default_and_env(self):
        self.assertEqual(
            Settings.model_fields["api_task_retention_seconds"].default, 30,
        )
        with mock.patch.dict(os.environ, {"API_TASK_RETENTION_SECONDS": "0"}, clear=False):
            s = Settings(_env_file=None)
        self.assertEqual(s.api_task_retention_seconds, 0)

    def test_env_example_has_entries(self):
        content = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("MINERU_API_KEY=", content)
        self.assertIn("API_TASK_RETENTION_SECONDS=30", content)
        self.assertIn("MINERU_SERVICE_URL", content)

    async def test_admin_settings_does_not_expose_new_fields(self):
        with mock.patch.object(admin_settings_router, "_require_admin",
                               mock.AsyncMock()):
            res = await admin_settings_router.get_admin_settings(object())
        self.assertNotIn("mineru_api_key", res["settings"])
        self.assertNotIn("api_task_retention_seconds", res["settings"])


# ---------- MinerU client ----------

class MineruClientTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.upload = os.path.join(self.tmp.name, "input.pdf")
        with open(self.upload, "wb") as f:
            f.write(b"fake-pdf")
        self.result_dir = os.path.join(self.tmp.name, "results", "task-1")

    def _router_happy(self, zip_bytes, submit):
        def router(method, url, kwargs):
            if url.endswith("/api/queue/status"):
                return _FakeResp(404, text="unknown_ocr_route")
            if method == "POST" and url.endswith("/api/upload_with_progress"):
                return _FakeResp(200, payload=submit)
            if method == "GET" and "/api/task/" in url:
                return _FakeResp(200, payload={"status": "completed", "progress": 100})
            if method == "GET" and "download" in url:
                mid = len(zip_bytes) // 2
                return _FakeResp(200, chunks=[zip_bytes[:mid], zip_bytes[mid:]])
            raise AssertionError(f"unexpected request {method} {url}")
        return router

    async def test_https_allowlist_global_ids_and_streaming(self):
        settings = _settings()
        zip_bytes = _make_zip({"vlm/out.md": "识别结果".encode()})
        submit = {
            "object_ids": ["obj_task_1"],
            "task_ids": ["obj_task_1"],
            "zip_ids": ["obj_zip_1"],
            "zip_urls": ["/api/objects/obj_zip_1/content"],
        }
        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(self._router_happy(zip_bytes, submit), calls),
                ):
            result = await mineru_client.process_mineru(self.upload, self.result_dir)

        self.assertEqual(result["markdown"], "识别结果")
        urls = [(c["method"], c["url"]) for c in calls]
        self.assertIn(("POST", "https://192.168.0.50:8443/ocr/mineru/api/upload_with_progress"), urls)
        self.assertIn(("GET", "https://192.168.0.50:8443/ocr/mineru/api/task/obj_task_1"), urls)
        self.assertIn(("GET", "https://192.168.0.50:8443/ocr/mineru/api/download_zip"), urls)
        # 尾斜杠不产生 //
        for _, url in urls:
            self.assertNotIn("//", url[len("https://"):])
        # 每次请求都带 key + 禁重定向
        for c in calls:
            self.assertEqual(c["kwargs"]["headers"], {"X-Api-Key": "ak-mineru-secret"})
            self.assertIs(c["kwargs"]["allow_redirects"], False)
        # queue/status 404 不 POST queue/start
        self.assertFalse(any("queue/start" in c["url"] for c in calls))
        # ZIP 用 object_id 下载而非 task_id
        dl = [c for c in calls if c["url"].endswith("/api/download_zip")][0]
        self.assertEqual(dl["kwargs"]["params"], {"object_id": "obj_zip_1"})
        # 流式 + 临时文件已清理
        self.assertTrue(any(c["url"].endswith("/api/download_zip") for c in calls))
        parent = os.path.dirname(os.path.abspath(self.result_dir))
        self.assertEqual(glob.glob(os.path.join(parent, "mineru_*.zip.part")), [])
        self.assertTrue(os.path.isfile(os.path.join(self.result_dir, "vlm", "out.md")))

    async def test_legacy_task_ids_without_zip_ids(self):
        settings = _settings(mineru_service_url="https://192.168.0.50:8443/ocr/mineru/")
        zip_bytes = _make_zip({"out.md": b"legacy"})
        submit = {"task_ids": ["local_task_1"]}
        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(self._router_happy(zip_bytes, submit), calls),
                ):
            result = await mineru_client.process_mineru(self.upload, self.result_dir)
        self.assertEqual(result["markdown"], "legacy")
        self.assertTrue(any(c["url"].endswith("/api/task/local_task_1") for c in calls))
        dl = [c for c in calls if c["url"].endswith("/api/download_zip")][0]
        self.assertEqual(dl["kwargs"]["params"], {"task_id": "local_task_1"})

    async def test_http_target_never_sends_key(self):
        settings = _settings(mineru_service_url="http://192.168.0.71:5555")
        zip_bytes = _make_zip({"out.md": b"http"})

        def router(method, url, kwargs):
            if url.endswith("/api/queue/status"):
                return _FakeResp(200, payload={"queue_status": "running"})
            return self._router_happy(zip_bytes, {"task_ids": ["t1"]})(method, url, kwargs)

        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(router, calls),
                ):
            await mineru_client.process_mineru(self.upload, self.result_dir)
        self.assertTrue(calls)
        for c in calls:
            self.assertNotIn("X-Api-Key", c["kwargs"]["headers"])
            self.assertIs(c["kwargs"]["allow_redirects"], False)
        self.assertFalse(any("queue/start" in c["url"] for c in calls))

    async def test_non_allowlist_https_host_never_sends_key(self):
        settings = _settings(mineru_service_url="https://evil.example.com/ocr/mineru")
        zip_bytes = _make_zip({"out.md": b"evil"})
        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(
                        self._router_happy(zip_bytes, {"task_ids": ["t1"]}), calls,
                    ),
                ):
            await mineru_client.process_mineru(self.upload, self.result_dir)
        for c in calls:
            self.assertEqual(c["kwargs"]["headers"], {})
            self.assertNotIn("ak-mineru-secret", repr(c))

    async def test_queue_status_200_idle_posts_start_with_key(self):
        settings = _settings()
        zip_bytes = _make_zip({"out.md": b"ok"})

        def router(method, url, kwargs):
            if url.endswith("/api/queue/status"):
                return _FakeResp(200, payload={"queue_status": "idle"})
            if method == "POST" and url.endswith("/api/queue/start"):
                return _FakeResp(200, text="started")
            if method == "POST" and url.endswith("/api/upload_with_progress"):
                return _FakeResp(200, payload={"task_ids": ["t1"]})
            if method == "GET" and "/api/task/" in url:
                return _FakeResp(200, payload={"status": "completed", "progress": 100})
            if method == "GET" and "download" in url:
                return _FakeResp(200, chunks=[zip_bytes])
            raise AssertionError(f"unexpected {method} {url}")

        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(router, calls),
                ):
            await mineru_client.process_mineru(self.upload, self.result_dir)
        starts = [c for c in calls if c["url"].endswith("/api/queue/start")]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]["kwargs"]["headers"], {"X-Api-Key": "ak-mineru-secret"})
        self.assertIs(starts[0]["kwargs"]["allow_redirects"], False)

    async def test_queue_status_200_without_field_does_not_post_start(self):
        settings = _settings()
        zip_bytes = _make_zip({"out.md": b"ok"})

        def router(method, url, kwargs):
            if url.endswith("/api/queue/status"):
                return _FakeResp(200, payload={"error": "unknown_ocr_route"})
            return self._router_happy(zip_bytes, {"task_ids": ["t1"]})(method, url, kwargs)

        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(router, calls),
                ):
            await mineru_client.process_mineru(self.upload, self.result_dir)
        self.assertFalse(any("queue/start" in c["url"] for c in calls))

    async def test_zip_urls_relative_and_unsafe_fallback(self):
        settings = _settings()
        zip_bytes = _make_zip({"out.md": b"z"})
        # 相对/同源 zip_urls
        submit = {"task_ids": ["t1"], "zip_urls": ["/custom/download"]}
        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(self._router_happy(zip_bytes, submit), calls),
                ):
            await mineru_client.process_mineru(self.upload, self.result_dir)
        dl = [c for c in calls if c["method"] == "GET" and "download" in c["url"]][-1]
        self.assertEqual(dl["url"], "https://192.168.0.50:8443/custom/download")
        self.assertNotIn("params", dl["kwargs"])
        # 跨源 zip_urls 被拒绝，回退旧 task_id
        submit = {"task_ids": ["t2"], "zip_urls": ["https://evil.example.com/x.zip"]}
        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(self._router_happy(zip_bytes, submit), calls),
                ):
            await mineru_client.process_mineru(self.upload, self.result_dir)
        dl = [c for c in calls if c["url"].endswith("/api/download_zip")][-1]
        self.assertEqual(dl["kwargs"]["params"], {"task_id": "t2"})
        self.assertFalse(any("evil.example.com" in c["url"] for c in calls))

    async def test_upload_without_task_id_raises_without_key_leak(self):
        settings = _settings()
        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(
                        self._router_happy(b"", {"secret_field": "ak-mineru-secret"}), calls,
                    ),
                ):
            with self.assertRaises(Exception) as ctx:
                await mineru_client.process_mineru(self.upload, self.result_dir)
        self.assertIn("未返回任务 ID", str(ctx.exception))
        self.assertNotIn("ak-mineru-secret", str(ctx.exception))

    async def test_submit_error_redacts_key(self):
        settings = _settings()
        secret = "ak-mineru-secret"

        def router(method, url, kwargs):
            if url.endswith("/api/queue/status"):
                return _FakeResp(404, text="unknown_ocr_route")
            return _FakeResp(401, text=f"invalid key {secret}")

        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(router, calls),
                ):
            with self.assertRaises(Exception) as ctx:
                await mineru_client.process_mineru(self.upload, self.result_dir)
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

    async def test_poll_failed_redacts_key(self):
        settings = _settings()
        secret = "ak-mineru-secret"

        def router(method, url, kwargs):
            if url.endswith("/api/queue/status"):
                return _FakeResp(404, text="unknown_ocr_route")
            if method == "POST" and url.endswith("/api/upload_with_progress"):
                return _FakeResp(200, payload={"object_ids": ["obj_1"]})
            if "/api/task/" in url:
                return _FakeResp(200, payload={
                    "status": "failed", "progress": 10,
                    "error_message": f"engine rejected {secret}",
                })
            raise AssertionError(f"unexpected {method} {url}")

        calls = []
        with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                mock.patch.object(
                    mineru_client.aiohttp, "ClientSession",
                    side_effect=lambda *a, **k: _FakeSession(router, calls),
                ):
            with self.assertRaises(Exception) as ctx:
                await mineru_client.process_mineru(self.upload, self.result_dir)
        self.assertIn("MinerU 任务失败", str(ctx.exception))
        self.assertNotIn(secret, str(ctx.exception))

    async def test_download_empty_and_non_200_cleanup_temp(self):
        settings = _settings()
        for resp_kwargs, expected in (
            ({"status": 200, "chunks": []}, "为空"),
            ({"status": 200, "chunks": [b""]}, "为空"),
            ({"status": 401, "text": " denied"}, "下载失败 401"),
        ):
            def router(method, url, kwargs, _rk=resp_kwargs):
                if url.endswith("/api/queue/status"):
                    return _FakeResp(404, text="unknown_ocr_route")
                if method == "POST" and url.endswith("/api/upload_with_progress"):
                    return _FakeResp(200, payload={"task_ids": ["t1"]})
                if "/api/task/" in url:
                    return _FakeResp(200, payload={"status": "completed"})
                return _FakeResp(**_rk)

            calls = []
            with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                    mock.patch.object(
                        mineru_client.aiohttp, "ClientSession",
                        side_effect=lambda *a, **k: _FakeSession(router, calls),
                    ):
                with self.assertRaises(Exception) as ctx:
                    await mineru_client.process_mineru(self.upload, self.result_dir)
            self.assertIn(expected, str(ctx.exception))
            parent = os.path.dirname(os.path.abspath(self.result_dir))
            self.assertEqual(glob.glob(os.path.join(parent, "mineru_*.zip.part")), [])

    async def test_invalid_zip_and_zip_slip_rejected(self):
        settings = _settings()
        cases = [
            (b"not-a-zip", "不是有效的 ZIP", None),
            (_make_zip({}), "ZIP 为空", None),
            (_make_zip({"../evil.txt": b"pwn"}), "非法成员路径", "evil.txt"),
            (_make_zip({"..\\evil2.txt": b"pwn"}), "非法成员路径", "evil2.txt"),
        ]
        for payload, expected, forbidden in cases:
            def router(method, url, kwargs, _p=payload):
                if url.endswith("/api/queue/status"):
                    return _FakeResp(404, text="unknown_ocr_route")
                if method == "POST" and url.endswith("/api/upload_with_progress"):
                    return _FakeResp(200, payload={"task_ids": ["t1"]})
                if "/api/task/" in url:
                    return _FakeResp(200, payload={"status": "completed"})
                return _FakeResp(200, chunks=[_p])

            calls = []
            with mock.patch.object(mineru_client, "get_settings", return_value=settings), \
                    mock.patch.object(
                        mineru_client.aiohttp, "ClientSession",
                        side_effect=lambda *a, **k: _FakeSession(router, calls),
                    ):
                with self.assertRaises(Exception) as ctx:
                    await mineru_client.process_mineru(self.upload, self.result_dir)
            self.assertIn(expected, str(ctx.exception))
            parent = os.path.dirname(os.path.abspath(self.result_dir))
            if forbidden:
                self.assertFalse(os.path.exists(os.path.join(parent, forbidden)))
            self.assertEqual(glob.glob(os.path.join(parent, "mineru_*.zip.part")), [])


# ---------- admin test-connection ----------

class _FakeJsonRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _FakeHttpxResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    def json(self):
        return self._payload


class _FakeHttpxClient:
    calls = []
    init_kwargs = []
    raise_exc = None

    def __init__(self, timeout=None, follow_redirects=None):
        self.timeout = timeout
        _FakeHttpxClient.init_kwargs.append({
            "timeout": timeout, "follow_redirects": follow_redirects,
        })

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, url, headers=None):
        _FakeHttpxClient.calls.append({"url": url, "headers": headers})
        if _FakeHttpxClient.raise_exc is not None:
            raise _FakeHttpxClient.raise_exc
        return _FakeHttpxResponse(200, {"status": "ok"})


class AdminMineruTestConnectionTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        _FakeHttpxClient.calls = []
        _FakeHttpxClient.init_kwargs = []
        _FakeHttpxClient.raise_exc = None

    async def _call(self, settings):
        with mock.patch.object(admin_settings_router, "_require_admin",
                               mock.AsyncMock()), \
                mock.patch.object(admin_settings_router, "get_settings",
                                  return_value=settings), \
                mock.patch.object(httpx, "AsyncClient", _FakeHttpxClient):
            return await admin_settings_router.test_service_connection(
                _FakeJsonRequest({"service": "mineru"}),
            )

    def _ns(self, **overrides):
        values = dict(
            mineru_service_url="https://192.168.0.50:8443/ocr/mineru/",
            mineru_api_key="ak-menu-secret",
            ocr_api_allowed_origins="https://192.168.0.50:8443",
        )
        values.update(overrides)
        return types.SimpleNamespace(**values)

    async def test_mineru_health_with_key(self):
        res = await self._call(self._ns())
        self.assertTrue(res["ok"])
        self.assertEqual(
            _FakeHttpxClient.calls[0]["url"],
            "https://192.168.0.50:8443/ocr/mineru/health",
        )
        self.assertEqual(_FakeHttpxClient.calls[0]["headers"],
                         {"X-Api-Key": "ak-menu-secret"})
        self.assertIs(_FakeHttpxClient.init_kwargs[0]["follow_redirects"], False)

    async def test_mineru_http_or_non_allowlist_no_key(self):
        for ns in (
            self._ns(mineru_service_url="http://192.168.0.50:8443/ocr/mineru"),
            self._ns(mineru_service_url="https://evil.example.com/ocr/mineru"),
        ):
            _FakeHttpxClient.calls = []
            res = await self._call(ns)
            self.assertTrue(res["ok"])
            self.assertEqual(_FakeHttpxClient.calls[0]["headers"], {})

    async def test_mineru_non_200_false(self):
        class _Client(_FakeHttpxClient):
            async def get(self, url, headers=None):
                _FakeHttpxClient.calls.append({"url": url, "headers": headers})
                return _FakeHttpxResponse(503)

        with mock.patch.object(admin_settings_router, "_require_admin",
                               mock.AsyncMock()), \
                mock.patch.object(admin_settings_router, "get_settings",
                                  return_value=self._ns()), \
                mock.patch.object(httpx, "AsyncClient", _Client):
            res = await admin_settings_router.test_service_connection(
                _FakeJsonRequest({"service": "mineru"}),
            )
        self.assertFalse(res["ok"])
        self.assertIn("503", res["message"])

    async def test_mineru_error_redacts_key(self):
        _FakeHttpxClient.raise_exc = RuntimeError("boom ak-menu-secret")
        res = await self._call(self._ns())
        self.assertFalse(res["ok"])
        self.assertNotIn("ak-menu-secret", res["message"])
        self.assertIn("***", res["message"])


# ---------- API task retention ----------

class _FakeResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class _FakeDbSession:
    def __init__(self, priority, executed):
        self.priority = priority
        self.executed = executed

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt):
        self.executed.append(stmt)
        return _FakeResult(self.priority)

    async def commit(self):
        return None


class RetentionTest(unittest.IsolatedAsyncioTestCase):
    def _engine(self):
        return task_engine.TaskEngine()

    async def test_schedule_cleanup_retention_zero_does_nothing(self):
        engine = self._engine()
        settings = types.SimpleNamespace(api_task_retention_seconds=0)
        with mock.patch.object(task_engine, "get_settings", return_value=settings), \
                mock.patch.object(engine, "_cleanup_api_task",
                                  new=mock.AsyncMock()) as cleanup:
            out = engine._schedule_api_cleanup(1, "/tmp/r", "/tmp/u")
            await asyncio.sleep(0)
        self.assertIsNone(out)
        cleanup.assert_not_called()

    async def test_schedule_cleanup_retention_positive_schedules(self):
        engine = self._engine()
        settings = types.SimpleNamespace(api_task_retention_seconds=5)
        with mock.patch.object(task_engine, "get_settings", return_value=settings), \
                mock.patch.object(engine, "_cleanup_api_task",
                                  new=mock.AsyncMock()) as cleanup:
            out = engine._schedule_api_cleanup(1, "/tmp/r", "/tmp/u")
            self.assertIsNotNone(out)
            await asyncio.sleep(0)
        cleanup.assert_awaited_once_with(1, "/tmp/r", "/tmp/u")

    async def test_cleanup_task_retention_zero_keeps_files_and_db(self):
        engine = self._engine()
        with tempfile.TemporaryDirectory() as tmp:
            result_dir = os.path.join(tmp, "result")
            upload_dir = os.path.join(tmp, "upload")
            os.makedirs(result_dir)
            os.makedirs(upload_dir)
            upload_file = os.path.join(upload_dir, "a.pdf")
            with open(os.path.join(result_dir, "result.md"), "w") as f:
                f.write("keep")
            with open(upload_file, "w") as f:
                f.write("src")
            settings = types.SimpleNamespace(api_task_retention_seconds=0)
            with mock.patch.object(task_engine, "get_settings", return_value=settings), \
                    mock.patch.object(task_engine.asyncio, "sleep",
                                      new=mock.AsyncMock()) as sleep, \
                    mock.patch.object(task_engine, "async_session",
                                      side_effect=AssertionError("retention=0 不应操作 DB")):
                await engine._cleanup_api_task(1, result_dir, upload_file)
            self.assertTrue(os.path.isfile(os.path.join(result_dir, "result.md")))
            self.assertTrue(os.path.isfile(upload_file))
            sleep.assert_not_called()

    async def test_cleanup_task_retention_positive_sleeps_and_cleans(self):
        engine = self._engine()
        executed = []
        with tempfile.TemporaryDirectory() as tmp:
            result_dir = os.path.join(tmp, "result")
            upload_dir = os.path.join(tmp, "upload")
            os.makedirs(result_dir)
            os.makedirs(upload_dir)
            upload_file = os.path.join(upload_dir, "a.pdf")
            with open(os.path.join(result_dir, "result.md"), "w") as f:
                f.write("del")
            with open(upload_file, "w") as f:
                f.write("src")
            settings = types.SimpleNamespace(api_task_retention_seconds=7)
            with mock.patch.object(task_engine, "get_settings", return_value=settings), \
                    mock.patch.object(task_engine.asyncio, "sleep",
                                      new=mock.AsyncMock()) as sleep, \
                    mock.patch.object(task_engine, "async_session",
                                      side_effect=lambda: _FakeDbSession(1, executed)):
                await engine._cleanup_api_task(1, result_dir, upload_file)
            sleep.assert_awaited_once_with(7)
            self.assertFalse(os.path.exists(result_dir))
            self.assertFalse(os.path.exists(upload_dir))
            self.assertTrue(executed)

    async def _finalize(self, engine, priority, retention):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        result_dir = os.path.join(tmp.name, "result")
        os.makedirs(result_dir)
        upload_dir = os.path.join(tmp.name, "upload")
        os.makedirs(upload_dir)
        src = os.path.join(upload_dir, "doc.docx")
        with open(src, "wb") as f:
            f.write(b"docx")
        executed = []
        settings = types.SimpleNamespace(api_task_retention_seconds=retention)
        with mock.patch.object(task_engine, "get_settings", return_value=settings), \
                mock.patch.object(task_engine, "async_session",
                                  side_effect=lambda: _FakeDbSession(priority, executed)), \
                mock.patch("backend.ws.progress.progress_manager") as pm, \
                mock.patch.object(task_engine.preview_service, "prewarm") as prewarm, \
                mock.patch.object(engine, "_cleanup_api_task",
                                  new=mock.AsyncMock()) as cleanup:
            pm.send_progress = mock.AsyncMock()
            await engine._finalize_direct_task(
                1, 2, result_dir, src, "doc.docx", "md", 1, time.monotonic(),
            )
            await asyncio.sleep(0)
        return {
            "result_dir": result_dir, "src": src, "executed": executed,
            "cleanup": cleanup, "prewarm": prewarm,
        }

    async def test_finalize_api_task_retention_zero_keeps_and_skips_cleanup(self):
        engine = self._engine()
        out = await self._finalize(engine, priority=1, retention=0)
        self.assertTrue(os.path.isfile(os.path.join(out["result_dir"], "result.md")))
        self.assertTrue(os.path.isfile(out["src"]))
        self.assertTrue(out["executed"])
        out["cleanup"].assert_not_called()
        out["prewarm"].assert_not_called()

    async def test_finalize_api_task_retention_positive_schedules_cleanup(self):
        engine = self._engine()
        out = await self._finalize(engine, priority=1, retention=30)
        out["cleanup"].assert_awaited_once()
        out["prewarm"].assert_not_called()

    async def test_finalize_web_task_unaffected(self):
        engine = self._engine()
        out = await self._finalize(engine, priority=0, retention=0)
        out["cleanup"].assert_not_called()
        out["prewarm"].assert_called_once()
        self.assertTrue(os.path.isfile(os.path.join(out["result_dir"], "result.md")))

    async def _run_engine(self, engine, priority, retention, engine_name="mineru"):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        upload_dir = os.path.join(tmp.name, "upload")
        os.makedirs(upload_dir)
        src = os.path.join(upload_dir, "a.pdf")
        with open(src, "wb") as f:
            f.write(b"%PDF-1.4")
        result_dir = os.path.join(tmp.name, "results", "1")
        os.makedirs(result_dir)
        fake_task = types.SimpleNamespace(
            output_formats='["markdown"]', force_ocr=False, priority=priority,
        )

        class _Session:
            def __init__(self):
                self.executed = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, stmt):
                self.executed.append(stmt)
                return _FakeResult(fake_task)

            async def commit(self):
                return None

        settings = types.SimpleNamespace(
            api_task_retention_seconds=retention,
            pdf_docx_direct_enabled=False,
        )
        with mock.patch.object(task_engine, "get_settings", return_value=settings), \
                mock.patch.object(task_engine, "async_session", side_effect=lambda: _Session()), \
                mock.patch.object(task_engine, "get_result_path", return_value=result_dir), \
                mock.patch("backend.utils.file_utils.get_result_path", return_value=result_dir), \
                mock.patch.object(engine, "_update_status", new=mock.AsyncMock()), \
                mock.patch.object(engine, "_update_field", new=mock.AsyncMock()), \
                mock.patch.object(engine, "_push_progress", new=mock.AsyncMock()), \
                mock.patch.object(engine, "_cleanup_api_task",
                                  new=mock.AsyncMock()) as cleanup, \
                mock.patch("backend.ws.progress.progress_manager") as pm, \
                mock.patch("backend.services.mineru_client.process_mineru",
                           new=mock.AsyncMock(return_value={
                               "markdown": "hello", "pages": 1,
                           })) as mineru, \
                mock.patch.object(task_engine.ocr_client, "recognize_ppocrv6",
                                  new=mock.AsyncMock(return_value={
                                      "markdown": "hello", "pages": 1,
                                  })):
            pm.send_progress = mock.AsyncMock()
            await engine._process_engine_task(
                1, 2, "a.pdf", src, engine_name, priority=priority,
            )
            await asyncio.sleep(0)

        if engine_name == "mineru":
            mineru.assert_awaited_once()
        out = {
            "result_dir": result_dir, "src": src,
            "cleanup": cleanup, "result": os.path.join(result_dir, "result.md"),
        }
        return out

    async def test_engine_api_task_retention_zero_keeps(self):
        engine = self._engine()
        out = await self._run_engine(engine, priority=1, retention=0)
        self.assertTrue(os.path.isfile(out["result"]))
        out["cleanup"].assert_not_called()

    async def test_engine_api_task_retention_positive_schedules_cleanup(self):
        engine = self._engine()
        out = await self._run_engine(engine, priority=1, retention=30)
        out["cleanup"].assert_awaited_once_with(1, out["result_dir"], out["src"])

    async def test_engine_api_task_ppocrv6_schedules_cleanup(self):
        engine = self._engine()
        out = await self._run_engine(engine, priority=1, retention=30, engine_name="ppocrv6")
        out["cleanup"].assert_awaited_once_with(1, out["result_dir"], out["src"])

    async def test_engine_web_and_admin_tasks_not_cleaned(self):
        engine = self._engine()
        for priority in (0, 2):
            out = await self._run_engine(engine, priority=priority, retention=30)
            out["cleanup"].assert_not_called()

    async def _run_pdf_to_dwg(self, engine, priority, retention):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        upload_dir = os.path.join(tmp.name, "upload")
        os.makedirs(upload_dir)
        src = os.path.join(upload_dir, "drawing.pdf")
        with open(src, "wb") as f:
            f.write(b"%PDF-1.4")
        dwg_path = os.path.join(upload_dir, "drawing.dwg")
        with open(dwg_path, "wb") as f:
            f.write(b"DWG")
        result_dir = os.path.join(tmp.name, "results", "1")
        os.makedirs(result_dir)
        fake_task = types.SimpleNamespace(
            id=1, user_id=2, input_filename="drawing.pdf",
            input_file_path=src, input_file_size=8,
            high_precision=False, force_ocr=0, engine="vl16",
            output_formats='["dwg"]', merge_pdf=0, priority=priority,
        )

        class _Session:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def execute(self, stmt):
                return _FakeResult(fake_task)

            async def commit(self):
                return None

        settings = types.SimpleNamespace(
            api_task_retention_seconds=retention,
            pdf_docx_direct_enabled=False,
        )
        with mock.patch.object(task_engine, "get_settings", return_value=settings), \
                mock.patch.object(task_engine, "async_session", side_effect=lambda: _Session()), \
                mock.patch.object(task_engine, "get_result_path", return_value=result_dir), \
                mock.patch.object(task_engine, "convert_pdf_to_dwg",
                                  new=mock.AsyncMock(return_value=dwg_path)), \
                mock.patch.object(engine, "_update_status", new=mock.AsyncMock()), \
                mock.patch.object(engine, "_update_field", new=mock.AsyncMock()), \
                mock.patch.object(engine, "_cleanup_api_task",
                                  new=mock.AsyncMock()) as cleanup, \
                mock.patch("backend.ws.progress.progress_manager") as pm:
            pm.send_progress = mock.AsyncMock()
            await engine._process_task(1)
            await asyncio.sleep(0)
        return {
            "result_dir": result_dir, "src": src, "cleanup": cleanup,
        }

    async def test_pdf_to_dwg_api_task_retention_positive_schedules_cleanup(self):
        engine = self._engine()
        out = await self._run_pdf_to_dwg(engine, priority=1, retention=30)
        self.assertTrue(os.path.isfile(os.path.join(out["result_dir"], "drawing.dwg")))
        out["cleanup"].assert_awaited_once_with(1, out["result_dir"], out["src"])

    async def test_pdf_to_dwg_api_task_retention_zero_keeps(self):
        engine = self._engine()
        out = await self._run_pdf_to_dwg(engine, priority=1, retention=0)
        out["cleanup"].assert_not_called()

    async def test_pdf_to_dwg_web_task_not_cleaned(self):
        engine = self._engine()
        out = await self._run_pdf_to_dwg(engine, priority=0, retention=30)
        out["cleanup"].assert_not_called()


if __name__ == "__main__":
    unittest.main()
