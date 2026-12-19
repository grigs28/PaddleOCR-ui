"""PP-OCRv6 全局启用开关与冷启动重试（Task 2，1.5.10）。

覆盖：
1. 新安装默认 ``ppocrv6_enabled=false``，``.env.example`` 同步为 false。
2. 管理后台 bool 在线解析/写回（含字符串布尔与非法值），.env 写回小写。
3. 普通用户只读 capabilities，管理员写接口拒绝普通用户。
4. ``/tasks`` 与 ``/convert/markdown`` 在写上传文件前拒绝禁用/非法引擎，
   非法引擎不得静默降级 MinerU。
5. 关闭开关不触碰历史/在途任务（任务引擎与 v6 客户端不读取该开关）。
6. v6 客户端复用 503/504 退避重试与总预算，重试次数有限。
"""

import asyncio
import os
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from fastapi import HTTPException

import backend.api.admin_router as admin_router
import backend.api.admin_settings_router as admin_settings_router
import backend.api.convert_router as convert_router
import backend.api.ocr_router as ocr_router
import backend.services.ocr_client as ocr_client
import backend.services.task_engine as task_engine
from backend.config import Settings
from backend.utils import engine_utils

ROOT = Path(__file__).resolve().parents[2]


class _FakeJsonRequest:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class _FakeUser:
    def __init__(self, is_admin):
        self.is_admin = is_admin


class _FakeScalarResult:
    def __init__(self, user):
        self._user = user

    def scalar_one_or_none(self):
        return self._user


class _FakeSession:
    def __init__(self, user):
        self._user = user

    async def execute(self, _query):
        return _FakeScalarResult(self._user)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class SettingsDefaultTest(unittest.TestCase):
    def test_default_disabled(self):
        self.assertIs(Settings.model_fields["ppocrv6_enabled"].default, False)

    def test_env_example_defaults_to_false(self):
        content = (ROOT / ".env.example").read_text(encoding="utf-8")
        self.assertIn("PPOCRV6_ENABLED=false", content)

    def test_bool_env_parsing(self):
        self.assertFalse(Settings(_env_file=None, ppocrv6_enabled="false").ppocrv6_enabled)
        self.assertTrue(Settings(_env_file=None, ppocrv6_enabled="true").ppocrv6_enabled)


class AdminBoolSettingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.settings = Settings(_env_file=None)

    async def _update(self, body):
        saved = []
        with mock.patch.object(admin_settings_router, "_require_admin", mock.AsyncMock()), \
                mock.patch.object(admin_settings_router, "get_settings", return_value=self.settings), \
                mock.patch.object(admin_settings_router, "_save_to_env",
                                  side_effect=lambda updates: saved.append(dict(updates))):
            result = await admin_settings_router.update_admin_settings(
                _FakeJsonRequest(body)
            )
        return result, saved

    async def test_admin_can_enable_with_bool(self):
        result, saved = await self._update({"ppocrv6_enabled": True})
        self.assertIs(self.settings.ppocrv6_enabled, True)
        self.assertIs(result["updated"]["ppocrv6_enabled"], True)
        self.assertEqual(saved, [{"ppocrv6_enabled": True}])

    async def test_admin_can_disable_with_string(self):
        self.settings.ppocrv6_enabled = True
        result, _saved = await self._update({"ppocrv6_enabled": "false"})
        self.assertIs(self.settings.ppocrv6_enabled, False)
        self.assertIs(result["updated"]["ppocrv6_enabled"], False)

    async def test_invalid_bool_is_rejected(self):
        with self.assertRaises(HTTPException) as ctx:
            await self._update({"ppocrv6_enabled": "maybe"})
        self.assertEqual(ctx.exception.status_code, 400)

    def test_env_writeback_uses_lowercase_bool(self):
        with tempfile.TemporaryDirectory() as tmp:
            env_path = os.path.join(tmp, ".env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("DB_HOST=localhost\n")
            admin_settings_router._save_to_env(
                {"ppocrv6_enabled": False}, env_path=env_path
            )
            with open(env_path, encoding="utf-8") as f:
                content = f.read()
        self.assertIn("PPOCRV6_ENABLED=false", content)

    async def test_non_admin_is_rejected_by_admin_guard(self):
        with mock.patch.object(admin_router, "_get_user_id", mock.AsyncMock(return_value=7)), \
                mock.patch.object(admin_router, "async_session",
                                  lambda: _FakeSession(_FakeUser(False))):
            with self.assertRaises(HTTPException) as ctx:
                await admin_router._require_admin(object())
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_admin_guard_allows_admin(self):
        with mock.patch.object(admin_router, "_get_user_id", mock.AsyncMock(return_value=7)), \
                mock.patch.object(admin_router, "async_session",
                                  lambda: _FakeSession(_FakeUser(True))):
            self.assertEqual(await admin_router._require_admin(object()), 7)


class CapabilitiesTest(unittest.IsolatedAsyncioTestCase):
    async def _get(self, enabled):
        settings = types.SimpleNamespace(ppocrv6_enabled=enabled)
        with mock.patch.object(ocr_router, "_get_user_id", mock.AsyncMock(return_value=3)), \
                mock.patch.object(ocr_router, "get_settings", return_value=settings):
            return await ocr_router.get_engine_capabilities(object())

    async def test_returns_only_flag_for_normal_user(self):
        self.assertEqual(await self._get(True), {"ppocrv6_enabled": True})
        self.assertEqual(await self._get(False), {"ppocrv6_enabled": False})

    async def test_response_has_no_address_or_token(self):
        data = await self._get(True)
        self.assertEqual(set(data), {"ppocrv6_enabled"})
        rendered = repr(data).lower()
        for secret in ("http", "url", "token", "apikey", "192.168"):
            self.assertNotIn(secret, rendered)


class ValidateEngineTest(unittest.TestCase):
    def _with_enabled(self, enabled):
        return mock.patch.object(
            engine_utils,
            "get_settings",
            return_value=types.SimpleNamespace(ppocrv6_enabled=enabled),
        )

    def test_disabled_v6_is_rejected_with_stable_error(self):
        with self._with_enabled(False):
            with self.assertRaises(HTTPException) as ctx:
                engine_utils.validate_engine("ppocrv6")
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, engine_utils.PPOCRV6_DISABLED_DETAIL)

    def test_enabled_v6_is_accepted(self):
        with self._with_enabled(True):
            self.assertEqual(engine_utils.validate_engine("ppocrv6"), "ppocrv6")

    def test_unknown_engine_is_rejected_not_downgraded(self):
        with self._with_enabled(True):
            with self.assertRaises(HTTPException) as ctx:
                engine_utils.validate_engine("nope")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn(engine_utils.INVALID_ENGINE_DETAIL, ctx.exception.detail)

    def test_empty_engine_keeps_legacy_default(self):
        with self._with_enabled(True):
            self.assertEqual(engine_utils.validate_engine(""), "mineru")


