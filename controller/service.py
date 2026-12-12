"""域控制器状态机：ensure、保活、空闲回收与启动对账。

设计要点：

- 所有时间来自注入的 ``clock``（aware UTC）；所有等待使用注入的 ``sleep``，
  测试不需要真实 sleep。
- ``ensure`` 的等待者与 ``touch`` 登记的在途请求分开表示：等待者只增加
  ``ensure_waiters``，绝不伪装成引擎活动；任一非零都阻止空闲回收。
- 共享 acquire 在后台按 chunk 运行，总预算 ``lease_wait_total_s``；单个
  ``ensure`` 的 ``wait_s`` 到期只影响本次等待，后台 acquire 继续。
- 域完全空闲后需持续 ``idle_grace_s``（默认 5 秒）才回收；回收顺序为
  drain → 反序 stop → 整卡 GPU 校验 → release。stop/GPU 失败进入 error 且
  绝不 release。
- 写路径同时检查 ``write_operations_available``（三重闸门 + token 路径），
  TAKEOVER 还要求启动对账通过 5562 三字段与 ``takeover.ok``。
"""

from __future__ import annotations

import asyncio
import math
import re
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from controller.activity import ActivityRegistry
from controller.engines import (
    ENGINE_ORDER,
    V6_CONTAINER,
    VL_CONTAINERS,
    EngineStartTimeout,
)
from controller.lease import LeaseError, LeaseInfo, LeaseProtocolError, LeaseWaitTimeout

DEFAULT_CONTAINERS = {
    "vl": tuple(VL_CONTAINERS),
    "v6": (V6_CONTAINER,),
}
ALLOWED_ENSURE_ENGINES = frozenset({"vl", "v6", "both"})
ALLOWED_TOUCH_ENGINES = frozenset({"vl", "v6"})
ALLOWED_PHASES = frozenset({"start", "heartbeat", "end"})
RUNNING_STATES = frozenset({"running", "restarting"})
LOST_HTTP_STATUSES = frozenset({401, 403, 404, 409, 410})
BLOCKED_RELEASE_STATES = frozenset({"draining", "stopping", "releasing"})
IDLE_RELEASABLE_STATES = frozenset(
    {"idle", "ready", "serving", "acquiring", "loading"}
)
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
DEFAULT_MAX_ACTIVITY_ENTRIES = 10000
SAFE_OPERATION_ERROR_CODES = frozenset(
    {"stop_failed", "gpu_busy", "reconcile_failed"}
)


class ServiceError(Exception):
    """控制器状态机错误；``code`` 供 API 映射。"""

    code = "service_error"

    def __init__(self, message: str = "", *, code: str | None = None) -> None:
        self.code = code if code is not None else type(self).code
        super().__init__(message)


class ServiceDisabledError(ServiceError):
    code = "disabled"


class WriteUnavailableError(ServiceError):
    code = "write_unavailable"


class LeaseWaitTimeoutError(ServiceError):
    code = "lease_wait_timeout"


class EngineLoadTimeoutError(ServiceError):
    code = "engine_load_timeout"


class LeaseLostError(ServiceError):
    code = "lease_lost"


class ReleaseConflictError(ServiceError):
    code = "release_conflict"


class ReleaseInProgressError(ServiceError):
    code = "release_in_progress"


class TakeoverRefusedError(ServiceError):
    code = "takeover_refused"


class OperationNotFoundError(ServiceError):
    code = "operation_not_found"


class ActivityLimitError(ServiceError):
    code = "activity_limit"


class _NullRecoveryGuard:
    """未注入恢复锁时的 no-op 守卫。"""

    def acquire(self) -> None:
        pass

    def release(self) -> None:
        pass


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _as_utc(value: datetime, what: str = "时间") -> datetime:
    if not isinstance(value, datetime):
        raise TypeError(f"{what}必须是 datetime")
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{what}必须是 aware datetime")
    return value.astimezone(timezone.utc)


def _running(state: str | None) -> bool:
    return isinstance(state, str) and state.strip().lower() in RUNNING_STATES


@dataclass
class Operation:
    """一次异步 release 操作；只保存白名单摘要。"""

    operation_id: str
    kind: str
    status: str
    force: bool
    created_at: str
    finished_at: str | None = None
    error: str | None = None
    drain_timed_out: bool = False
    task: asyncio.Task | None = field(default=None, repr=False)

    def summary(self) -> dict:
        return {
            "operation_id": self.operation_id,
            "kind": self.kind,
            "status": self.status,
            "force": self.force,
            "created_at": self.created_at,
            "finished_at": self.finished_at,
            "error": self.error,
            "drain_timed_out": self.drain_timed_out,
        }


