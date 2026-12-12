"""DOC/DOCX 异步预览缓存服务与 API（Task 2，1.5.6）。

覆盖设计审查修正：
1. 每 task 单飞、全局转换并发 1；失败可重试；priority=1 不预热；
   用户 ensure 优先于后台预热，不会被多个预热排队饿死。
2. 缓存 ``.preview/preview.pdf``，兼容既有 ``<basename>.pdf``；
   未 ready 绝不返回不完整 PDF；临时目录 finally 清理、``%PDF`` 校验、
   ``os.replace`` 原子发布；错误只暴露稳定码。
3. ensure 只允许 completed；convert_to_pdf 超时/取消必须 kill 并 await
   子进程、清理 LibreOffice profile。
4. ensure/status/preview/original 复用同一任务归属权限；未 ready 409。
"""

import asyncio
import io
import os
import tempfile
import types
import unittest
import zipfile
from unittest import mock

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.testclient import TestClient

import backend.api.file_router as file_router
import backend.services.doc_converter as doc_converter
import backend.services.preview_service as preview_module
import backend.services.task_engine as task_engine
from backend.services.preview_service import (
    PREVIEW_DIRNAME,
    PREVIEW_FILENAME,
    PreviewRequest,
    PreviewResult,
    PreviewService,
)

VALID_PDF = b"%PDF-1.7\npreview bytes\n%%EOF\n"


def write_pdf(path: str, payload: bytes = VALID_PDF) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as f:
        f.write(payload)


def make_request(tmp: str, task_id: int = 1, filename: str = "report.docx",
                 status: str = "completed", priority: int = 0) -> PreviewRequest:
    input_path = os.path.join(tmp, "uploads", f"{task_id}-{filename}")
    os.makedirs(os.path.dirname(input_path), exist_ok=True)
    with open(input_path, "wb") as f:
        f.write(b"fake office source")
    result_path = os.path.join(tmp, "results", str(task_id))
    os.makedirs(result_path, exist_ok=True)
    return PreviewRequest(
        task_id=task_id,
        input_filename=filename,
        input_file_path=input_path,
        result_path=result_path,
        task_status=status,
        task_priority=priority,
    )


def fake_convert_factory(calls, *, payload=VALID_PDF, gate=None, order=None):
    """写一个真实的 LibreOffice 命名输出，返回 PDF 路径。"""
    async def fake_convert(input_path, output_dir, timeout_seconds=None):
        calls.append((input_path, timeout_seconds))
        if gate is not None and os.path.basename(input_path).startswith("a-"):
            await gate.wait()
        if order is not None:
            order.append(os.path.basename(input_path))
        base = os.path.splitext(os.path.basename(input_path))[0]
        out = os.path.join(output_dir, f"{base}.pdf")
        os.makedirs(output_dir, exist_ok=True)
        with open(out, "wb") as f:
            f.write(payload)
        return out

    return fake_convert


async def wait_for_status(service, request, expected, timeout=2.0):
    deadline = asyncio.get_event_loop().time() + timeout
    while asyncio.get_event_loop().time() < deadline:
        result = service.status(request)
        if result.status == expected:
            return result
        await asyncio.sleep(0.01)
    raise AssertionError(f"status {service.status(request).status!r} != {expected!r}")


class PreviewServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.service = PreviewService()
        await self.service.start()
        self.addAsyncCleanup(self.service.shutdown)

    async def test_single_flight_per_task(self):
        request = make_request(self.tmp.name)
        calls = []
        started = asyncio.Event()
        release = asyncio.Event()

        async def fake_convert(input_path, output_dir, timeout_seconds=None):
            calls.append(input_path)
            started.set()
            await release.wait()
            out = os.path.join(output_dir, "report.pdf")
            write_pdf(out)
            return out

        with mock.patch.object(preview_module, "is_libreoffice_available", return_value=True), \
                mock.patch.object(preview_module, "convert_to_pdf", fake_convert):
            first = await self.service.ensure(request)
            await asyncio.wait_for(started.wait(), 1)
            second = await self.service.ensure(request)

            self.assertEqual(first.status, "running")
            self.assertEqual(second.status, "running")
            self.assertEqual(len(calls), 1, "同一任务并发 ensure 只能启动一次转换")

            release.set()
            await wait_for_status(self.service, request, "ready")
            self.assertEqual(len(calls), 1)

    async def test_global_conversion_concurrency_is_one(self):
        r1 = make_request(self.tmp.name, task_id=1, filename="one.docx")
        r2 = make_request(self.tmp.name, task_id=2, filename="two.docx")
        active = 0
        max_active = 0

        async def fake_convert(input_path, output_dir, timeout_seconds=None):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            try:
                await asyncio.sleep(0.05)
                out = os.path.join(output_dir, "out.pdf")
                write_pdf(out)
                return out
            finally:
                active -= 1

        with mock.patch.object(preview_module, "is_libreoffice_available", return_value=True), \
                mock.patch.object(preview_module, "convert_to_pdf", fake_convert), \
                mock.patch.object(preview_module.get_settings(), "office_preview_timeout", 180):
            await self.service.ensure(r1)
            await self.service.ensure(r2)
            await wait_for_status(self.service, r1, "ready")
            await wait_for_status(self.service, r2, "ready")

        self.assertEqual(max_active, 1, "全局预览转换并发必须为 1")

    async def test_failed_conversion_can_retry(self):
        request = make_request(self.tmp.name)
        calls = []

        async def fake_convert(input_path, output_dir, timeout_seconds=None):
            calls.append(1)
            if len(calls) == 1:
                return None
            out = os.path.join(output_dir, "report.pdf")
            write_pdf(out)
            return out

        with mock.patch.object(preview_module, "is_libreoffice_available", return_value=True), \
                mock.patch.object(preview_module, "convert_to_pdf", fake_convert):
            await self.service.ensure(request)
            failed = await wait_for_status(self.service, request, "failed")
            self.assertEqual(failed.error, "convert_failed")

            await self.service.ensure(request)
            ready = await wait_for_status(self.service, request, "ready")
            self.assertTrue(ready.path.endswith(os.path.join(PREVIEW_DIRNAME, PREVIEW_FILENAME)))

        self.assertEqual(len(calls), 2, "失败后必须允许重试")

    async def test_invalid_output_is_never_published(self):
        request = make_request(self.tmp.name)

        async def fake_convert(input_path, output_dir, timeout_seconds=None):
            out = os.path.join(output_dir, "report.pdf")
            write_pdf(out, b"not a pdf")
            return out

        with mock.patch.object(preview_module, "is_libreoffice_available", return_value=True), \
                mock.patch.object(preview_module, "convert_to_pdf", fake_convert):
            await self.service.ensure(request)
            failed = await wait_for_status(self.service, request, "failed")

        target = os.path.join(request.result_path, PREVIEW_DIRNAME, PREVIEW_FILENAME)
        self.assertEqual(failed.error, "invalid_output")
        self.assertFalse(os.path.exists(target), "非 %PDF 输出不得发布为 ready")
        leftovers = [
            name for name in os.listdir(request.result_path)
            if name.startswith(preview_module.PREVIEW_TEMP_PREFIX)
        ]
        self.assertEqual(leftovers, [], "转换临时目录必须清理")

    async def test_existing_cache_is_reused_without_conversion(self):
        request = make_request(self.tmp.name)
        target = os.path.join(request.result_path, PREVIEW_DIRNAME, PREVIEW_FILENAME)
        write_pdf(target)

        with mock.patch.object(preview_module, "convert_to_pdf", side_effect=AssertionError("不得重复转换")):
            result = await self.service.ensure(request)

        self.assertEqual(result.status, "ready")
        self.assertEqual(result.path, target)

    async def test_existing_vl_basename_pdf_is_compatible(self):
        request = make_request(self.tmp.name, filename="report.docx")
        compat = os.path.join(request.result_path, "report.pdf")
        write_pdf(compat)

        with mock.patch.object(preview_module, "convert_to_pdf", side_effect=AssertionError("不得重复转换")):
            result = await self.service.ensure(request)

        self.assertEqual(result.status, "ready")
        self.assertEqual(result.path, compat)

    async def test_ensure_only_allows_completed_tasks(self):
        request = make_request(self.tmp.name, status="processing")

        with mock.patch.object(preview_module, "convert_to_pdf", side_effect=AssertionError("未完成任务不得转换")):
            result = await self.service.ensure(request)

        self.assertEqual(result.status, "idle")
        self.assertEqual(result.error, "task_not_completed")

    async def test_priority_one_tasks_are_not_prewarmed(self):
        request = make_request(self.tmp.name, priority=1)

        with mock.patch.object(preview_module, "convert_to_pdf", side_effect=AssertionError("priority=1 不得预热")):
            self.service.prewarm(request)
            await asyncio.sleep(0.05)

        self.assertNotIn(request.task_id, self.service._tasks)

    async def test_user_ensure_preempts_queued_prewarm(self):
        a = make_request(self.tmp.name, task_id=1, filename="a.docx")
        b = make_request(self.tmp.name, task_id=2, filename="b.docx")
        c = make_request(self.tmp.name, task_id=3, filename="c.docx")
        gate = asyncio.Event()
        order = []

        async def fake_convert(input_path, output_dir, timeout_seconds=None):
            order.append(os.path.basename(input_path))
            if os.path.basename(input_path).startswith("1-a"):
                await gate.wait()
            out = os.path.join(output_dir, "out.pdf")
            write_pdf(out)
            return out

        with mock.patch.object(preview_module, "is_libreoffice_available", return_value=True), \
                mock.patch.object(preview_module, "convert_to_pdf", fake_convert):
            await self.service.ensure(a)
            while not order:
                await asyncio.sleep(0.01)
            self.service.prewarm(b)
            await asyncio.sleep(0.02)
            await self.service.ensure(c)
            gate.set()
            await wait_for_status(self.service, c, "ready")
            await wait_for_status(self.service, b, "ready")

        self.assertEqual(order[:3], ["1-a.docx", "3-c.docx", "2-b.docx"],
                         "用户 ensure 必须优先于已排队后台预热")

    async def test_shutdown_cancels_tracked_conversion(self):
        request = make_request(self.tmp.name)
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def fake_convert(input_path, output_dir, timeout_seconds=None):
            started.set()
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with mock.patch.object(preview_module, "is_libreoffice_available", return_value=True), \
                mock.patch.object(preview_module, "convert_to_pdf", fake_convert):
            await self.service.ensure(request)
            await asyncio.wait_for(started.wait(), 1)
            await asyncio.wait_for(self.service.shutdown(), 2)

        self.assertTrue(cancelled.is_set(), "shutdown 必须取消转换任务")
        self.assertEqual(self.service._tasks, {})

    async def test_ready_cache_survives_new_service_instance(self):
        request = make_request(self.tmp.name)
        target = os.path.join(request.result_path, PREVIEW_DIRNAME, PREVIEW_FILENAME)
        write_pdf(target)

        fresh = PreviewService()
        result = fresh.status(request)
        self.assertEqual(result.status, "ready")
        self.assertEqual(result.path, target)


