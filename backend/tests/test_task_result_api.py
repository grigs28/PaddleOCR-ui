"""任务详情轻量响应与独立结果端点（Task 1，1.5.5）。

覆盖：
1. 旧 ``GET /tasks/{id}`` 默认仍读取结果文件，响应结构不变。
2. ``include_results=false`` 只返回任务元数据，不触碰结果目录。
3. ``GET /tasks/{id}/result`` 返回与旧详情一致的结果字段。
4. 两个详情端点共用同一任务查询与归属过滤；普通用户查询带 user_id，
   管理员不加 user_id 过滤，无权限时 404。
5. 同步结果读取函数只接收路径/引擎/状态等普通值，不跨线程传 AsyncSession/ORM。
"""

import inspect
import json
import os
import tempfile
import types
import unittest
from datetime import datetime
from unittest import mock

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

import backend.api.file_router as file_router
import backend.api.ocr_router as ocr_router


def make_task(task_id=7, user_id=11, **overrides):
    values = {
        "id": task_id,
        "user_id": user_id,
        "status": "completed",
        "task_type": "ocr",
        "input_filename": "source.pdf",
        "input_file_size": 1234,
        "output_formats": '["markdown"]',
        "result_path": None,
        "error_message": None,
        "progress": 100,
        "page_current": 1,
        "page_total": 1,
        "created_at": datetime(2026, 12, 12, 10, 0, 0),
        "started_at": None,
        "completed_at": datetime(2026, 12, 12, 10, 1, 0),
        "processing_time": 60,
        "engine": "vl16",
    }
    values.update(overrides)
    return types.SimpleNamespace(**values)


class _FakeScalarResult:
    def __init__(self, task):
        self._task = task

    def scalar_one_or_none(self):
        return self._task


class _FakeSession:
    def __init__(self, task, captured_queries):
        self._task = task
        self._captured_queries = captured_queries

    async def execute(self, query):
        self._captured_queries.append(query)
        return _FakeScalarResult(self._task)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class TaskDetailResultApiTest(unittest.IsolatedAsyncioTestCase):
    """三个读取入口共享权限查询，但只有需要结果的入口读文件。"""

    def _patch(self, task, user_id=11, priority=0):
        captured = []
        session_patch = mock.patch.object(
            ocr_router, "async_session", lambda: _FakeSession(task, captured)
        )
        auth_patch = mock.patch.object(
            ocr_router,
            "_get_user_id_and_priority",
            new=mock.AsyncMock(return_value=(user_id, priority)),
        )
        session_patch.start()
        auth_patch.start()
        self.addCleanup(session_patch.stop)
        self.addCleanup(auth_patch.stop)
        return captured

    async def test_legacy_detail_reads_results_by_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "result.md"), "w", encoding="utf-8") as f:
                f.write("# 识别结果")
            with open(os.path.join(tmp, "result.raw.json"), "w", encoding="utf-8") as f:
                json.dump({"raw": True}, f)
            with open(os.path.join(tmp, "ppocrv6_data.json"), "w", encoding="utf-8") as f:
                json.dump([{"rec_texts": ["行"]}], f, ensure_ascii=False)

            task = make_task(result_path=tmp, engine="ppocrv6")
            self._patch(task)

            data = await ocr_router.get_task(task.id, object())

        self.assertEqual(data["result"], "# 识别结果")
        self.assertEqual(json.loads(data["result_json"]), {"raw": True})
        self.assertEqual(data["ppocr_data"], [{"rec_texts": ["行"]}])
        self.assertEqual(
            set(data.keys()), {"task", "result", "result_json", "ppocr_data"}
        )
        self.assertEqual(data["task"]["id"], task.id)
        self.assertEqual(data["task"]["input_filename"], "source.pdf")

    async def test_lightweight_detail_skips_result_files(self):
        with mock.patch.object(
            ocr_router,
            "_read_task_results",
            side_effect=AssertionError("include_results=false 不得读取结果文件"),
        ):
            task = make_task(result_path="/does/not/exist")
            self._patch(task)
            data = await ocr_router.get_task(
                task.id, object(), include_results=False
            )

        self.assertEqual(data["result"], "")
        self.assertEqual(data["result_json"], "")
        self.assertIsNone(data["ppocr_data"])
        self.assertEqual(data["task"]["id"], task.id)

    async def test_result_endpoint_reads_results(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "result.md"), "w", encoding="utf-8") as f:
                f.write("独立结果")
            with open(os.path.join(tmp, "result.json"), "w", encoding="utf-8") as f:
                json.dump({"page": 1}, f)

            task = make_task(result_path=tmp, engine="vl16")
            self._patch(task)
            data = await ocr_router.get_task_result(task.id, object())

        self.assertEqual(data, {"result": "独立结果", "result_json": '{"page": 1}', "ppocr_data": None})

    async def test_result_endpoint_returns_404_for_other_users_task(self):
        task = make_task()
        # 模拟数据库按 user_id 过滤后查不到任务
        captured = self._patch(None, user_id=99, priority=0)
        with self.assertRaises(HTTPException) as ctx:
            await ocr_router.get_task_result(task.id, object())
        self.assertEqual(ctx.exception.status_code, 404)

        params = captured[0].compile().params
        self.assertIn(99, params.values(), "普通用户查询必须带 user_id 过滤")
        self.assertIn(task.id, params.values())

    async def test_lightweight_detail_uses_same_ownership_filter(self):
        task = make_task(user_id=11)
        captured = self._patch(task, user_id=99, priority=0)
        await ocr_router.get_task(task.id, object(), include_results=False)
        params = captured[0].compile().params
        self.assertIn(99, params.values(), "轻量详情同样不得越过归属过滤")

    async def test_admin_query_does_not_filter_by_user(self):
        task = make_task(user_id=11)
        captured = self._patch(task, user_id=99, priority=2)
        await ocr_router.get_task(task.id, object())
        params = captured[0].compile().params
        self.assertNotIn(99, params.values(), "管理员查询不应附加 user_id 过滤")
        self.assertIn(task.id, params.values())


