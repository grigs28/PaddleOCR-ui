"""中心模型级心跳后台任务。

默认每 ``heartbeat_interval_s`` 秒向 ``{center}/api/cluster/lease/heartbeat``
POST 模型级心跳（``X-Agent-Token``）；启动后立即发送一次，随服务关闭取消。
失败仅记录脱敏类型/状态码，不包含中心响应正文、异常正文或令牌，不影响控制
器主流程。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math

LOGGER = logging.getLogger("paddleocr.controller.pa_heartbeat")


def _sanitized_error(exc: BaseException) -> str:
    status = getattr(exc, "status", None)
    if isinstance(status, bool) or not isinstance(status, int):
        status = None
    name = type(exc).__name__
    if status is not None:
        return f"{name}:http_{status}"
    return name


class HeartbeatLoop:
    """中心模型心跳循环；可注入 ``sleep``/``clock`` 便于测试。"""

    def __init__(
        self,
        service,
        lease_client,
        *,
        interval_s: float = 5.0,
        sleep=None,
        clock=None,
        logger=None,
    ) -> None:
        if (
            isinstance(interval_s, bool)
            or not isinstance(interval_s, (int, float))
            or not (float(interval_s) > 0)
        ):
            raise ValueError("heartbeat_interval_s 必须是正数")
        self._service = service
        self._lease_client = lease_client
        self._interval_s = float(interval_s)
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._clock = clock
        self._logger = logger or LOGGER
        self._task: asyncio.Task | None = None
        self._stopped = False
        self.last_error: str | None = None
        self.last_yield_error: str | None = None
        self.last_ok_at: float | None = None
        self.attempts = 0
        self.successes = 0

    @property
    def started(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def interval_s(self) -> float:
        return self._interval_s

    def _now(self) -> float:
        if self._clock is not None:
            try:
                return float(self._clock())
            except Exception:  # noqa: BLE001
                pass
        loop = asyncio.get_running_loop()
        return float(loop.time())

    async def run_once(self) -> bool:
        """发送一次心跳；任何失败只记录脱敏错误并返回 False。"""

        self.attempts += 1
        try:
            builder = getattr(self._service, "heartbeat_payload", None)
            if not callable(builder):
                builder = getattr(
                    self._service, "build_heartbeat_payload", None
                )
            if not callable(builder):
                raise AttributeError("service missing heartbeat_payload")
            payload = builder()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 构造失败同样不得影响主流程
            code = _sanitized_error(exc)
            self.last_error = code
            record = getattr(self._service, "record_heartbeat", None)
            if callable(record):
                record(code)
            self._logger.warning("heartbeat payload failed: %s", code)
            return False
        try:
            response = await self._lease_client.heartbeat(payload)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 心跳失败只记录脱敏类型/状态
            code = _sanitized_error(exc)
            self.last_error = code
            record = getattr(self._service, "record_heartbeat", None)
            if callable(record):
                record(code)
            self._logger.warning("heartbeat failed: %s", code)
            return False
        apply = getattr(self._service, "apply_yield_leases", None)
        if callable(apply):
            try:
                result = apply(response)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 解析失败保守记录，不崩
                code = _sanitized_error(exc)
                self.last_yield_error = code
                record_yield = getattr(
                    self._service, "record_yield_error", None
                )
                if callable(record_yield):
                    record_yield(code)
                self._logger.warning(
                    "yield_leases apply failed: %s", code
                )
            else:
                yerr = getattr(self._service, "yield_error", None)
                self.last_yield_error = (
                    yerr if isinstance(yerr, str) and yerr else None
                )
        else:
            self.last_yield_error = None
        self.last_error = None
        self.last_ok_at = self._now()
        self.successes += 1
        record = getattr(self._service, "record_heartbeat", None)
        if callable(record):
            record(None)
        return True

    def _record_error(self, code: str, message: str) -> None:
        self.last_error = code
        record = getattr(self._service, "record_heartbeat", None)
        if callable(record):
            record(code)
        self._logger.error(message, code)

    async def _run(self) -> None:
        try:
            next_at = self._now()
            while not self._stopped:
                await self.run_once()
                if self._stopped:
                    return
                # 绝对节拍：发送耗时不计入间隔；落后时跳过错过的节拍。
                next_at += self._interval_s
                now = self._now()
                if next_at <= now:
                    missed = (
                        math.floor((now - next_at) / self._interval_s) + 1
                    )
                    next_at += missed * self._interval_s
                delay = max(0.0, next_at - now)
                if delay > 0:
                    try:
                        await self._sleep(delay)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        code = _sanitized_error(exc)
                        self._record_error(
                            code, "heartbeat sleep failed: %s"
                        )
                        await asyncio.sleep(0)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 任务意外退出记录并可见
            code = _sanitized_error(exc)
            self._record_error(code, "heartbeat task exited unexpectedly: %s")

    async def start(self) -> None:
        if self.started:
            return
        self._stopped = False
        self._task = asyncio.create_task(
            self._run(), name="controller-pa-heartbeat"
        )
        # 让任务立即执行第一次发送（不阻塞等待网络完成）。
        await asyncio.sleep(0)

    async def stop(self) -> None:
        self._stopped = True
        task = self._task
        self._task = None
        if task is None:
            return
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception as exc:  # noqa: BLE001 - 关闭尽力而为
            self._logger.warning(
                "heartbeat task ended with error: %s",
                type(exc).__name__,
            )

    async def aclose(self) -> None:
        await self.stop()


ModelHeartbeatLoop = HeartbeatLoop