class ConvertToPdfLifecycleTest(unittest.IsolatedAsyncioTestCase):
    class FakeProc:
        def __init__(self):
            self.killed = False
            self.waited = False
            self.returncode = None

        async def communicate(self):
            await asyncio.sleep(3600)

        def kill(self):
            self.killed = True

        async def wait(self):
            self.waited = True
            return -9

    async def _run(self, coro, *, expect_cancel=False):
        proc = self.FakeProc()
        with tempfile.TemporaryDirectory() as tmp:
            profile = os.path.join(tmp, "profile")
            os.makedirs(profile)
            with mock.patch.object(doc_converter, "is_libreoffice_available", return_value=True), \
                    mock.patch.object(doc_converter, "_libreoffice_path", "libreoffice"), \
                    mock.patch.object(doc_converter.asyncio, "create_subprocess_exec",
                                      new=mock.AsyncMock(return_value=proc)), \
                    mock.patch.object(tempfile, "mkdtemp", return_value=profile):
                if expect_cancel:
                    task = asyncio.create_task(coro)
                    await asyncio.sleep(0.05)
                    task.cancel()
                    with self.assertRaises(asyncio.CancelledError):
                        await task
                else:
                    result = await coro
                    self.assertIsNone(result)
            self.assertFalse(os.path.exists(profile), "LibreOffice profile 必须清理")
        self.assertTrue(proc.killed, "超时/取消必须 kill 子进程")
        self.assertTrue(proc.waited, "kill 后必须 await 子进程退出")

    async def test_timeout_kills_and_waits_child(self):
        await self._run(doc_converter.convert_to_pdf("in.docx", tempfile.gettempdir(), timeout_seconds=0.05))

    async def test_cancellation_kills_and_waits_child(self):
        await self._run(
            doc_converter.convert_to_pdf("in.docx", tempfile.gettempdir(), timeout_seconds=100),
            expect_cancel=True,
        )


