"""DOC/DOCX 原文件异步预览缓存服务。

设计约束（1.5.6）：

- 只管理 DOC/DOCX；缓存固定为 ``<result_dir>/.preview/preview.pdf``，
  并兼容 VL 流程已保留的 ``<basename>.pdf``。
- 同一任务单飞（single-flight），全局转换并发 1。
- 后台预热（priority=0 的已完成任务）使用低优先级；用户 ensure 可抢占
  仍在排队的预热，不会被多个预热饿死。
- 只允许 completed 任务生成预览；priority=1（API 任务）不预热。
- 转换输出先写结果目录内的独立临时目录，校验非空且带 ``%PDF-`` 头后
  ``os.replace`` 原子发布；失败不会留下可被误认为 ready 的文件。
- 状态仅存进程内，不新增数据库字段；进程重启后已缓存文件仍可 ready。
- 对外只返回稳定错误码，不泄露路径、命令行或 LibreOffice stderr。
"""

import asyncio
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass

from backend.config import get_settings
from backend.services.doc_converter import (
    convert_to_pdf,
    is_libreoffice_available,
)
from backend.utils.file_utils import get_file_extension

logger = logging.getLogger(__name__)

PREVIEW_DIRNAME = ".preview"
PREVIEW_FILENAME = "preview.pdf"
PREVIEW_TEMP_PREFIX = ".preview_tmp_"
SUPPORTED_EXTENSIONS = {"doc", "docx"}
PDF_MAGIC = b"%PDF-"


@dataclass(frozen=True)
class PreviewRequest:
    """调用方从任务快照构造的普通值，避免把 ORM/Session 传进服务。"""

    task_id: int
    input_filename: str
    input_file_path: str
    result_path: str
    task_status: str
    task_priority: int = 0


@dataclass(frozen=True)
class PreviewResult:
    status: str                 # idle / running / ready / failed / unsupported
    error: str | None = None    # 稳定错误码
    path: str | None = None     # 仅内部使用，API 不返回


class _PriorityBox:
    __slots__ = ("value",)

    def __init__(self, value: int):
        self.value = value


class _Waiter:
    __slots__ = ("priority", "seq", "future", "box")

    def __init__(self, priority, seq, future, box):
        self.priority = priority
        self.seq = seq
        self.future = future
        self.box = box


class _ConversionSlot:
    """全局并发 1 的转换槽；按 (优先级, 排队序号) 出队。"""

    def __init__(self):
        self._held = False
        self._waiters: list[_Waiter] = []
        self._seq = 0

    async def acquire(self, box: _PriorityBox) -> None:
        if not self._held and not self._waiters:
            self._held = True
            return
        loop = asyncio.get_running_loop()
        waiter = _Waiter(box.value, self._seq, loop.create_future(), box)
        self._seq += 1
        self._waiters.append(waiter)
        self._sort()
        try:
            await waiter.future
        except BaseException:
            if waiter in self._waiters:
                self._waiters.remove(waiter)
            self._pump()
            raise

    def promote(self, box: _PriorityBox) -> None:
        box.value = 0
        self._sort()

    def _sort(self) -> None:
        for waiter in self._waiters:
            waiter.priority = waiter.box.value
        self._waiters.sort(key=lambda w: (w.priority, w.seq))

    def _pump(self) -> None:
        if self._held:
            return
        while self._waiters:
            waiter = self._waiters.pop(0)
            if waiter.future.done():
                continue
            self._held = True
            waiter.future.set_result(None)
            return

    def release(self) -> None:
        self._held = False
        self._pump()


def _supported(filename: str) -> bool:
    return get_file_extension(filename) in SUPPORTED_EXTENSIONS


def _is_valid_pdf(path: str) -> bool:
    try:
        if not os.path.isfile(path) or os.path.getsize(path) <= 0:
            return False
        with open(path, "rb") as f:
            return f.read(len(PDF_MAGIC)) == PDF_MAGIC
    except OSError:
        return False


def preview_request_from_task(task) -> PreviewRequest:
    """把任务对象/快照转成服务入参（只保留普通值）。"""
    return PreviewRequest(
        task_id=task.id,
        input_filename=task.input_filename or "",
        input_file_path=task.input_file_path or "",
        result_path=task.result_path or "",
        task_status=task.status or "",
        task_priority=task.priority or 0,
    )