class RouterRejectsBeforeUploadTest(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _upload(filename):
        return types.SimpleNamespace(filename=filename)

    async def test_task_router_rejects_disabled_v6_before_writing(self):
        with mock.patch.object(ocr_router, "_get_user_id_and_priority",
                               mock.AsyncMock(return_value=(1, 0))), \
                mock.patch.object(ocr_router, "generate_task_id",
                                  side_effect=AssertionError("不应创建上传目录")), \
                mock.patch.object(ocr_router, "get_upload_path",
                                  side_effect=AssertionError("不应计算上传路径")), \
                mock.patch.object(engine_utils, "get_settings",
                                  return_value=types.SimpleNamespace(ppocrv6_enabled=False)):
            with self.assertRaises(HTTPException) as ctx:
                await ocr_router.create_task(
                    request=object(), file=object(), engine="ppocrv6"
                )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_task_router_rejects_unknown_engine_before_writing(self):
        with mock.patch.object(ocr_router, "_get_user_id_and_priority",
                               mock.AsyncMock(return_value=(1, 0))), \
                mock.patch.object(ocr_router, "generate_task_id",
                                  side_effect=AssertionError("不应创建上传目录")), \
                mock.patch.object(engine_utils, "get_settings",
                                  return_value=types.SimpleNamespace(ppocrv6_enabled=False)):
            with self.assertRaises(HTTPException) as ctx:
                await ocr_router.create_task(
                    request=object(), file=object(), engine="unknown-engine"
                )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_convert_pdf_rejects_disabled_v6_before_saving(self):
        with mock.patch.object(convert_router, "_get_user_id_and_priority",
                               mock.AsyncMock(return_value=(1, 0))), \
                mock.patch.object(convert_router, "_save_upload",
                                  mock.AsyncMock(side_effect=AssertionError("不应写盘"))), \
                mock.patch.object(engine_utils, "get_settings",
                                  return_value=types.SimpleNamespace(ppocrv6_enabled=False)):
            with self.assertRaises(HTTPException) as ctx:
                await convert_router.convert_to_markdown(
                    request=object(), file=self._upload("a.pdf"), engine="ppocrv6"
                )
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_convert_pdf_rejects_unknown_engine_before_saving(self):
        with mock.patch.object(convert_router, "_get_user_id_and_priority",
                               mock.AsyncMock(return_value=(1, 0))), \
                mock.patch.object(convert_router, "_save_upload",
                                  mock.AsyncMock(side_effect=AssertionError("不应写盘"))), \
                mock.patch.object(engine_utils, "get_settings",
                                  return_value=types.SimpleNamespace(ppocrv6_enabled=False)):
            with self.assertRaises(HTTPException) as ctx:
                await convert_router.convert_to_markdown(
                    request=object(), file=self._upload("a.pdf"),
                    engine="unknown-engine",
                )
        self.assertEqual(ctx.exception.status_code, 400)

    async def test_convert_docx_ignores_engine_when_v6_disabled(self):
        """DOCX/DOC 走 Pandoc 直转，禁用 v6 不得误伤。"""
        for filename in ("报告.docx", "旧文档.doc"):
            with self.subTest(filename=filename), \
                    tempfile.TemporaryDirectory() as tmp:
                file_path = os.path.join(tmp, filename)
                with mock.patch.object(convert_router, "_get_user_id_and_priority",
                                       mock.AsyncMock(return_value=(1, 0))), \
                        mock.patch.object(
                            convert_router, "_save_upload",
                            mock.AsyncMock(return_value=(file_path, tmp, 10)),
                        ), \
                        mock.patch.object(
                            convert_router, "office_to_markdown",
                            mock.AsyncMock(return_value="# 标题\n\n正文"),
                        ) as office, \
                        mock.patch.object(
                            convert_router, "validate_engine",
                            side_effect=AssertionError("DOCX/DOC 不应校验引擎"),
                        ), \
                        mock.patch.object(
                            engine_utils, "get_settings",
                            return_value=types.SimpleNamespace(ppocrv6_enabled=False),
                        ):
                    data = await convert_router.convert_to_markdown(
                        request=object(), file=self._upload(filename),
                        engine="ppocrv6",
                    )
                self.assertEqual(data["engine"], "pandoc")
                self.assertEqual(data["markdown"], "# 标题\n\n正文")
                office.assert_awaited_once_with(file_path)


class ExistingTasksUnaffectedTest(unittest.TestCase):
    def test_task_engine_and_v6_client_ignore_enable_flag(self):
        for module in (task_engine, ocr_client):
            source = Path(module.__file__).read_text(encoding="utf-8")
            self.assertNotIn("ppocrv6_enabled", source)
            self.assertNotIn("validate_engine", source)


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
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    def post(self, url, json=None, timeout=None, allow_redirects=None):
        self.calls.append({
            "url": url, "json": json, "timeout": timeout,
            "allow_redirects": allow_redirects,
        })
        return self.responses.pop(0)


class V6RetryTest(unittest.IsolatedAsyncioTestCase):
    def _settings(self, attempts=3, backoff=1, max_total=100):
        return types.SimpleNamespace(
            ppocrv6_service_url="http://gateway.local:5562",
            ocr_retry_attempts=attempts,
            ocr_retry_backoff=backoff,
            ocr_retry_max_total=max_total,
            chunk_size=4 * 1024 * 1024,
        )

    async def test_v6_retries_503_and_504_then_succeeds(self):
        ok_payload = {
            "errorCode": 0,
            "result": {"ocrResults": [{"prunedResult": {"rec_texts": ["冷启动后成功"]}}]},
        }
        sessions = []
        pending = [
            FakeResponse(503, text="lease_unavailable"),
            FakeResponse(504, text="engine_load_timeout"),
            FakeResponse(200, payload=ok_payload),
        ]

        def make_session():
            session = FakeClientSession([pending.pop(0)])
            sessions.append(session)
            return session

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-image")
            path = f.name
        try:
            with mock.patch.object(ocr_client, "get_settings",
                                   return_value=self._settings()), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=make_session), \
                    mock.patch.object(ocr_client.asyncio, "sleep",
                                      new=mock.AsyncMock()) as sleep:
                result = await ocr_client.ocr_client.recognize_ppocrv6(path, is_pdf=False)
        finally:
            os.unlink(path)

        self.assertEqual(result["markdown"], "冷启动后成功")
        self.assertEqual([len(s.calls) for s in sessions], [1, 1, 1])
        self.assertEqual(sleep.await_count, 2)
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [1, 2])

    async def test_v6_retries_are_finite(self):
        sessions = []
        attempts = 3

        def make_session():
            session = FakeClientSession([FakeResponse(503, text="busy")])
            sessions.append(session)
            return session

        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            f.write(b"fake-image")
            path = f.name
        try:
            with mock.patch.object(ocr_client, "get_settings",
                                   return_value=self._settings(attempts=attempts)), \
                    mock.patch.object(ocr_client.aiohttp, "ClientSession",
                                      side_effect=make_session), \
                    mock.patch.object(ocr_client.asyncio, "sleep",
                                      new=mock.AsyncMock()):
                with self.assertRaises(Exception):
                    await ocr_client.ocr_client.recognize_ppocrv6(path, is_pdf=False)
        finally:
            os.unlink(path)

        self.assertEqual(len(sessions), attempts)

    async def test_total_budget_stops_before_first_attempt(self):
        with mock.patch.object(ocr_client, "get_settings",
                               return_value=self._settings(attempts=5, max_total=0)), \
                mock.patch.object(ocr_client.aiohttp, "ClientSession") as client_session:
            with self.assertRaises(Exception) as ctx:
                await ocr_client.ocr_client._post_json_with_retry(
                    "http://gateway.local:5562/ocr", {}, timeout=0,
                    service_label="PP-OCRv6",
                )
        self.assertIn("预算", str(ctx.exception))
        client_session.assert_not_called()


if __name__ == "__main__":
    unittest.main()