class ControllerService:
    """租约/引擎状态机；真实动作统一受配置闸门约束。"""

    def __init__(
        self,
        settings,
        *,
        lease,
        engines,
        agent,
        activity: ActivityRegistry | None = None,
        state_store=None,
        clock=None,
        sleep=None,
        takeover_probe=None,
        takeover_ok_path: str | Path = "/etc/paddleocr/takeover.ok",
        containers_by_engine: dict[str, tuple[str, ...]] | None = None,
        poll_interval_s: float = 1.0,
        drain_poll_interval_s: float = 1.0,
        renew_backoff_base_s: float = 1.0,
        renew_backoff_max_s: float = 60.0,
        max_activity_entries: int = DEFAULT_MAX_ACTIVITY_ENTRIES,
        recovery_guard=None,
    ) -> None:
        if not isinstance(max_activity_entries, int) or max_activity_entries <= 0:
            raise ValueError("max_activity_entries 必须是正整数")
        self.settings = settings
        self._lease_client = lease
        self._engines = engines
        self._agent = agent
        self.activity = (
            activity
            if activity is not None
            else ActivityRegistry(stale_s=settings.activity_stale_s)
        )
        self._state_store = state_store
        self._clock = clock if clock is not None else _utcnow
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._takeover_probe = takeover_probe
        self._takeover_ok_path = Path(takeover_ok_path)
        self._containers = {
            engine: tuple(containers)
            for engine, containers in (
                containers_by_engine
                if containers_by_engine is not None
                else DEFAULT_CONTAINERS
            ).items()
        }
        self._poll_interval_s = poll_interval_s
        self._drain_poll_interval_s = drain_poll_interval_s
        self._renew_backoff_base_s = renew_backoff_base_s
        self._renew_backoff_max_s = renew_backoff_max_s
        self._max_activity_entries = max_activity_entries
        self._recovery_guard = (
            recovery_guard if recovery_guard is not None else _NullRecoveryGuard()
        )

        self._state = "disabled" if not settings.enabled else "idle"
        self._lease: LeaseInfo | None = None
        self._loaded: set[str] = set()
        self._ensure_waiters = 0
        self._tracked_activity: dict[tuple[str, str], datetime] = {}
        self._warmup_pins: dict[str, datetime] = {}
        self._empty_since: datetime | None = None
        self._recovery_until: datetime | None = None
        self._last_error: str | None = None
        self._last_gpu_free: bool | None = None

        self._startup_done = False
        self._startup_task: asyncio.Task | None = None
        self._acquire_task: asyncio.Task | None = None
        self._acquire_error: Exception | None = None
        self._acquire_backoff_s = renew_backoff_base_s
        self._load_tasks: dict[str, asyncio.Task] = {}
        self._renew_at: datetime | None = None
        self._renew_not_before: datetime | None = None
        self._renew_attempt = 0
        self._renew_failed = False

        self._operations: dict[str, Operation] = {}
        self._last_operation: Operation | None = None
        self._active_release: Operation | None = None
        # 只记录被 release 主动取消的加载任务；用弱引用避免无界增长。
        self._release_cancelled_tasks: weakref.WeakSet = weakref.WeakSet()
        self._cleanup_pending = False
        self._cleanup_origin: str | None = None
        self._cleanup_error_code: str | None = None

    # ------------------------------------------------------------------ clock
    def _now(self) -> datetime:
        return _as_utc(self._clock(), "时钟")

    def _normalize_now(self, now: datetime | None) -> datetime:
        return self._now() if now is None else _as_utc(now, "tick 时间")

    def _lease_expiry(self) -> datetime | None:
        if self._lease is None:
            return None
        return datetime.fromtimestamp(self._lease.expires_at, tz=timezone.utc)

    def _compute_renew_at(self, lease: LeaseInfo) -> datetime:
        margin = self.settings.lease_ttl_s * (1 - self.settings.renew_at_ratio)
        return datetime.fromtimestamp(lease.expires_at, tz=timezone.utc) - timedelta(
            seconds=margin
        )

    # ---------------------------------------------------------------- gates
    def _raise_if_blocked(self) -> None:
        if not self.settings.enabled:
            raise ServiceDisabledError("控制器未启用")
        if self._state == "lease_lost":
            raise LeaseLostError("租约已丢失，拒绝新请求")
        if self._state == "error":
            raise ServiceError("控制器处于 error 状态", code="controller_error")
        if self._state in BLOCKED_RELEASE_STATES:
            raise ReleaseInProgressError("正在释放，拒绝新请求")

    def _require_write(self) -> None:
        if not self.settings.enabled:
            raise ServiceDisabledError("控制器未启用")
        if not self.settings.write_operations_available:
            raise WriteUnavailableError("写操作不可用")

    def _acquire_recovery_guard(self, *, release: bool = False) -> None:
        """启动对账/释放阶段持跨进程恢复锁；busy 时 fail-closed。"""

        try:
            self._recovery_guard.acquire()
        except Exception as exc:  # noqa: BLE001 - 锁不可用时拒绝动作
            if release:
                raise ReleaseConflictError(
                    "恢复锁被 watchdog 占用"
                ) from exc
            raise ServiceError(
                "恢复锁被 watchdog 占用", code="recovery_locked"
            ) from exc

    # ---------------------------------------------------------------- ensure
    async def ensure(self, engine: str, request_id: str, wait_s: int) -> dict:
        """获取租约并加载目标引擎；返回 ready 摘要快照。"""

        if engine not in ALLOWED_ENSURE_ENGINES:
            raise ValueError(f"未知引擎: {engine}")
        if not isinstance(request_id, str) or not request_id:
            raise ValueError("request_id 必须是非空字符串")
        if not isinstance(wait_s, int) or isinstance(wait_s, bool) or wait_s <= 0:
            raise ValueError("wait_s 必须是正整数")

        self._require_write()
        self._raise_if_blocked()
        await self._ensure_startup()
        self._raise_if_blocked()

        targets = ENGINE_ORDER if engine == "both" else (engine,)
        self._ensure_waiters += 1
        # 新等待者进入即打断既有空闲计时，结束后重新计满 5 秒。
        self._empty_since = None
        try:
            deadline = self._now() + timedelta(seconds=wait_s)
            while True:
                self._raise_if_blocked()
                now = self._now()
                expiry = self._lease_expiry()
                if expiry is not None and now >= expiry:
                    await self._lose_lease("lease_expired")
                    self._raise_if_blocked()
                if self._lease is None:
                    if self._acquire_task is None or self._acquire_task.done():
                        # 上一次共享 acquire 的失败不得永久毒化；下一次 ensure
                        # 重新启动一轮带预算的 acquire。
                        self._start_acquire()
                    if now >= deadline:
                        raise LeaseWaitTimeoutError("等待租约超时")
                    await self._sleep(self._poll_interval_s)
                    continue
                if self._renew_failed and any(
                    name not in self._loaded for name in targets
                ):
                    raise ServiceError(
                        "续租失败，拒绝新的引擎加载", code="renew_failed"
                    )
                break

            self._state = "loading"
            for target in targets:
                self._raise_if_blocked()
                await self._load_engine(target)
            if self._state not in (
                "lease_lost",
                "error",
                *BLOCKED_RELEASE_STATES,
            ):
                self._state = (
                    "serving"
                    if self.activity.active_count() > 0
                    else "ready"
                )
            self._persist_state()
        finally:
            self._ensure_waiters -= 1
            self._mark_empty_if_idle(self._now())
        return self.snapshot()

    def start_startup(self) -> asyncio.Task:
        """返回唯一的 startup 任务；并发 ensure 与入口共享同一任务。"""

        task = self._startup_task
        if task is not None and not task.done():
            return task
        self._startup_task = asyncio.create_task(self.startup_reconcile())
        return self._startup_task

    async def _ensure_startup(self) -> None:
        if self._startup_done:
            return
        # shield：单个 ensure 等待者被取消不得取消共享 startup 任务。
        await asyncio.shield(self.start_startup())

    def _start_acquire(self) -> None:
        if self._acquire_task is not None and not self._acquire_task.done():
            return
        self._acquire_error = None
        self._acquire_backoff_s = self._renew_backoff_base_s
        if self._state in ("idle", "ready", "acquiring"):
            self._state = "acquiring"
        self._acquire_task = asyncio.create_task(self._run_acquire())

    async def _run_acquire(self) -> None:
        deadline = self._now() + timedelta(seconds=self.settings.lease_wait_total_s)
        while True:
            if self._state in (
                "disabled",
                "lease_lost",
                "error",
                *BLOCKED_RELEASE_STATES,
            ):
                return
            now = self._now()
            if now >= deadline:
                self._acquire_error = ServiceError(
                    "租约等待总预算耗尽", code="lease_wait_budget_exhausted"
                )
                return
            try:
                lease = await self._lease_client.acquire(
                    self.settings.lease_wait_chunk_s
                )
            except LeaseWaitTimeout as exc:
                self._acquire_error = exc
                if self._now() >= deadline:
                    return
                await self._sleep(self._poll_interval_s)
                continue
            except asyncio.CancelledError:
                raise
            except LeaseError as exc:
                self._acquire_error = exc
                await self._sleep(self._acquire_backoff_s)
                self._acquire_backoff_s = min(
                    self._acquire_backoff_s * 2, self._renew_backoff_max_s
                )
                continue
            except Exception as exc:  # noqa: BLE001 - 可重试异常，退避后继续
                self._acquire_error = exc
                await self._sleep(self._acquire_backoff_s)
                self._acquire_backoff_s = min(
                    self._acquire_backoff_s * 2, self._renew_backoff_max_s
                )
                continue

            if lease is None:
                self._acquire_error = ServiceError(
                    "中心未返回租约", code="lease_unavailable"
                )
                return
            self._adopt_lease(lease)
            return

    def _adopt_lease(self, lease: LeaseInfo) -> None:
        self._lease = lease
        self._acquire_error = None
        self._renew_failed = False
        self._renew_attempt = 0
        self._renew_not_before = self._now()
        self._renew_at = self._compute_renew_at(lease)
        self._last_error = None
        if self._state in ("idle", "acquiring", "ready"):
            self._state = "acquiring"
        self._persist_state()

    async def _load_engine(self, engine: str) -> None:
        if engine in self._loaded:
            return
        task = self._load_tasks.get(engine)
        if task is None:
            task = asyncio.create_task(self._load_engine_task(engine))
            self._load_tasks[engine] = task
            task.add_done_callback(
                lambda finished, name=engine: self._forget_load_task(name, finished)
            )
        try:
            # shield：单个等待者取消不得连带取消共享加载任务。
            await asyncio.shield(task)
        except asyncio.CancelledError:
            if task in self._release_cancelled_tasks:
                # 仅 release 主动取消的加载任务转换为业务冲突；其他取消保持
                # asyncio CancelledError 语义。
                raise ReleaseInProgressError("正在释放，等待者被取消") from None
            raise
        finally:
            if task.done():
                self._forget_load_task(engine, task)

    def _forget_load_task(self, engine: str, task: asyncio.Task) -> None:
        if self._load_tasks.get(engine) is task:
            self._load_tasks.pop(engine, None)
        if not task.cancelled():
            # 取回异常，避免共享任务无等待者时产生
            # “Task exception was never retrieved” 噪声。
            task.exception()

    def _raise_if_load_not_allowed(self) -> None:
        """engines.start 前的 fail-closed 前置检查。"""

        if self._state in BLOCKED_RELEASE_STATES:
            raise ReleaseInProgressError("正在释放，拒绝新的加载")
        if self._state == "lease_lost":
            raise LeaseLostError("租约已丢失，拒绝新的加载")
        if self._state == "error":
            raise ServiceError("控制器处于 error 状态", code="controller_error")
        if self._renew_failed:
            raise ServiceError("续租失败，拒绝新的引擎加载", code="renew_failed")
        if self._lease is None or self._now() >= self._lease_expiry():
            raise ServiceError("租约不可用", code="lease_unavailable")

    async def _load_engine_task(self, engine: str) -> None:
        self._raise_if_load_not_allowed()
        try:
            states = await self._read_states()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 无法对账时 fail-closed
            raise ServiceError("容器状态对账失败", code="reconcile_failed") from exc

        if _engine_has_running(states, engine, self._containers):
            try:
                healthy = await self._engines.health(engine)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ServiceError("引擎健康检查失败", code="engine_load_failed") from exc
            if healthy:
                self._raise_if_load_not_allowed()
                self._loaded.add(engine)
                return

        self._raise_if_load_not_allowed()
        if self._renew_failed:
            raise ServiceError("续租失败，拒绝新的引擎加载", code="renew_failed")

        self._state = "loading"
        try:
            started = await self._engines.start(engine)
        except asyncio.CancelledError:
            raise
        except EngineStartTimeout as exc:
            self._state = "error"
            self._last_error = "engine_load_timeout"
            raise EngineLoadTimeoutError("引擎加载超时") from exc
        except Exception as exc:  # noqa: BLE001 - 启动失败保留租约
            self._state = "error"
            self._last_error = "engine_load_failed"
            raise ServiceError("引擎启动失败", code="engine_load_failed") from exc
        if started is False:
            self._state = "error"
            self._last_error = "engine_load_failed"
            raise ServiceError("引擎未就绪", code="engine_load_failed")
        try:
            # 长启动期间 lease 可能已丢失/到期或进入释放，必须在加入 loaded
            # 前再次校验并停止刚启动的引擎。
            self._raise_if_load_not_allowed()
        except Exception:
            stop_failed = False
            try:
                await self._engines.stop(engine)
            except Exception:  # noqa: BLE001 - 保留残留清理任务
                stop_failed = True
            if stop_failed:
                self._state = "error"
                self._last_error = "engine_started_without_lease"
                self._mark_cleanup_pending(
                    "load", "engine_started_without_lease"
                )
            elif self._state not in (
                "lease_lost",
                "error",
                *BLOCKED_RELEASE_STATES,
            ):
                self._state = "error"
                self._last_error = "engine_started_without_lease"
            self._persist_state()
            raise
        self._loaded.add(engine)

    async def _read_states(self) -> dict[str, str]:
        states = await self._agent.container_states()
        if not isinstance(states, dict):
            raise ServiceError("docker.ps 状态不是映射", code="reconcile_failed")
        return states

    # ----------------------------------------------------------------- touch
    def touch(self, engine: str, request_id: str, phase: str) -> dict:
        self._require_write()
        if engine not in ALLOWED_TOUCH_ENGINES:
            raise ValueError(f"未知引擎: {engine}")
        if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
            raise ValueError("request_id 必须是 1..128 个安全字符")
        if phase not in ALLOWED_PHASES:
            raise ValueError(f"未知活动阶段: {phase}")
        if phase == "start":
            # 释放/丢失/error 下禁止新 start；heartbeat/end 仍允许完成 drain。
            self._raise_if_blocked()

        key = (engine, request_id)
        is_new = key not in self._tracked_activity
        if is_new and len(self._tracked_activity) >= self._max_activity_entries:
            raise ActivityLimitError("活动条目已达上限")

        now = self._now()
        if phase == "start":
            self.activity.start(engine, request_id, now)
            self._tracked_activity[key] = now
            self._empty_since = None
        elif phase == "heartbeat":
            self.activity.heartbeat(engine, request_id, now)
            self._tracked_activity[key] = now
            self._empty_since = None
        else:
            self.activity.end(engine, request_id, now)
            self._tracked_activity.pop(key, None)
            self._mark_empty_if_idle(now)
        self._refresh_activity_state()
        return {
            "engine": engine,
            "phase": phase,
            "active_count": self.activity.active_count(engine),
            "state": self._state,
        }

    def _refresh_activity_state(self) -> None:
        if self._lease is None or self._state not in ("ready", "serving"):
            return
        self._state = "serving" if self.activity.active_count() > 0 else "ready"

    def _mark_empty_if_idle(self, now: datetime) -> None:
        """在活动/等待者真正结束的时刻开始计算 5 秒空闲宽限。"""

        if self._lease is None or self._empty_since is not None:
            return
        if self._ensure_waiters > 0 or self.activity.active_count() > 0:
            return
        if self._warmup_pins or self._active_release is not None:
            return
        if self._recovery_until is not None and now < self._recovery_until:
            return
        self._empty_since = now

    # ---------------------------------------------------------------- warmup
    async def warmup(self, engine: str) -> dict:
        if engine not in ALLOWED_TOUCH_ENGINES:
            raise ValueError(f"未知引擎: {engine}")
        await self.ensure(
            engine,
            f"warmup-{uuid.uuid4().hex}",
            self.settings.lease_wait_total_s,
        )
        if self.settings.warmup_hold_s > 0:
            self._warmup_pins[engine] = self._now() + timedelta(
                seconds=self.settings.warmup_hold_s
            )
            self._empty_since = None
            self._persist_state()
        return self.snapshot()

    # --------------------------------------------------------------- release
    def request_release(self, force: bool = False) -> str:
        self._require_write()
        if self.settings.takeover and not self._startup_done:
            raise ServiceError(
                "启动对账尚未完成", code="startup_required"
            )
        if self._active_release is not None or self._state in BLOCKED_RELEASE_STATES:
            raise ReleaseConflictError("释放已在进行中")
        if self._lease is None and not self._loaded:
            raise ReleaseConflictError("当前没有可释放的租约或引擎")
        if not force and (
            self.activity.active_count() > 0 or self._ensure_waiters > 0
        ):
            raise ReleaseConflictError("仍有在途请求或等待者")

        operation = self._begin_release(force=force)
        return operation.operation_id

    def _begin_release(self, force: bool) -> Operation:
        if self._active_release is not None:
            raise ReleaseConflictError("释放已在进行中")
        # 释放阶段持恢复锁，watchdog 在控制器停止/释放期间不得并行处置。
        self._acquire_recovery_guard(release=True)
        try:
            operation = Operation(
                operation_id=uuid.uuid4().hex,
                kind="release",
                status="running",
                force=bool(force),
                created_at=self._now().isoformat(),
            )
            self._operations[operation.operation_id] = operation
            if len(self._operations) > 64:
                for stale in list(self._operations)[:-64]:
                    self._operations.pop(stale, None)
            self._last_operation = operation
            self._active_release = operation
            self._state = "draining"
            self._warmup_pins.clear()
            self._empty_since = None
            if force:
                # force 必须在返回 operation id 前立即取消活动与等待者。
                self._cancel_waiters_and_activity()
            operation.task = asyncio.create_task(
                self._run_release(operation, bool(force))
            )
            return operation
        except BaseException:
            self._recovery_guard.release()
            raise

    async def _run_release(self, operation: Operation, force: bool) -> None:
        try:
            self._state = "draining"
            if not force:
                deadline = self._now() + timedelta(
                    seconds=self.settings.shutdown_drain_timeout_s
                )
                while (
                    self.activity.active_count() > 0
                    or self._ensure_waiters > 0
                ):
                    if self._now() >= deadline:
                        operation.drain_timed_out = True
                        break
                    await self._sleep(self._drain_poll_interval_s)

            self._state = "stopping"
            states = await self._read_states()
            failures: dict[str, Exception] = {}
            for engine in reversed(ENGINE_ORDER):
                if _engine_has_running(states, engine, self._containers):
                    try:
                        await self._engines.stop(engine)
                    except Exception as exc:  # noqa: BLE001 - 继续尝试其余引擎
                        failures[engine] = exc
                        continue
                self._loaded.discard(engine)
            if failures:
                self._mark_cleanup_pending("release", "stop_failed")
                names = ", ".join(sorted(failures))
                raise ServiceError(
                    f"引擎停止失败: {names}", code="stop_failed"
                )
            self._clear_cleanup()

            self._state = "releasing"
            gpu_free = await self._engines.gpu_free_ok()
            self._last_gpu_free = bool(gpu_free)
            if not gpu_free:
                raise ServiceError("整卡 GPU 未达标", code="gpu_busy")

            if self._lease is not None:
                await self._lease_client.release(self._lease)
                self._lease = None
            self._clear_activity()
            self._state = "idle"
            self._empty_since = None
            operation.status = "succeeded"
            operation.finished_at = self._now().isoformat()
        except asyncio.CancelledError:
            operation.status = "failed"
            operation.error = "cancelled"
            operation.finished_at = self._now().isoformat()
            raise
        except Exception as exc:  # noqa: BLE001 - 保留租约并进入 error
            error_code = self._stable_release_error_code(exc)
            if error_code in ("stop_failed", "reconcile_failed"):
                self._mark_cleanup_pending("release", error_code)
            self._state = "error"
            self._last_error = error_code
            operation.status = "failed"
            operation.error = error_code
            operation.finished_at = self._now().isoformat()
        finally:
            try:
                self._active_release = None
                self._persist_state()
            finally:
                self._recovery_guard.release()

    @staticmethod
    def _stable_release_error_code(exc: Exception) -> str:
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code in SAFE_OPERATION_ERROR_CODES:
            return code
        return "release_failed"

    def _mark_cleanup_pending(self, origin: str, code: str) -> None:
        self._cleanup_pending = True
        self._cleanup_origin = origin
        self._cleanup_error_code = code

    def _clear_cleanup(self) -> None:
        self._cleanup_pending = False
        self._cleanup_origin = None
        self._cleanup_error_code = None

    def _cancel_waiters_and_activity(self) -> None:
        now = self._now()
        for engine, request_id in list(self._tracked_activity):
            self.activity.end(engine, request_id, now)
        self._tracked_activity.clear()
        for task in list(self._load_tasks.values()):
            if not task.done():
                self._release_cancelled_tasks.add(task)
                task.cancel()

    def _clear_activity(self) -> None:
        now = self._now()
        for engine, request_id in list(self._tracked_activity):
            self.activity.end(engine, request_id, now)
        self._tracked_activity.clear()

    async def shutdown(self) -> dict:
        if not self.settings.enabled:
            self._state = "disabled"
            return self.snapshot()
        if self._active_release is not None and self._active_release.task is not None:
            await asyncio.shield(self._active_release.task)
            return self.snapshot()
        if self._lease is None and not self._loaded:
            self._state = "idle"
            return self.snapshot()
        if not self.settings.write_operations_available:
            self._last_error = "shutdown_write_unavailable"
            return self.snapshot()
        operation = self._begin_release(force=False)
        assert operation.task is not None
        await asyncio.shield(operation.task)
        return self.snapshot()

    # -------------------------------------------------------------- snapshot
    def snapshot(self) -> dict:
        lease_summary = None
        if self._lease is not None:
            lease_summary = {
                "lease_id": self._lease.lease_id,
                "epoch": self._lease.epoch,
                "domain": self.settings.domain,
                "server_id": self._lease.server_id,
                "gpus": list(self._lease.gpus),
                "workers": self._lease.workers,
                "expires_at": self._lease.expires_at,
            }
        engines: dict[str, dict] = {}
        for engine in ENGINE_ORDER:
            pin = self._warmup_pins.get(engine)
            engines[engine] = {
                "loaded": engine in self._loaded,
                "inflight": self.activity.active_count(engine),
                "warmup_until": _iso(pin),
            }
        return {
            "state": self._state,
            "enabled": self.settings.enabled,
            "dry_run": self.settings.dry_run,
            "takeover": self.settings.takeover,
            "write_operations_available": self.settings.write_operations_available,
            "lease": lease_summary,
            "engines": engines,
            "inflight": {
                "total": self.activity.active_count(),
                "vl": self.activity.active_count("vl"),
                "v6": self.activity.active_count("v6"),
            },
            "ensure_waiters": self._ensure_waiters,
            "operation": (
                self._last_operation.summary()
                if self._last_operation is not None
                else None
            ),
            "recovery_until": _iso(self._recovery_until),
            "last_error": self._last_error,
            "gpu_free": self._last_gpu_free,
        }

    def operation_status(self, operation_id: str) -> dict | None:
        operation = self._operations.get(operation_id)
        return operation.summary() if operation is not None else None

    async def wait_operation(self, operation_id: str) -> dict:
        operation = self._operations.get(operation_id)
        if operation is None:
            raise OperationNotFoundError(f"未知操作: {operation_id}")
        if operation.task is not None:
            try:
                await asyncio.shield(operation.task)
            except asyncio.CancelledError:
                pass
        return operation.summary()

    # ------------------------------------------------------------------ tick
    async def tick(self, now: datetime | None = None) -> dict:
        now = self._normalize_now(now)
        if not self.settings.enabled:
            self._state = "disabled"
            return self.snapshot()

        if self._state == "error" and self._cleanup_pending:
            await self._retry_error_cleanup()

        if self._lease is not None:
            expiry = self._lease_expiry()
            if expiry is not None and now >= expiry:
                await self._lose_lease("lease_expired")
                return self.snapshot()
            if (
                self._renew_at is not None
                and now >= self._renew_at
                and (
                    self._renew_not_before is None
                    or now >= self._renew_not_before
                )
            ):
                await self._renew()
                if self._state in ("lease_lost", "error"):
                    return self.snapshot()

        self.activity.expire_stale(now)
        stale_s = self.activity.stale_s
        for key in [
            key
            for key, last_seen in self._tracked_activity.items()
            if (now - last_seen).total_seconds() >= stale_s
        ]:
            self._tracked_activity.pop(key, None)
        for engine in list(self._warmup_pins):
            if now >= self._warmup_pins[engine]:
                del self._warmup_pins[engine]

        if self._lease is not None and self._state in ("ready", "serving"):
            self._state = (
                "serving" if self.activity.active_count() > 0 else "ready"
            )

        if self._can_idle_release(now):
            if self._empty_since is None:
                self._empty_since = now
            elif (
                (now - self._empty_since).total_seconds()
                >= self.settings.idle_grace_s
            ):
                try:
                    self._begin_release(force=False)
                except ReleaseConflictError:
                    pass
        else:
            self._empty_since = None
        return self.snapshot()

    async def _retry_error_cleanup(self) -> None:
        """error 下 stop 失败后，每个 tick 继续尝试清理受管引擎。

        保留清理来源与原始稳定错误码：只有真正租约丢失（origin=lease_lost）
        且清理完成才进入 lease_lost；release/startup 清理成功仍保持 error。
        """

        if not self.settings.write_operations_available:
            return
        origin = self._cleanup_origin
        code = self._cleanup_error_code or "cleanup_failed"
        try:
            states = await self._read_states()
        except Exception:  # noqa: BLE001 - 保持 pending，下个 tick 再试
            if origin == "lease_lost":
                self._last_error = "lease_lost_reconcile_failed"
            else:
                self._last_error = code
            self._persist_state()
            return
        failures: dict[str, Exception] = {}
        for engine in reversed(ENGINE_ORDER):
            if engine in self._loaded or _engine_has_running(
                states, engine, self._containers
            ):
                try:
                    await self._engines.stop(engine)
                except Exception as exc:  # noqa: BLE001 - 继续尝试其余引擎
                    failures[engine] = exc
                    continue
                self._loaded.discard(engine)
        if failures:
            if origin == "lease_lost":
                self._last_error = "lease_lost_stop_failed"
            else:
                self._last_error = code
            self._persist_state()
            return

        self._clear_cleanup()
        if origin == "lease_lost" and self._lease is None:
            self._state = "lease_lost"
            self._last_error = "lease_lost"
        else:
            self._state = "error"
            self._last_error = code
        self._persist_state()

    def _can_idle_release(self, now: datetime) -> bool:
        if self._lease is None:
            return False
        if self._state not in IDLE_RELEASABLE_STATES:
            return False
        if self._ensure_waiters > 0:
            return False
        if self.activity.active_count() > 0:
            return False
        if self._warmup_pins:
            return False
        if self._active_release is not None:
            return False
        if any(not task.done() for task in self._load_tasks.values()):
            return False
        if self._recovery_until is not None and now < self._recovery_until:
            return False
        return True

    async def _renew(self) -> None:
        if self._lease is None:
            return
        now = self._now()
        if not self.settings.write_operations_available:
            self._renew_failed = True
            self._last_error = "renew_failed"
            return
        try:
            renewed = await self._lease_client.renew(self._lease)
        except asyncio.CancelledError:
            raise
        except LeaseError as exc:
            self._renew_failed = True
            self._last_error = "renew_failed"
            if _is_explicit_lost(exc):
                await self._lose_lease("lease_lost")
                return
            self._renew_attempt += 1
            delay = min(
                self._renew_backoff_base_s * (2 ** (self._renew_attempt - 1)),
                self._renew_backoff_max_s,
            )
            self._renew_not_before = now + timedelta(seconds=delay)
            self._persist_state()
            return
        except Exception as exc:  # noqa: BLE001 - 不延长本地有效期
            self._renew_failed = True
            self._last_error = "renew_failed"
            self._renew_attempt += 1
            delay = min(
                self._renew_backoff_base_s * (2 ** (self._renew_attempt - 1)),
                self._renew_backoff_max_s,
            )
            self._renew_not_before = now + timedelta(seconds=delay)
            self._persist_state()
            return

        self._lease = renewed
        self._renew_failed = False
        self._renew_attempt = 0
        self._renew_not_before = now
        self._renew_at = self._compute_renew_at(renewed)
        self._last_error = None
        self._persist_state()

    async def _lose_lease(self, reason: str) -> None:
        # 只有“已经丢失且租约已清空”才是真正重复；error 状态下的 TTL 到期
        # 仍必须清租约并尽力停止受管引擎，不能直接返回留下残留。
        if self._state == "lease_lost" and self._lease is None:
            return
        was_error = self._state == "error"
        if not was_error:
            self._state = "lease_lost"
        self._last_error = (
            "lease_expired" if reason == "lease_expired" else "lease_lost"
        )
        self._lease = None
        self._renew_at = None
        self._warmup_pins.clear()
        for task in list(self._load_tasks.values()):
            if not task.done():
                task.cancel()

        if not self.settings.write_operations_available:
            self._loaded.clear()
            self._persist_state()
            return

        reconcile_failed = False
        try:
            states = await self._read_states()
        except Exception:  # noqa: BLE001 - 无法对账时停止全部受管引擎
            reconcile_failed = True
            states = {}

        failures: dict[str, Exception] = {}
        for engine in reversed(ENGINE_ORDER):
            if not (
                reconcile_failed
                or engine in self._loaded
                or _engine_has_running(states, engine, self._containers)
            ):
                self._loaded.discard(engine)
                continue
            try:
                await self._engines.stop(engine)
            except Exception as exc:  # noqa: BLE001 - 继续尝试其余引擎
                failures[engine] = exc
                continue
            self._loaded.discard(engine)

        if failures or reconcile_failed:
            self._state = "error"
            if reconcile_failed:
                self._last_error = "lease_lost_reconcile_failed"
            else:
                self._last_error = "lease_lost_stop_failed"
            self._mark_cleanup_pending("lease_lost", self._last_error)
            self._persist_state()
            return
        # 真正的租约丢失且清理完成才进入 lease_lost；首次与重试成功一致。
        self._clear_cleanup()
        self._state = "lease_lost"
        self._last_error = "lease_lost"
        self._persist_state()

    # ------------------------------------------------------------- reconcile
    async def startup_reconcile(self) -> dict:
        if self._startup_done:
            return self.snapshot()
        if not self.settings.enabled:
            self._state = "disabled"
            self._startup_done = True
            return self.snapshot()
        # 启动对账阶段持恢复锁；watchdog 只在控制器未处于该阶段时才可处置。
        self._acquire_recovery_guard()
        cancelled = False
        try:
            if self.settings.takeover:
                await self._check_takeover()

            now = self._now()
            self._recovery_until = now + timedelta(
                seconds=self.settings.recovery_grace_s
            )
            stored = {}
            if self._state_store is not None:
                stored = self._state_store.load()
                if self._state_store.last_error:
                    self._last_error = self._state_store.last_error

            adopted = False
            stored_lease = self._stored_lease(stored, now)
            if stored_lease is not None and self.settings.write_operations_available:
                try:
                    renewed = await self._lease_client.renew(stored_lease)
                except LeaseError:
                    self._last_error = "stored_lease_renew_failed"
                else:
                    self._adopt_lease(renewed)
                    adopted = True

            if adopted:
                try:
                    states = await self._read_states()
                except Exception as exc:  # noqa: BLE001 - 无法确认引擎状态
                    self._state = "error"
                    self._last_error = "reconcile_failed"
                    return self.snapshot()
                self._loaded = set()
                for engine in ENGINE_ORDER:
                    if not _engine_has_running(
                        states, engine, self._containers
                    ):
                        continue
                    try:
                        healthy = await self._engines.health(engine)
                    except Exception:  # noqa: BLE001 - 健康不可用不得当 ready
                        healthy = False
                    if healthy:
                        self._loaded.add(engine)
                # running 但 health 未通过的引擎不得进入 ready；ensure 会走
                # docker.ps + health + start 的恢复路径。
                self._state = "ready" if self._loaded else "idle"
            else:
                await self._startup_stop_unleased()

            self._persist_state()
            return self.snapshot()
        except asyncio.CancelledError:
            # 取消不是一次完成的对账；不得置 startup_done，后续 ensure 可重试。
            cancelled = True
            raise
        finally:
            if not cancelled:
                self._startup_done = True
            self._recovery_guard.release()

    async def _startup_stop_unleased(self) -> None:
        try:
            states = await self._read_states()
        except Exception:  # noqa: BLE001
            self._last_error = "reconcile_failed"
            if self.settings.takeover and self.settings.write_operations_available:
                self._state = "error"
                self._mark_cleanup_pending("startup", "reconcile_failed")
            else:
                self._loaded.clear()
                self._state = "idle"
            return

        self._loaded = {
            engine
            for engine in ENGINE_ORDER
            if _engine_has_running(states, engine, self._containers)
        }
        if not (self.settings.takeover and self.settings.write_operations_available):
            self._state = "idle"
            return

        failures: dict[str, Exception] = {}
        for engine in reversed(ENGINE_ORDER):
            if _engine_has_running(states, engine, self._containers):
                try:
                    await self._engines.stop(engine)
                except Exception as exc:  # noqa: BLE001 - 继续尝试其余引擎
                    failures[engine] = exc
                    continue
                self._loaded.discard(engine)
        if failures:
            self._state = "error"
            self._last_error = "startup_stop_failed"
            self._mark_cleanup_pending("startup", "startup_stop_failed")
            return
        self._clear_cleanup()
        try:
            gpu_free = await self._engines.gpu_free_ok()
        except Exception:  # noqa: BLE001 - GPU 不可用不得当空闲
            self._state = "error"
            self._last_error = "startup_gpu_check_failed"
            return
        self._last_gpu_free = bool(gpu_free)
        if not gpu_free:
            self._state = "error"
            self._last_error = "startup_gpu_busy"
            return
        self._loaded.clear()
        self._state = "idle"

    async def _check_takeover(self) -> None:
        if self._takeover_probe is None:
            self._refuse_takeover("probe_not_configured")
        try:
            health = await self._takeover_probe()
        except Exception:  # noqa: BLE001
            self._refuse_takeover("probe_failed")
        if not isinstance(health, dict):
            self._refuse_takeover("probe_invalid")
        if health.get("lifecycle_owner") != "paddleocr-controller":
            self._refuse_takeover("lifecycle_owner")
        if health.get("lease_management") is not False:
            self._refuse_takeover("lease_management")
        if health.get("container_management") is not False:
            self._refuse_takeover("container_management")
        try:
            ok_file = self._takeover_ok_path.is_file()
        except OSError:
            ok_file = False
        if not ok_file:
            self._refuse_takeover("takeover_ok_missing")

    def _refuse_takeover(self, reason: str) -> None:
        self._state = "error"
        self._last_error = f"takeover_refused: {reason}"
        raise TakeoverRefusedError(f"拒绝 TAKEOVER: {reason}")

    def _stored_lease(self, stored: dict, now: datetime) -> LeaseInfo | None:
        if not isinstance(stored, dict):
            return None
        lease_id = stored.get("lease_id")
        epoch = stored.get("epoch")
        expires_at = stored.get("expires_at")
        domain = stored.get("domain")
        if not isinstance(lease_id, str) or not lease_id:
            return None
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
            return None
        if isinstance(expires_at, bool) or not isinstance(
            expires_at, (int, float)
        ):
            return None
        try:
            expiry_is_finite = math.isfinite(float(expires_at))
        except (OverflowError, ValueError):
            expiry_is_finite = False
        if not expiry_is_finite or expires_at <= now.timestamp():
            return None
        if domain != self.settings.domain:
            return None
        server_id = stored.get("server_id")
        if not isinstance(server_id, str) or not server_id:
            server_id = "unknown"
        return LeaseInfo(
            lease_id=lease_id,
            epoch=epoch,
            server_id=server_id,
            gpus=[self.settings.gpu],
            workers=1,
            expires_at=expires_at,
        )

    def _persist_state(self) -> None:
        if self._state_store is None:
            return
        payload = {
            "state": self._state,
            "updated_at": self._now().isoformat(),
            "engines": sorted(self._loaded),
        }
        if self._lease is not None:
            payload.update(
                {
                    "lease_id": self._lease.lease_id,
                    "epoch": self._lease.epoch,
                    "expires_at": self._lease.expires_at,
                    "domain": self.settings.domain,
                    "server_id": self._lease.server_id,
                }
            )
        if self._recovery_until is not None:
            payload["recovery_until"] = self._recovery_until.isoformat()
        if self._last_operation is not None:
            payload["operation"] = self._last_operation.operation_id
        try:
            self._state_store.save(payload)
        except Exception:  # noqa: BLE001 - 状态写入失败不改变内存状态
            self._last_error = "state_save_failed"

    # --------------------------------------------------------------- cleanup
    async def aclose(self) -> None:
        tasks: list[asyncio.Task] = []
        for task in (
            self._acquire_task,
            self._startup_task,
            *self._load_tasks.values(),
            *(op.task for op in self._operations.values() if op.task is not None),
        ):
            if task is not None and not task.done():
                tasks.append(task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


def _engine_has_running(
    states: dict[str, str], engine: str, containers: dict[str, tuple[str, ...]]
) -> bool:
    return any(
        _running(states.get(container))
        for container in containers.get(engine, ())
    )


def _is_explicit_lost(exc: LeaseError) -> bool:
    if isinstance(exc, LeaseProtocolError):
        return True
    if exc.status in LOST_HTTP_STATUSES:
        return True
    detail = (exc.detail or "").lower()
    return "lost" in detail or "expired" in detail


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)