class PreviewService:
    def __init__(self):
        self._states: dict[int, PreviewResult] = {}
        self._tasks: dict[int, asyncio.Task] = {}
        self._boxes: dict[int, _PriorityBox] = {}
        self._run_tasks: set[asyncio.Task] = set()
        self._slot = _ConversionSlot()
        self._running = False

    async def start(self) -> None:
        self._running = True
        logger.info("预览服务已启动")

    async def shutdown(self) -> None:
        """取消并等待所有派生转换任务，避免进程退出时残留 soffice。"""
        self._running = False
        tasks = list(self._run_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._boxes.clear()
        self._run_tasks.clear()
        self._states.clear()
        logger.info("预览服务已停止")

    # ---- 查询 ----

    def status(self, request: PreviewRequest) -> PreviewResult:
        if not _supported(request.input_filename):
            return PreviewResult(status="unsupported", error="unsupported")

        cached = self._find_cache(request)
        if cached:
            self._states[request.task_id] = PreviewResult(status="ready", path=cached)
            return self._states[request.task_id]

        state = self._states.get(request.task_id)
        if state:
            if state.status in ("running", "failed"):
                return state
            if state.status == "ready":
                # 缓存文件已消失（例如被清理），回落到 idle 等待重新 ensure
                return PreviewResult(status="idle")
            return state
        return PreviewResult(status="idle")

    # ---- 用户 ensure ----

    async def ensure(self, request: PreviewRequest) -> PreviewResult:
        if not _supported(request.input_filename):
            return PreviewResult(status="unsupported", error="unsupported")
        if request.task_status != "completed":
            return PreviewResult(status="idle", error="task_not_completed")

        cached = self._find_cache(request)
        if cached:
            result = PreviewResult(status="ready", path=cached)
            self._states[request.task_id] = result
            return result

        existing = self._tasks.get(request.task_id)
        if existing is not None and not existing.done():
            box = self._boxes.get(request.task_id)
            if box is not None:
                self._slot.promote(box)
            return PreviewResult(status="running")

        if not request.result_path:
            return PreviewResult(status="failed", error="convert_failed")

        self._schedule(request, background=False)
        return PreviewResult(status="running")

    # ---- 后台预热 ----

    def prewarm(self, request: PreviewRequest) -> None:
        if request.task_priority == 1:
            return
        if request.task_status != "completed":
            return
        if not _supported(request.input_filename):
            return
        cached = self._find_cache(request)
        if cached:
            self._states[request.task_id] = PreviewResult(status="ready", path=cached)
            return
        existing = self._tasks.get(request.task_id)
        if existing is not None and not existing.done():
            return
        if not request.result_path:
            return
        self._schedule(request, background=True)

    # ---- 内部 ----

    def _schedule(self, request: PreviewRequest, *, background: bool) -> None:
        box = _PriorityBox(1 if background else 0)
        self._boxes[request.task_id] = box
        self._states[request.task_id] = PreviewResult(status="running")
        task = asyncio.create_task(self._run(request, box))
        self._tasks[request.task_id] = task
        self._run_tasks.add(task)
        task.add_done_callback(
            lambda done, task_id=request.task_id: self._task_done(task_id, done)
        )

    def _task_done(self, task_id: int, task: asyncio.Task) -> None:
        self._run_tasks.discard(task)
        if self._tasks.get(task_id) is task:
            self._tasks.pop(task_id, None)
            self._boxes.pop(task_id, None)
        # 回调本身不消费异常，明确取出避免 "exception was never retrieved"
        if not task.cancelled():
            try:
                task.exception()
            except Exception:
                pass

    def _find_cache(self, request: PreviewRequest) -> str | None:
        if not request.result_path:
            return None
        target = os.path.join(request.result_path, PREVIEW_DIRNAME, PREVIEW_FILENAME)
        if _is_valid_pdf(target):
            return target
        base = os.path.splitext(os.path.basename(request.input_filename or ""))[0]
        if base:
            compat = os.path.join(request.result_path, f"{base}.pdf")
            if _is_valid_pdf(compat):
                return compat
        return None

    async def _run(self, request: PreviewRequest, box: _PriorityBox) -> None:
        try:
            await self._slot.acquire(box)
            try:
                # 排队期间可能已有其他路径发布缓存
                cached = self._find_cache(request)
                if cached:
                    self._states[request.task_id] = PreviewResult(status="ready", path=cached)
                    return

                self._states[request.task_id] = PreviewResult(status="running")

                if not is_libreoffice_available():
                    self._states[request.task_id] = PreviewResult(
                        status="failed", error="unavailable"
                    )
                    return

                result_dir = request.result_path
                try:
                    os.makedirs(result_dir, exist_ok=True)
                except OSError:
                    self._states[request.task_id] = PreviewResult(
                        status="failed", error="convert_failed"
                    )
                    return

                temp_root = tempfile.mkdtemp(prefix=PREVIEW_TEMP_PREFIX, dir=result_dir)
                try:
                    out_dir = os.path.join(temp_root, "out")
                    os.makedirs(out_dir, exist_ok=True)
                    timeout = get_settings().office_preview_timeout
                    pdf_path = await convert_to_pdf(
                        request.input_file_path, out_dir, timeout_seconds=timeout
                    )
                    if not pdf_path or not os.path.isfile(pdf_path):
                        self._states[request.task_id] = PreviewResult(
                            status="failed", error="convert_failed"
                        )
                        return
                    if not _is_valid_pdf(pdf_path):
                        self._states[request.task_id] = PreviewResult(
                            status="failed", error="invalid_output"
                        )
                        return

                    preview_dir = os.path.join(result_dir, PREVIEW_DIRNAME)
                    os.makedirs(preview_dir, exist_ok=True)
                    target = os.path.join(preview_dir, PREVIEW_FILENAME)
                    os.replace(pdf_path, target)
                    self._states[request.task_id] = PreviewResult(
                        status="ready", path=target
                    )
                finally:
                    shutil.rmtree(temp_root, ignore_errors=True)
            finally:
                self._slot.release()
        except asyncio.CancelledError:
            self._states[request.task_id] = PreviewResult(status="failed", error="cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 - 只记录内部日志，对外稳定码
            logger.warning("预览转换异常 task=%s: %s", request.task_id, exc)
            self._states[request.task_id] = PreviewResult(
                status="failed", error="convert_failed"
            )


preview_service = PreviewService()