class _FakeScalarResult:
    def __init__(self, task):
        self._task = task

    def scalar_one_or_none(self):
        return self._task

    def scalars(self):
        return self

    def all(self):
        return [self._task] if self._task is not None else []


class _FakeSession:
    def __init__(self, task, captured=None):
        self._task = task
        self._captured = captured if captured is not None else []

    async def execute(self, query):
        self._captured.append(query)
        return _FakeScalarResult(self._task)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def make_task(task_id=21, user_id=11, filename="report.docx", status="completed",
              result_path=None, input_path="/tmp/report.docx", priority=0):
    return types.SimpleNamespace(
        id=task_id,
        user_id=user_id,
        status=status,
        input_filename=filename,
        input_file_path=input_path,
        result_path=result_path,
        priority=priority,
    )


class PreviewApiTest(unittest.IsolatedAsyncioTestCase):
    def _patch_auth_and_session(self, task, user_id=11, is_admin=False):
        captured = []
        auth_patch = mock.patch.object(
            file_router, "_get_user_id_and_role",
            new=mock.AsyncMock(return_value=(user_id, is_admin)),
        )
        session_patch = mock.patch.object(
            file_router, "async_session", lambda: _FakeSession(task, captured)
        )
        auth_patch.start()
        session_patch.start()
        self.addCleanup(auth_patch.stop)
        self.addCleanup(session_patch.stop)
        return captured

    async def test_ensure_returns_202_for_new_conversion_and_200_when_ready(self):
        task = make_task()
        self._patch_auth_and_session(task)
        with mock.patch.object(
            file_router.preview_service, "ensure",
            new=mock.AsyncMock(return_value=PreviewResult(status="running")),
        ):
            response = await file_router.ensure_preview(task.id, object())
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.body, b'{"status":"running"}')

        ready = PreviewResult(status="ready", path="/tmp/x.pdf")
        with mock.patch.object(
            file_router.preview_service, "ensure",
            new=mock.AsyncMock(return_value=ready),
        ):
            response = await file_router.ensure_preview(task.id, object())
        self.assertEqual(response.status_code, 200)
        self.assertIn(b'"url":"/api/v1/files/21/preview"', response.body)
        self.assertIn(b'"status":"ready"', response.body)

    async def test_ensure_unsupported_is_409_stable_code(self):
        task = make_task(filename="sheet.xlsx")
        self._patch_auth_and_session(task)
        with mock.patch.object(
            file_router.preview_service, "ensure",
            new=mock.AsyncMock(return_value=PreviewResult(status="unsupported", error="unsupported")),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await file_router.ensure_preview(task.id, object())
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "unsupported")

    async def test_ensure_not_completed_is_409(self):
        task = make_task(status="processing")
        self._patch_auth_and_session(task)
        with mock.patch.object(
            file_router.preview_service, "ensure",
            new=mock.AsyncMock(return_value=PreviewResult(status="idle", error="task_not_completed")),
        ):
            with self.assertRaises(HTTPException) as ctx:
                await file_router.ensure_preview(task.id, object())
        self.assertEqual(ctx.exception.status_code, 409)

    async def test_status_returns_stable_error_without_paths(self):
        task = make_task()
        self._patch_auth_and_session(task)
        with mock.patch.object(
            file_router.preview_service, "status",
            return_value=PreviewResult(status="failed", error="convert_failed",
                                       path="/secret/.preview/preview.pdf"),
        ):
            payload = await file_router.preview_status(task.id, object())
        self.assertEqual(payload, {"status": "failed", "error": "convert_failed"})

    async def test_preview_office_not_ready_is_409_and_never_converts(self):
        with tempfile.TemporaryDirectory() as tmp:
            input_path = os.path.join(tmp, "report.docx")
            with open(input_path, "wb") as f:
                f.write(b"source")
            task = make_task(input_path=input_path)
            self._patch_auth_and_session(task)
            with mock.patch.object(
                file_router.preview_service, "status",
                return_value=PreviewResult(status="running"),
            ), mock.patch.object(
                file_router.preview_service, "ensure",
                side_effect=AssertionError("GET preview 绝不能同步触发转换"),
            ):
                with self.assertRaises(HTTPException) as ctx:
                    await file_router.preview_file(task.id, object())
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail, "preview_not_ready")

    async def test_preview_office_ready_returns_cached_pdf(self):
        with tempfile.TemporaryDirectory() as tmp:
            cached = os.path.join(tmp, "preview.pdf")
            write_pdf(cached)
            input_path = os.path.join(tmp, "report.docx")
            with open(input_path, "wb") as f:
                f.write(b"source")
            task = make_task(result_path=tmp, input_path=input_path)
            self._patch_auth_and_session(task)
            with mock.patch.object(
                file_router.preview_service, "status",
                return_value=PreviewResult(status="ready", path=cached),
            ):
                response = await file_router.preview_file(task.id, object())

        self.assertIsInstance(response, FileResponse)
        self.assertEqual(response.media_type, "application/pdf")
        self.assertEqual(response.path, cached)

    async def test_original_endpoint_returns_uploaded_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            original = os.path.join(tmp, "report.docx")
            with open(original, "wb") as f:
                f.write(b"original docx bytes")
            task = make_task(input_path=original)
            self._patch_auth_and_session(task)
            response = await file_router.original_file(task.id, object())

        self.assertIsInstance(response, FileResponse)
        self.assertEqual(response.path, original)
        self.assertEqual(response.filename, "report.docx")

    async def test_all_office_endpoints_share_ownership_filter(self):
        task = make_task(user_id=11)
        captured = self._patch_auth_and_session(None, user_id=99, is_admin=False)
        for handler in (
            file_router.ensure_preview,
            file_router.preview_status,
            file_router.preview_file,
            file_router.original_file,
        ):
            with self.assertRaises(HTTPException) as ctx:
                await handler(task.id, object())
            self.assertEqual(ctx.exception.status_code, 404)
        for query in captured:
            self.assertIn(99, query.compile().params.values(), "普通用户必须附加 user_id 过滤")
        # 管理员不附加 user_id 过滤
        captured.clear()
        captured = self._patch_auth_and_session(task, user_id=99, is_admin=True)
        with mock.patch.object(
            file_router.preview_service, "status",
            return_value=PreviewResult(status="idle"),
        ):
            await file_router.preview_status(task.id, object())
        self.assertNotIn(99, captured[0].compile().params.values())

    def test_ready_office_preview_supports_range(self):
        with tempfile.TemporaryDirectory() as tmp:
            cached = os.path.join(tmp, "preview.pdf")
            write_pdf(cached)
            input_path = os.path.join(tmp, "report.docx")
            with open(input_path, "wb") as f:
                f.write(b"source")
            task = make_task(result_path=tmp, input_path=input_path)
            app = FastAPI()
            app.include_router(file_router.router)
            with mock.patch.object(
                file_router, "_get_user_id_and_role",
                new=mock.AsyncMock(return_value=(11, False)),
            ), mock.patch.object(
                file_router, "async_session", lambda: _FakeSession(task)
            ), mock.patch.object(
                file_router.preview_service, "status",
                return_value=PreviewResult(status="ready", path=cached),
            ):
                client = TestClient(app)
                partial = client.get(
                    f"/api/v1/files/{task.id}/preview", headers={"Range": "bytes=0-3"}
                )
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial.content, VALID_PDF[:4])