class TaskResultReaderTest(unittest.TestCase):
    """同步读取函数只接受普通值，供 asyncio.to_thread 调用。"""

    def test_reader_signature_is_plain_values_only(self):
        params = inspect.signature(ocr_router._read_task_results).parameters
        self.assertEqual(list(params), ["result_path", "engine", "status"])
        for name in ("session", "db", "task", "request"):
            self.assertNotIn(name, params)

    def test_reader_returns_empty_without_result_path(self):
        data = ocr_router._read_task_results("", "vl16", "completed")
        self.assertEqual(data, {"result": "", "result_json": "", "ppocr_data": None})

    def test_reader_skips_incomplete_tasks(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "result.md"), "w", encoding="utf-8") as f:
                f.write("不应读取")
            data = ocr_router._read_task_results(tmp, "vl16", "processing")
        self.assertEqual(data, {"result": "", "result_json": "", "ppocr_data": None})


class FilePreviewRangeTest(unittest.TestCase):
    """原文件预览沿用 FileResponse，必须支持 Range 206 而非整份 200。"""

    def test_preview_supports_range_requests(self):
        payload = b"%PDF-1.7 range test payload"
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "source.pdf")
            with open(path, "wb") as f:
                f.write(payload)

            task = types.SimpleNamespace(
                id=21,
                user_id=11,
                input_filename="source.pdf",
                input_file_path=path,
            )
            app = FastAPI()
            app.include_router(file_router.router)

            with mock.patch.object(
                file_router,
                "_get_user_id_and_role",
                new=mock.AsyncMock(return_value=(11, False)),
            ), mock.patch.object(
                file_router, "async_session", lambda: _FakeSession(task, [])
            ):
                client = TestClient(app)
                full = client.get("/api/v1/files/21/preview")
                partial = client.get(
                    "/api/v1/files/21/preview", headers={"Range": "bytes=0-3"}
                )

        self.assertEqual(full.status_code, 200)
        self.assertEqual(full.headers.get("accept-ranges"), "bytes")
        self.assertEqual(full.content, payload)
        self.assertEqual(partial.status_code, 206)
        self.assertEqual(partial.content, payload[:4])
        self.assertEqual(
            partial.headers.get("content-range"), f"bytes 0-3/{len(payload)}"
        )


if __name__ == "__main__":
    unittest.main()