class EngineOfficePreviewTest(unittest.IsolatedAsyncioTestCase):
    """MinerU/PP 引擎任务只允许 DOC/DOCX 发布预览缓存，不污染结果下载。"""

    def _prepare(self, tmp, filename="report.docx"):
        result_dir = os.path.join(tmp, "results", "21")
        os.makedirs(result_dir, exist_ok=True)
        work_pdf = os.path.join(tmp, "uploads", f"{filename}.pdf")
        write_pdf(work_pdf)
        original = os.path.join(tmp, "uploads", filename)
        os.makedirs(os.path.dirname(original), exist_ok=True)
        with open(original, "wb") as f:
            f.write(b"office source")
        with open(os.path.join(result_dir, "result.md"), "w", encoding="utf-8") as f:
            f.write("# result")
        with open(os.path.join(result_dir, f"source_{filename}"), "wb") as f:
            f.write(b"office source")
        return result_dir, work_pdf, original

    async def test_docx_preview_pdf_is_published_and_reused(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_dir, work_pdf, original = self._prepare(tmp)
            target = task_engine._preserve_office_preview(
                result_dir, "report.docx", work_pdf, original
            )
            self.assertEqual(
                target, os.path.join(result_dir, PREVIEW_DIRNAME, PREVIEW_FILENAME)
            )
            with open(target, "rb") as f:
                self.assertEqual(f.read(), VALID_PDF)

            request = PreviewRequest(
                task_id=21,
                input_filename="report.docx",
                input_file_path=original,
                result_path=result_dir,
                task_status="completed",
                task_priority=0,
            )
            service = PreviewService()
            with mock.patch.object(
                preview_module, "convert_to_pdf",
                side_effect=AssertionError("已发布的 DOCX 缓存不得重复转换"),
            ):
                ready = await service.ensure(request)
            self.assertEqual(ready.status, "ready")
            self.assertEqual(ready.path, target)

    async def test_non_docx_office_formats_are_not_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_dir, work_pdf, original = self._prepare(tmp, "sheet.xlsx")
            target = task_engine._preserve_office_preview(
                result_dir, "sheet.xlsx", work_pdf, original
            )
            self.assertIsNone(target, "XLSX 等其他格式不得新增预览 PDF")
            self.assertFalse(os.path.exists(os.path.join(result_dir, PREVIEW_DIRNAME)))

    def test_single_and_batch_zip_keep_existing_entries_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            result_dir, work_pdf, original = self._prepare(tmp)
            task_engine._preserve_office_preview(
                result_dir, "report.docx", work_pdf, original
            )
            task = make_task(result_path=result_dir, input_path=original)
            app = FastAPI()
            app.include_router(file_router.router)
            with mock.patch.object(
                file_router, "_get_user_id_and_role",
                new=mock.AsyncMock(return_value=(11, False)),
            ), mock.patch.object(
                file_router, "async_session", lambda: _FakeSession(task)
            ):
                client = TestClient(app)
                single = client.get(f"/api/v1/files/{task.id}/download?format=zip")
                batch = client.post(
                    "/api/v1/files/batch-download",
                    json={"file_ids": [task.id], "format": "md"},
                )

        for response in (single, batch):
            self.assertEqual(response.status_code, 200)
            with zipfile.ZipFile(io.BytesIO(response.content)) as zf:
                names = sorted(zf.namelist())
            self.assertEqual(
                names, ["report/result.md", "report/source_report.docx"],
                "预览缓存不得进入单文件或批量下载 ZIP",
            )


class ZipExclusionTest(unittest.TestCase):
    def test_zip_walk_excludes_preview_cache(self):
        self.assertTrue(hasattr(file_router, "_zip_entries"), "ZIP 遍历必须排除 .preview")
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".preview"))
            os.makedirs(os.path.join(tmp, ".preview_tmp_abc"))
            os.makedirs(os.path.join(tmp, "images"))
            for rel in ("result.md", ".preview/preview.pdf",
                        ".preview_tmp_abc/a.pdf", "images/a.png"):
                path = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(path), exist_ok=True)
                with open(path, "wb") as f:
                    f.write(b"x")
            entries = [rel for _, rel in file_router._zip_entries(tmp)]
        self.assertEqual(sorted(entries), ["images/a.png", "result.md"])


if __name__ == "__main__":
    unittest.main()
