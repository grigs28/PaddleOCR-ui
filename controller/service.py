"""域控制器状态机：引擎级 ensure、保活、5 秒回收与域租约分层。

设计要点（0.2.0）：

- 每个引擎有独立 :class:`EngineRuntime`；``lock + generation`` 串行该引擎的
  stop/start，``stop_pending`` 时 ensure 等待 stop 结束再重新对账。
- 引擎空闲基准为 ``max(last_activity,last_waiter_left,load_done,
  recovery_until,warmup_until)``，deadline = 基准 + ``idle_grace_s``（默认 5 秒，多卡可按整卡宽限配置）。
  每引擎 asyncio timer 使用注入 ``timer_sleep``/``clock`` 的绝对 deadline 循环，
  不依赖 1 秒 tick；tick 只做兜底对账。
- 引擎级启动/停止失败只写该引擎状态，不写域 ``error``，不阻断另一引擎；
  stop 失败置 ``loaded=false/degraded`` 并退避重试，后续 ensure 重新对账。
- 只有所有受管引擎回收、全队列清空、整卡 GPU 达标后才 release 域租约；
  GPU busy 使用 ``release_retry_at`` 持续退避重查，不强制 release。
- 域 ``error`` 仅用于 lease_lost/启动对账等致命状态；owner_mismatch 拒绝新动作
  但既不 release 也不自动 stop。
"""

from __future__ import annotations

import asyncio
import inspect
import math
import re
import uuid
import weakref
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from controller.activity import ActivityRegistry
from controller.card_cleanup import CardCleaner, CardCleanupError
from controller.engines import (
    ENGINE_ORDER,
    V6_CONTAINER,
    VL_CONTAINERS,
    EngineStartTimeout,
)
from controller.lease import (
    MAX_EXPIRES_AT,
    LeaseConflict,
    LeaseError,
    LeaseInfo,
    LeaseProtocolError,
    LeaseWaitTimeout,
)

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
IDLE_RELEASABLE_STATES = frozenset({"idle", "ready", "acquiring"})
# startup 未完成的两种语义：
# - takeover_pending：探针失败/takeover.ok 缺失/owner 尚未验证，watchdog 不得停容器；
# - startup_incomplete：owner 已验证，但对账/GPU/续租暂时失败，可退避重试。
STARTUP_PENDING_STATES = frozenset({"startup_incomplete", "takeover_pending"})
ENGINE_LOADING_STATES = frozenset({"waiting_lease", "loading"})
FATAL_ENGINE_STOP_ERRORS = frozenset({"stop_failed", "reconcile_failed"})
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
CLEANUP_CODE_RE = re.compile(
    r"^(?:card_cleanup_[a-z0-9_]+|card_occupied_no_cleaner|lease_expired)$"
)
FATAL_DOMAIN_STATES = frozenset(
    {
        "owner_mismatch",
        "lease_lost",
        "error",
        "startup_incomplete",
        "takeover_pending",
    }
)


def _safe_cleanup_code(value) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if CLEANUP_CODE_RE.match(text):
        return text
    return "card_cleanup_failed"
DEFAULT_MAX_ACTIVITY_ENTRIES = 10000
SAFE_OPERATION_ERROR_CODES = frozenset(
    {"stop_failed", "gpu_busy", "reconcile_failed", "owner_mismatch"}
)
DEFAULT_READY_HOLD_S = 5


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


class StartupIncompleteError(ServiceError):
    code = "startup_incomplete"


class TakeoverPendingError(StartupIncompleteError):
    """owner 尚未验证（探针失败/takeover.ok 缺失）；阻断动作但不触发 watchdog 停容器。"""

    code = "takeover_pending"


class EngineNotLoadedError(ServiceError):
    """目标引擎已停止/正在 stop；网关必须重新 ensure。"""

    code = "engine_not_loaded"


class OwnerMismatchError(ServiceError):
    """5562 owner 三字段失配；拒绝新动作并等待运维处理。"""

    code = "owner_mismatch"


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


class _TakeoverRetry(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


class _OwnerFieldsMismatch(Exception):
    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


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
class EngineRuntime:
    """单个引擎的独立状态、锁、代次与派生任务。"""

    name: str
    state: str = "idle"
    loaded: bool = False
    waiters: int = 0
    inflight: int = 0
    last_activity: datetime | None = None
    idle_deadline: datetime | None = None
    stop_pending: bool = False
    last_error: str | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0
    stop_task: asyncio.Task | None = field(default=None, repr=False)
    idle_timer: asyncio.Task | None = field(default=None, repr=False)
    ready_hold_until: datetime | None = None
    warmup_until: datetime | None = None
    load_task: asyncio.Task | None = field(default=None, repr=False)
    load_done: datetime | None = None
    last_waiter_left: datetime | None = None
    stop_retry_at: datetime | None = None
    stop_backoff_s: float = 1.0

    def summary(self, *, detailed: bool = True) -> dict:
        payload = {
            "state": self.state,
            "loaded": self.loaded,
            "waiters": self.waiters,
            "inflight": self.inflight,
            "idle_deadline": _iso(self.idle_deadline),
            "stop_pending": self.stop_pending,
            "warmup_until": _iso(self.warmup_until),
        }
        if detailed:
            payload.update(
                {
                    "last_error": self.last_error,
                    "ready_hold_until": _iso(self.ready_hold_until),
                    "last_activity": _iso(self.last_activity),
                    "stop_retry_at": _iso(self.stop_retry_at),
                }
            )
        return payload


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
        timer_sleep=None,
        takeover_probe=None,
        takeover_ok_path: str | Path = "/etc/paddleocr/takeover.ok",
        containers_by_engine: dict[str, tuple[str, ...]] | None = None,
        poll_interval_s: float = 1.0,
        drain_poll_interval_s: float = 1.0,
        renew_backoff_base_s: float = 1.0,
        renew_backoff_max_s: float = 60.0,
        release_retry_base_s: float = 1.0,
        release_retry_max_s: float = 60.0,
        stop_retry_base_s: float = 1.0,
        stop_retry_max_s: float = 60.0,
        startup_retry_base_s: float = 1.0,
        startup_retry_max_s: float = 60.0,
        owner_recheck_s: float = 30.0,
        max_activity_entries: int = DEFAULT_MAX_ACTIVITY_ENTRIES,
        recovery_guard=None,
        card_cleaner: CardCleaner | None = None,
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
        self._timer_sleep = (
            timer_sleep if timer_sleep is not None else self._sleep
        )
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
        self._release_retry_base_s = release_retry_base_s
        self._release_retry_max_s = release_retry_max_s
        self._stop_retry_base_s = stop_retry_base_s
        self._stop_retry_max_s = stop_retry_max_s
        self._startup_retry_base_s = startup_retry_base_s
        self._startup_retry_max_s = startup_retry_max_s
        self._owner_recheck_s = float(owner_recheck_s)
        self._max_activity_entries = max_activity_entries
        self._recovery_guard = (
            recovery_guard if recovery_guard is not None else _NullRecoveryGuard()
        )
        self._card_cleaner = card_cleaner

        self._engine_runtimes: dict[str, EngineRuntime] = {
            engine: EngineRuntime(engine) for engine in self._containers
        }

        self._state = "disabled" if not settings.enabled else "idle"
        self._lease: LeaseInfo | None = None
        self._ensure_waiters = 0
        self._tracked_activity: dict[tuple[str, str], datetime] = {}
        self._recovery_until: datetime | None = None
        self._last_error: str | None = None
        self._last_gpu_free: bool | None = None

        self._startup_done = False
        self._startup_task: asyncio.Task | None = None
        self._startup_retry_at: datetime | None = None
        self._startup_backoff_s = startup_retry_base_s
        # 在 startup 任何探针/persist 之前缓存 state file 中的 stored lease；
        # startup pending 期间 _persist_state() 必须继续写这份 lease，否则原子
        # 覆盖会把它抹掉，下一轮误判为 unleased 并停掉运行中的引擎。
        self._startup_stored: dict | None = None
        self._startup_pending_lease: LeaseInfo | None = None
        # 状态文件原始字节真实不可读（不是“字段被丢弃”）。此时磁盘 lease
        # 内容未知，startup 完成/内存 lease 接管前禁止任何 _persist_state()
        # 原子覆盖写，否则会把“未知”改写成“无租约”，下一轮误停引擎。
        # 每次成功 load() 都会清除该标记。
        self._startup_store_unreadable = False
        # 只有 _check_takeover() 真实成功（探针 + owner 三字段 + takeover.ok）
        # 才可为 True；重启/owner 失配必须为 False，watchdog 只信此标志。
        self._owner_verified = False
        self._owner_recheck_at: datetime | None = None
        self._acquire_task: asyncio.Task | None = None
        self._acquire_backoff_s = renew_backoff_base_s
        self._renew_at: datetime | None = None
        self._renew_not_before: datetime | None = None
        self._renew_attempt = 0
        self._renew_failed = False

        self._operations: dict[str, Operation] = {}
        self._last_operation: Operation | None = None
        self._active_release: Operation | None = None
        self._release_retry_at: datetime | None = None
        self._release_retry_task: asyncio.Task | None = None
        self._closing = False
        self._release_backoff_s = release_retry_base_s
        self._lease_lost_retry_at: datetime | None = None
        self._lease_lost_backoff_s = release_retry_base_s
        # 只记录被 release 主动取消的加载任务；用弱引用避免无界增长。
        self._release_cancelled_tasks: weakref.WeakSet = weakref.WeakSet()
        self._cleanup_pending = False
        self._cleanup_origin: str | None = None
        self._cleanup_error_code: str | None = None
        self._release_origin_state: str | None = None
        self._release_origin_error: str | None = None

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

    def _engine(self, engine: str) -> EngineRuntime:
        try:
            return self._engine_runtimes[engine]
        except KeyError as exc:
            raise ValueError(f"未知引擎: {engine}") from exc

    def _idle_grace_s(self) -> float:
        return float(self.settings.idle_grace_s)

    def _ready_hold_s(self) -> float:
        return min(float(DEFAULT_READY_HOLD_S), self._idle_grace_s())

    # ---------------------------------------------------------------- gates
    def _raise_if_blocked(self) -> None:
        if not self.settings.enabled:
            raise ServiceDisabledError("控制器未启用")
        if self._state == "owner_mismatch":
            raise OwnerMismatchError("5562 owner 不匹配，拒绝新动作")
        if self._state == "lease_lost":
            raise LeaseLostError("租约已丢失，拒绝新请求")
        if self._state == "error":
            raise ServiceError("控制器处于 error 状态", code="controller_error")
        if self._state == "startup_incomplete":
            raise StartupIncompleteError("启动对账尚未完成")
        if self._state == "takeover_pending":
            raise TakeoverPendingError("owner 尚未验证，启动对账未完成")
        if self._state in BLOCKED_RELEASE_STATES:
            raise ReleaseInProgressError("正在释放，拒绝新请求")

    def _raise_if_fatal_for_ensure(self, *, allow_startup: bool = False) -> None:
        if not self.settings.enabled:
            raise ServiceDisabledError("控制器未启用")
        if self._state == "owner_mismatch":
            raise OwnerMismatchError("5562 owner 不匹配，拒绝新动作")
        if self._state == "lease_lost":
            raise LeaseLostError("租约已丢失，拒绝新请求")
        if self._state == "error":
            raise ServiceError("控制器处于 error 状态", code="controller_error")
        if self._state == "startup_incomplete" and not allow_startup:
            raise StartupIncompleteError("启动对账尚未完成")
        if self._state == "takeover_pending" and not allow_startup:
            raise TakeoverPendingError("owner 尚未验证，启动对账未完成")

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
        # startup_incomplete 时仍允许进入 _ensure_startup 触发受控重试；
        # 重试仍失败会由 _ensure_startup 抛 StartupIncompleteError。
        self._raise_if_fatal_for_ensure(allow_startup=True)
        if self._closing:
            raise ServiceError("控制器正在关闭", code="closing")
        await self._ensure_startup()
        self._raise_if_fatal_for_ensure()
        if self._closing:
            raise ServiceError("控制器正在关闭", code="closing")
        # draining 阶段 release 仍在等待 ensure_waiters 归零；此时新增 waiter
        # 会与 release 互相等待。必须在计数前立即拒绝，由网关稍后重试。
        if self._state == "draining":
            raise ReleaseInProgressError("正在释放，拒绝新的 ensure 等待者")

        targets = ENGINE_ORDER if engine == "both" else (engine,)
        self._ensure_waiters += 1
        for target in targets:
            runtime = self._engine(target)
            runtime.waiters += 1
            runtime.generation += 1
            runtime.ready_hold_until = None
            self._cancel_idle_timer(target)
        # 新请求在域 release 尚未进入 stopping 时取消 GPU busy 重试。
        self._cancel_release_retry_for_new_request()
        try:
            deadline = self._now() + timedelta(seconds=wait_s)
            while True:
                self._raise_if_fatal_for_ensure()
                if self._closing:
                    raise ServiceError("控制器正在关闭", code="closing")
                if self._state == "draining":
                    raise ReleaseInProgressError("正在释放，拒绝新的 ensure")
                if self._state in BLOCKED_RELEASE_STATES:
                    # stopping/releasing 阶段 drain 已结束或跳过，等待是安全的；
                    # 取消必须向上传播，finally 负责减少计数。
                    await self._await_active_release()
                    continue
                now = self._now()
                expiry = self._lease_expiry()
                if expiry is not None and now >= expiry:
                    await self._lose_lease("lease_expired")
                    self._raise_if_fatal_for_ensure()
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
                    not self._engine(name).loaded for name in targets
                ):
                    raise ServiceError(
                        "续租失败，拒绝新的引擎加载", code="renew_failed"
                    )
                break

            self._cancel_release_retry()
            if self._state not in (
                "owner_mismatch",
                "lease_lost",
                "error",
                *BLOCKED_RELEASE_STATES,
            ):
                self._state = "loading"
            for target in targets:
                self._raise_if_fatal_for_ensure()
                if self._state == "draining":
                    raise ReleaseInProgressError("正在释放，拒绝新的 ensure")
                if self._state in BLOCKED_RELEASE_STATES:
                    await self._await_active_release()
                    self._raise_if_fatal_for_ensure()
                await self._ensure_engine(target)
            self._refresh_domain_state()
            self._persist_state()
        finally:
            self._ensure_waiters -= 1
            now = self._now()
            for target in targets:
                runtime = self._engine(target)
                runtime.waiters = max(0, runtime.waiters - 1)
                runtime.last_waiter_left = now
                if runtime.loaded and runtime.waiters == 0:
                    runtime.ready_hold_until = now + timedelta(
                        seconds=self._ready_hold_s()
                    )
                self._schedule_idle_timer_if_idle(target, now)
            self._refresh_domain_state()
            self._maybe_schedule_domain_release(now)
            self._persist_state()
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
        if self._startup_done:
            return
        if self._state == "owner_mismatch":
            raise OwnerMismatchError("5562 owner 不匹配，拒绝新动作")
        if self._state == "takeover_pending":
            raise TakeoverPendingError("owner 尚未验证，启动对账未完成")
        raise StartupIncompleteError("启动对账尚未完成")

    async def _await_active_release(self) -> None:
        operation = self._active_release
        if operation is not None and operation.task is not None:
            # shield 只保护共享 release 任务；等待者自身的取消必须传播，
            # 否则 finally 不会退出、ensure_waiters 不会被减少。
            await asyncio.shield(operation.task)
        else:
            await self._sleep(self._poll_interval_s)

    def _start_acquire(self) -> None:
        if self._closing:
            return
        if self._acquire_task is not None and not self._acquire_task.done():
            return
        self._acquire_backoff_s = self._renew_backoff_base_s
        if self._state in ("idle", "ready", "acquiring"):
            self._state = "acquiring"
        self._acquire_task = asyncio.create_task(self._run_acquire())

    async def _call_cleanup_prepare(
        self, wait_s: float, remaining_ttl: float
    ) -> None:
        prepare = self._card_cleaner.prepare
        threshold = int(self.settings.gpu_free_mb_threshold)
        kwargs: dict[str, float] = {}
        try:
            signature = inspect.signature(prepare)
        except (TypeError, ValueError):
            signature = None
        if signature is None:
            kwargs["wait_s"] = wait_s
        else:
            params = signature.parameters
            if "wait_s" in params:
                kwargs["wait_s"] = wait_s
            elif "max_wait_s" in params:
                kwargs["max_wait_s"] = wait_s
            elif any(
                param.kind is inspect.Parameter.VAR_KEYWORD
                for param in params.values()
            ):
                kwargs["wait_s"] = wait_s
        await asyncio.wait_for(
            prepare(
                self.settings.gpu,
                self._agent,
                threshold,
                **kwargs,
            ),
            timeout=min(float(wait_s), float(remaining_ttl)),
        )

    async def _prepare_cleanup_after_acquire(
        self, lease: LeaseInfo
    ) -> str | None:
        expiry = datetime.fromtimestamp(lease.expires_at, tz=timezone.utc)
        now = self._now()
        if now >= expiry:
            return "lease_expired"
        remaining_ttl = (expiry - now).total_seconds()
        if remaining_ttl <= 0:
            return "lease_expired"
        wait_limit = min(
            float(self.settings.card_cleanup_wait_s), remaining_ttl
        )
        try:
            await self._call_cleanup_prepare(wait_limit, remaining_ttl)
        except asyncio.TimeoutError:
            return "card_cleanup_timeout"
        except asyncio.CancelledError:
            raise
        except CardCleanupError as exc:
            return _safe_cleanup_code(exc.code)
        except Exception:  # noqa: BLE001 - 清卡异常不得绕过
            return "card_cleanup_failed"
        if self._now() >= expiry:
            return "lease_expired"
        return None

    def _enter_cleanup_release_error(
        self, lease: LeaseInfo, code: str
    ) -> None:
        safe = _safe_cleanup_code(code)
        self._lease = lease
        self._startup_stored = None
        self._startup_pending_lease = None
        self._renew_at = None
        self._renew_not_before = None
        self._renew_failed = False
        if self._state not in FATAL_DOMAIN_STATES:
            self._state = "error"
            self._last_error = f"{safe}; release_failed"
        self._persist_state()

    def _recover_cancelled_cleanup_state(self) -> None:
        if self._state not in ("acquiring", "idle", "ready"):
            return
        self._state = "idle"
        self._last_error = "card_cleanup_cancelled"
        self._persist_state()

    async def _discard_unadopted_lease(
        self, lease: LeaseInfo, code: str
    ) -> tuple[bool, bool]:
        """释放刚拿到但未采用的租约；返回 (released, cancelled)。"""

        released = False
        try:
            await self._lease_client.release(lease)
            released = True
        except asyncio.CancelledError:
            self._enter_cleanup_release_error(lease, code)
            return False, True
        except LeaseConflict:
            released = True
        except LeaseError as exc:
            if getattr(exc, "status", None) in (404, 409):
                released = True
        except Exception:  # noqa: BLE001 - 真实释放失败 fail-closed
            released = False
        if not released:
            self._enter_cleanup_release_error(lease, code)
            return False, False
        self._lease = None
        if self._state in ("acquiring", "idle", "ready"):
            self._last_error = _safe_cleanup_code(code)
        self._refresh_domain_state()
        self._persist_state()
        return True, False

    def _stop_acquire_without_waiters(self) -> None:
        if self._state in ("acquiring", "idle", "ready"):
            self._state = "idle"
        self._persist_state()

    def _should_stop_acquire_without_waiters(self) -> bool:
        return (
            self._ensure_waiters == 0
            and not self._closing
            and self._state not in FATAL_DOMAIN_STATES
        )

    async def _discard_lease_without_adopt(
        self, lease: LeaseInfo, code: str = "card_cleanup_cancelled"
    ) -> tuple[bool, bool]:
        """释放未采用租约；非 fatal/非释放中状态恢复 idle。"""

        released, cancelled = await self._discard_unadopted_lease(
            lease, code
        )
        if released or cancelled:
            if self._state in ("acquiring", "idle", "ready"):
                self._state = "idle"
                self._last_error = "card_cleanup_cancelled"
                self._persist_state()
        return released, cancelled

    async def _run_acquire(self) -> None:
        deadline = self._now() + timedelta(seconds=self.settings.lease_wait_total_s)
        while True:
            if self._closing:
                return
            if self._state in (
                "disabled",
                "owner_mismatch",
                "lease_lost",
                "error",
                "startup_incomplete",
                "takeover_pending",
                *BLOCKED_RELEASE_STATES,
            ):
                return
            if self._should_stop_acquire_without_waiters():
                self._stop_acquire_without_waiters()
                return
            now = self._now()
            if now >= deadline:
                return
            try:
                lease = await self._lease_client.acquire(
                    self.settings.lease_wait_chunk_s
                )
            except LeaseWaitTimeout:
                if self._closing or self._state in FATAL_DOMAIN_STATES:
                    return
                if self._should_stop_acquire_without_waiters():
                    self._stop_acquire_without_waiters()
                    return
                if self._now() >= deadline:
                    return
                await self._sleep(self._poll_interval_s)
                continue
            except asyncio.CancelledError:
                raise
            except LeaseError:
                if self._closing or self._state in FATAL_DOMAIN_STATES:
                    return
                if self._should_stop_acquire_without_waiters():
                    self._stop_acquire_without_waiters()
                    return
                await self._sleep(self._acquire_backoff_s)
                self._acquire_backoff_s = min(
                    self._acquire_backoff_s * 2, self._renew_backoff_max_s
                )
                continue
            except Exception:  # noqa: BLE001 - 可重试异常，退避后继续
                if self._closing or self._state in FATAL_DOMAIN_STATES:
                    return
                if self._should_stop_acquire_without_waiters():
                    self._stop_acquire_without_waiters()
                    return
                await self._sleep(self._acquire_backoff_s)
                self._acquire_backoff_s = min(
                    self._acquire_backoff_s * 2, self._renew_backoff_max_s
                )
                continue

            if lease is None:
                return
            if (
                self._closing
                or self._state in FATAL_DOMAIN_STATES
                or self._state in BLOCKED_RELEASE_STATES
            ):
                # 关闭/ fatal / 释放中：不采用迟到租约。
                _, cancelled = await self._discard_lease_without_adopt(
                    lease, "card_cleanup_cancelled"
                )
                if cancelled:
                    raise asyncio.CancelledError()
                return
            if self._should_stop_acquire_without_waiters():
                _, cancelled = await self._discard_lease_without_adopt(
                    lease, "card_cleanup_cancelled"
                )
                if cancelled:
                    raise asyncio.CancelledError()
                return
            if self._card_cleaner is None:
                self._adopt_lease(lease)
                return
            lease_handled = False
            try:
                cleanup_code = await self._prepare_cleanup_after_acquire(
                    lease
                )
                if cleanup_code is not None:
                    released, cancelled = await self._discard_unadopted_lease(
                        lease, cleanup_code
                    )
                    lease_handled = True
                    if cancelled:
                        raise asyncio.CancelledError()
                    if not released:
                        return
                    if (
                        self._closing
                        or self._state in FATAL_DOMAIN_STATES
                        or self._state in BLOCKED_RELEASE_STATES
                    ):
                        return
                    if self._ensure_waiters == 0:
                        self._stop_acquire_without_waiters()
                        return
                    await self._sleep(self._acquire_backoff_s)
                    self._acquire_backoff_s = min(
                        self._acquire_backoff_s * 2,
                        self._renew_backoff_max_s,
                    )
                    if (
                        self._closing
                        or self._state in FATAL_DOMAIN_STATES
                        or self._state in BLOCKED_RELEASE_STATES
                    ):
                        return
                    if self._ensure_waiters == 0:
                        self._stop_acquire_without_waiters()
                        return
                    continue
                if (
                    self._closing
                    or self._state in FATAL_DOMAIN_STATES
                    or self._state in BLOCKED_RELEASE_STATES
                    or self._should_stop_acquire_without_waiters()
                ):
                    released, cancelled = await self._discard_lease_without_adopt(
                        lease, "card_cleanup_cancelled"
                    )
                    lease_handled = True
                    if cancelled:
                        raise asyncio.CancelledError()
                    return
                self._adopt_lease(lease)
                return
            except asyncio.CancelledError:
                if not lease_handled:
                    await self._discard_lease_without_adopt(
                        lease, "card_cleanup_cancelled"
                    )
                elif self._lease is None:
                    # 已在失败退避期间取消：租约已释放，恢复非 fatal 状态。
                    self._recover_cancelled_cleanup_state()
                raise

    def _adopt_lease(self, lease: LeaseInfo) -> None:
        self._lease = lease
        # adopted 成功后 stored/pending 缓存由内存 lease 取代。
        self._startup_stored = None
        self._startup_pending_lease = None
        self._renew_failed = False
        self._renew_attempt = 0
        self._renew_not_before = self._now()
        self._renew_at = self._compute_renew_at(lease)
        self._last_error = None
        self._lease_lost_retry_at = None
        if self._state in ("idle", "acquiring", "ready"):
            self._state = "acquiring"
        self._persist_state()

    async def _ensure_engine(self, engine: str) -> None:
        runtime = self._engine(engine)
        while True:
            stop_task = runtime.stop_task
            if stop_task is not None and not stop_task.done():
                try:
                    await asyncio.shield(stop_task)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - stop 结果由 runtime 记录
                    pass
                continue
            load_task = runtime.load_task
            if load_task is None or load_task.done():
                load_task = asyncio.create_task(self._load_engine_task(engine))
                runtime.load_task = load_task
                load_task.add_done_callback(
                    lambda finished, name=engine: self._forget_load_task(
                        name, finished
                    )
                )
            try:
                # shield：单个等待者取消不得连带取消共享加载任务。
                await asyncio.shield(load_task)
            except asyncio.CancelledError:
                if load_task in self._release_cancelled_tasks:
                    raise ReleaseInProgressError("正在释放，等待者被取消") from None
                raise
            finally:
                if load_task.done() and runtime.load_task is load_task:
                    runtime.load_task = None
            return

    def _forget_load_task(self, engine: str, task: asyncio.Task) -> None:
        runtime = self._engine_runtimes.get(engine)
        if runtime is not None and runtime.load_task is task:
            runtime.load_task = None
        if not task.cancelled():
            # 取回异常，避免共享任务无等待者时产生
            # “Task exception was never retrieved” 噪声。
            task.exception()

    def _raise_if_load_not_allowed(self, *, check_renew: bool = True) -> None:
        """engines.start 前的 fail-closed 前置检查。

        ``check_renew=False`` 只用于对已加载引擎做容器状态/健康对账：续租失败
        不得阻断健康引擎继续 serving，只阻断新的 start。
        """

        if self._state in BLOCKED_RELEASE_STATES:
            raise ReleaseInProgressError("正在释放，拒绝新的加载")
        if self._state == "owner_mismatch":
            raise OwnerMismatchError("5562 owner 不匹配，拒绝新的加载")
        if self._state == "lease_lost":
            raise LeaseLostError("租约已丢失，拒绝新的加载")
        if self._state == "error":
            raise ServiceError("控制器处于 error 状态", code="controller_error")
        if self._state == "startup_incomplete":
            raise StartupIncompleteError("启动对账尚未完成")
        if self._state == "takeover_pending":
            raise TakeoverPendingError("owner 尚未验证，启动对账未完成")
        if check_renew and self._renew_failed:
            raise ServiceError("续租失败，拒绝新的引擎加载", code="renew_failed")
        if self._lease is None or self._now() >= self._lease_expiry():
            raise ServiceError("租约不可用", code="lease_unavailable")

    async def _load_engine_task(self, engine: str) -> None:
        runtime = self._engine(engine)
        async with runtime.lock:
            self._raise_if_load_not_allowed(check_renew=False)
            try:
                states = await self._read_states()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 无法对账时 fail-closed
                self._set_engine_error(
                    engine, "reconcile_failed", state="error"
                )
                raise ServiceError(
                    "容器状态对账失败", code="reconcile_failed"
                ) from exc

            if _engine_has_running(states, engine, self._containers):
                healthy = False
                try:
                    healthy = await self._engines.health(engine)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 健康不可用不得当 ready
                    healthy = False
                if healthy:
                    self._raise_if_load_not_allowed(check_renew=False)
                    self._set_engine_ready(engine)
                    self._arm_ready_hold(engine)
                    return
                # running 但不健康：先清理陈旧容器再走 start，避免假 ready。
                try:
                    await self._engines.stop(engine)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 记录后仍尝试启动
                    runtime.loaded = False
                    self._set_engine_error(
                        engine, "stop_failed", state="degraded"
                    )
                    self._schedule_stop_retry(engine)
                    raise ServiceError(
                        "无法清理不健康引擎", code="stop_failed"
                    ) from None

            # stale loaded：容器未运行或健康失败，不得沿用旧 loaded。
            runtime.loaded = False
            runtime.state = "idle"
            self._raise_if_load_not_allowed()
            if self._renew_failed:
                raise ServiceError(
                    "续租失败，拒绝新的引擎加载", code="renew_failed"
                )

            runtime.state = "loading"
            try:
                started = await self._engines.start(engine)
            except asyncio.CancelledError:
                raise
            except EngineStartTimeout as exc:
                self._set_engine_error(
                    engine, "engine_load_timeout", state="error"
                )
                raise EngineLoadTimeoutError("引擎加载超时") from exc
            except Exception as exc:  # noqa: BLE001 - 启动失败保留租约
                self._set_engine_error(
                    engine, "engine_load_failed", state="error"
                )
                raise ServiceError(
                    "引擎启动失败", code="engine_load_failed"
                ) from exc
            if started is False:
                self._set_engine_error(
                    engine, "engine_load_failed", state="error"
                )
                raise ServiceError("引擎未就绪", code="engine_load_failed")
            try:
                # 长启动期间 lease 可能已丢失/到期或进入释放，必须在加入
                # loaded 前再次校验并停止刚启动的引擎。
                self._raise_if_load_not_allowed()
            except Exception:
                stop_failed = False
                try:
                    await self._engines.stop(engine)
                except Exception:  # noqa: BLE001 - 保留残留清理任务
                    stop_failed = True
                runtime.loaded = False
                self._set_engine_error(
                    engine, "engine_started_without_lease", state="error"
                )
                if stop_failed:
                    self._schedule_stop_retry(engine)
                self._persist_state()
                raise
            self._set_engine_ready(engine)
            self._arm_ready_hold(engine)

    def _set_engine_ready(self, engine: str) -> None:
        runtime = self._engine(engine)
        now = self._now()
        runtime.loaded = True
        runtime.state = "ready"
        runtime.last_error = None
        runtime.stop_retry_at = None
        runtime.stop_backoff_s = self._stop_retry_base_s
        runtime.load_done = now

    def _set_engine_error(
        self, engine: str, code: str, *, state: str = "error"
    ) -> None:
        runtime = self._engine(engine)
        runtime.loaded = False
        runtime.state = state
        runtime.last_error = code
        runtime.ready_hold_until = None
        runtime.idle_deadline = None
        self._cancel_idle_timer(engine)

    async def _read_states(self) -> dict[str, str]:
        states = await self._agent.container_states()
        if not isinstance(states, dict):
            raise ServiceError("docker.ps 状态不是映射", code="reconcile_failed")
        return states

    # ------------------------------------------------------------- idle timer
    def _idle_baseline(self, engine: str) -> datetime | None:
        runtime = self._engine(engine)
        candidates = [
            runtime.last_activity,
            runtime.last_waiter_left,
            runtime.load_done,
            self._recovery_until,
            runtime.warmup_until,
        ]
        present = [value for value in candidates if value is not None]
        if not present:
            return None
        return max(present)

    def _compute_idle_deadline(self, engine: str, now: datetime) -> datetime:
        baseline = self._idle_baseline(engine)
        if baseline is None:
            baseline = now
        return baseline + timedelta(seconds=self._idle_grace_s())

    def _idle_timer_allowed(self, engine: str) -> bool:
        runtime = self._engine(engine)
        if not self.settings.enabled or not self.settings.write_operations_available:
            return False
        if not runtime.loaded or runtime.stop_pending:
            return False
        if runtime.waiters > 0 or self.activity.active_count(engine) > 0:
            return False
        if self._active_release is not None:
            return False
        if self._state in (
            "owner_mismatch",
            "lease_lost",
            "error",
            "startup_incomplete",
            "takeover_pending",
            *BLOCKED_RELEASE_STATES,
        ):
            return False
        if self._lease is None:
            return False
        # recovery_until 已经作为 idle baseline 的一部分参与 deadline 计算，
        # 不能在宽限期内拒绝调度 timer，否则宽限结束后无人唤醒。
        return True

    def _cancel_idle_timer(self, engine: str) -> None:
        runtime = self._engine(engine)
        timer = runtime.idle_timer
        if timer is not None and not timer.done():
            timer.cancel()
        runtime.idle_timer = None
        runtime.idle_deadline = None

    def _schedule_idle_timer_if_idle(
        self, engine: str, now: datetime
    ) -> None:
        runtime = self._engine(engine)
        if not self._idle_timer_allowed(engine):
            self._cancel_idle_timer(engine)
            return
        deadline = self._compute_idle_deadline(engine, now)
        runtime.idle_deadline = deadline
        current = runtime.idle_timer
        if current is not None and not current.done():
            current.cancel()
        runtime.generation += 1
        generation = runtime.generation
        try:
            runtime.idle_timer = asyncio.create_task(
                self._idle_timer_loop(engine, generation, deadline)
            )
        except RuntimeError:  # 不在事件循环内（例如同步调用点）
            runtime.idle_timer = None

    async def _idle_timer_loop(
        self, engine: str, generation: int, deadline: datetime
    ) -> None:
        runtime = self._engine(engine)
        current = asyncio.current_task()
        try:
            while True:
                if runtime.generation != generation:
                    return
                now = self._now()
                if now >= deadline:
                    self._begin_engine_stop(
                        engine, generation, force=False, reason="idle"
                    )
                    return
                await self._timer_sleep((deadline - now).total_seconds())
        except asyncio.CancelledError:
            raise
        finally:
            if runtime.idle_timer is current:
                runtime.idle_timer = None

    def _arm_ready_hold(self, engine: str) -> None:
        runtime = self._engine(engine)
        now = self._now()
        runtime.ready_hold_until = now + timedelta(
            seconds=self._ready_hold_s()
        )
        self._schedule_idle_timer_if_idle(engine, now)

    # ----------------------------------------------------------- engine stop
    def _begin_engine_stop(
        self,
        engine: str,
        generation: int | None,
        *,
        force: bool,
        reason: str,
    ) -> asyncio.Task:
        runtime = self._engine(engine)
        existing = runtime.stop_task
        if existing is not None and not existing.done():
            return existing
        runtime.stop_pending = True
        runtime.state = "stopping"
        runtime.idle_deadline = None
        task = asyncio.create_task(
            self._stop_engine_task(engine, generation, force=force, reason=reason)
        )
        runtime.stop_task = task
        task.add_done_callback(
            lambda finished, name=engine: self._on_stop_done(name, finished)
        )
        return task

    def _on_stop_done(self, engine: str, task: asyncio.Task) -> None:
        runtime = self._engine_runtimes.get(engine)
        if runtime is not None and runtime.stop_task is task:
            runtime.stop_task = None
            runtime.stop_pending = False
        if not task.cancelled():
            task.exception()

    async def _stop_engine_task(
        self,
        engine: str,
        generation: int | None,
        *,
        force: bool,
        reason: str,
    ) -> bool:
        runtime = self._engine(engine)
        current = asyncio.current_task()
        try:
            async with runtime.lock:
                if not force:
                    if generation is not None and runtime.generation != generation:
                        runtime.state = "ready" if runtime.loaded else "idle"
                        return False
                    if runtime.waiters > 0 or self.activity.active_count(engine) > 0:
                        runtime.state = "ready" if runtime.loaded else "idle"
                        return False
                self._cancel_idle_timer(engine)
                runtime.idle_deadline = None
                runtime.state = "stopping"
                try:
                    await self._engines.stop(engine)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001 - 引擎级故障隔离
                    runtime.loaded = False
                    runtime.state = "degraded"
                    runtime.last_error = "stop_failed"
                    self._schedule_stop_retry(engine)
                    return False
                runtime.loaded = False
                runtime.state = "idle"
                runtime.last_error = None
                runtime.stop_retry_at = None
                runtime.stop_backoff_s = self._stop_retry_base_s
                runtime.ready_hold_until = None
                runtime.warmup_until = None
                return True
        finally:
            runtime.stop_pending = False
            if runtime.stop_task is current:
                runtime.stop_task = None
            self._refresh_domain_state()
            self._maybe_schedule_domain_release(self._now())
            self._persist_state()

    async def _stop_engine_now(
        self, engine: str, *, force: bool, reason: str
    ) -> bool:
        runtime = self._engine(engine)
        while True:
            existing = runtime.stop_task
            if existing is not None and not existing.done():
                try:
                    await asyncio.shield(existing)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
                if not force:
                    return not runtime.loaded
                continue
            task = self._begin_engine_stop(
                engine,
                runtime.generation,
                force=force,
                reason=reason,
            )
            return bool(await asyncio.shield(task))

    def _schedule_stop_retry(self, engine: str) -> None:
        runtime = self._engine(engine)
        delay = runtime.stop_backoff_s
        runtime.stop_retry_at = self._now() + timedelta(seconds=delay)
        runtime.stop_backoff_s = min(
            runtime.stop_backoff_s * 2, self._stop_retry_max_s
        )

    # ----------------------------------------------------------------- touch
    def touch(self, engine: str, request_id: str, phase: str) -> dict:
        self._require_write()
        if engine not in ALLOWED_TOUCH_ENGINES:
            raise ValueError(f"未知引擎: {engine}")
        if not isinstance(request_id, str) or not REQUEST_ID_RE.match(request_id):
            raise ValueError("request_id 必须是 1..128 个安全字符")
        if phase not in ALLOWED_PHASES:
            raise ValueError(f"未知活动阶段: {phase}")

        runtime = self._engine(engine)
        if phase in ("start", "heartbeat"):
            if self._state == "owner_mismatch":
                raise OwnerMismatchError("5562 owner 不匹配，拒绝新动作")
            if self._state in (
                "lease_lost",
                "error",
                "disabled",
                "startup_incomplete",
                "takeover_pending",
            ):
                self._raise_if_blocked()
            if not runtime.loaded or runtime.stop_pending:
                raise EngineNotLoadedError("引擎未加载或正在停止，请重新 ensure")
        if phase == "start":
            # 新 start 在 draining/stopping/releasing 下拒绝；已有请求的
            # heartbeat 仍允许完成 drain，但不能在已停止引擎上静默登记。
            self._raise_if_blocked()

        key = (engine, request_id)
        is_new = key not in self._tracked_activity
        if is_new and len(self._tracked_activity) >= self._max_activity_entries:
            raise ActivityLimitError("活动条目已达上限")

        now = self._now()
        if phase == "start":
            self.activity.start(engine, request_id, now)
            self._tracked_activity[key] = now
            runtime.last_activity = now
            runtime.ready_hold_until = None
            runtime.generation += 1
            self._cancel_idle_timer(engine)
            self._cancel_release_retry_for_new_request()
        elif phase == "heartbeat":
            self.activity.heartbeat(engine, request_id, now)
            self._tracked_activity[key] = now
            runtime.last_activity = now
            runtime.generation += 1
            self._cancel_idle_timer(engine)
            self._cancel_release_retry_for_new_request()
        else:
            removed = self.activity.end(engine, request_id, now)
            self._tracked_activity.pop(key, None)
            if removed:
                runtime.last_activity = now
                self._schedule_idle_timer_if_idle(engine, now)
        self._refresh_activity_state()
        self._persist_state()
        return {
            "engine": engine,
            "phase": phase,
            "active_count": self.activity.active_count(engine),
            "state": self._state,
        }

    def _refresh_activity_state(self) -> None:
        self._refresh_domain_state()

    def _refresh_domain_state(self) -> None:
        if not self.settings.enabled:
            self._state = "disabled"
            return
        if self._state in (
            "owner_mismatch",
            "lease_lost",
            "error",
            "startup_incomplete",
            "takeover_pending",
            *BLOCKED_RELEASE_STATES,
        ):
            return
        if self._lease is None:
            if self._acquire_task is not None and not self._acquire_task.done():
                self._state = "acquiring"
            else:
                self._state = "idle"
            return
        if any(
            runtime.load_task is not None and not runtime.load_task.done()
            for runtime in self._engine_runtimes.values()
        ):
            self._state = "loading"
            return
        if self.activity.active_count() > 0:
            self._state = "serving"
            return
        self._state = "ready"

    # ---------------------------------------------------------------- warmup
    async def warmup(self, engine: str) -> dict:
        if engine not in ALLOWED_TOUCH_ENGINES:
            raise ValueError(f"未知引擎: {engine}")
        await self.ensure(
            engine,
            f"warmup-{uuid.uuid4().hex}",
            self.settings.lease_wait_total_s,
        )
        runtime = self._engine(engine)
        if self.settings.warmup_hold_s > 0 and runtime.loaded:
            runtime.warmup_until = self._now() + timedelta(
                seconds=self.settings.warmup_hold_s
            )
            runtime.generation += 1
            self._schedule_idle_timer_if_idle(engine, self._now())
            self._persist_state()
        return self.snapshot()

    # --------------------------------------------------------------- release
    def request_release(self, force: bool = False) -> str:
        self._require_write()
        if self._state == "owner_mismatch":
            raise OwnerMismatchError("5562 owner 不匹配，拒绝 release")
        if self._state == "startup_incomplete":
            raise StartupIncompleteError("启动对账尚未完成，拒绝 release")
        if self._state == "takeover_pending":
            raise TakeoverPendingError("owner 尚未验证，拒绝 release")
        if self.settings.takeover and not self._startup_done:
            raise ServiceError(
                "启动对账尚未完成", code="startup_required"
            )
        if self._active_release is not None or self._state in BLOCKED_RELEASE_STATES:
            raise ReleaseConflictError("释放已在进行中")
        if self._lease is None and not any(
            runtime.loaded for runtime in self._engine_runtimes.values()
        ):
            raise ReleaseConflictError("当前没有可释放的租约或引擎")
        if not force and (
            self.activity.active_count() > 0 or self._ensure_waiters > 0
        ):
            raise ReleaseConflictError("仍有在途请求或等待者")

        operation = self._begin_release(force=force)
        return operation.operation_id

    def _begin_release(
        self, force: bool, *, allow_closing: bool = False
    ) -> Operation:
        if self._closing and not allow_closing:
            raise ReleaseConflictError("控制器正在关闭")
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
            self._release_origin_state = self._state
            self._release_origin_error = self._last_error
            self._state = "draining"
            self._release_retry_at = None
            self._cancel_release_retry()
            for engine in self._engine_runtimes:
                self._cancel_idle_timer(engine)
                self._engine(engine).warmup_until = None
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
        origin_state = self._release_origin_state
        origin_error = self._release_origin_error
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

            # 停止引擎前强制复核 owner；失配时既不 stop 也不 release，且不
            # 安排 release retry（owner 类错误 fail-closed 等待运维）。
            await self._verify_owner_or_mismatch()

            self._state = "stopping"
            for engine in self._engine_runtimes:
                self._cancel_idle_timer(engine)
            # 取消并等待所有 load_task：启动中的引擎不能在被 release 遗漏后
            # 继续变成新容器；取消后重新 docker.ps 对账再 stop。
            load_tasks = [
                runtime.load_task
                for runtime in self._engine_runtimes.values()
                if runtime.load_task is not None
                and not runtime.load_task.done()
            ]
            for task in load_tasks:
                self._release_cancelled_tasks.add(task)
                task.cancel()
            if load_tasks:
                await asyncio.gather(*load_tasks, return_exceptions=True)
            # 等待已派发的引擎 stop 任务，避免 release 与最后的 stop 竞争。
            for runtime in self._engine_runtimes.values():
                task = runtime.stop_task
                if task is not None and not task.done():
                    try:
                        await asyncio.shield(task)
                    except asyncio.CancelledError:
                        raise
                    except Exception:  # noqa: BLE001 - 结果由 runtime 记录
                        pass
            try:
                states = await self._read_states()
            except Exception as exc:  # noqa: BLE001 - 无法对账不得 release
                self._mark_cleanup_pending("release", "reconcile_failed")
                self._release_failed(
                    operation, "reconcile_failed", schedule_retry=True
                )
                raise ServiceError(
                    "容器状态对账失败", code="reconcile_failed"
                ) from exc

            failures: dict[str, Exception] = {}
            for engine in reversed(ENGINE_ORDER):
                runtime = self._engine(engine)
                if runtime.loaded or _engine_has_running(
                    states, engine, self._containers
                ):
                    stopped = await self._stop_engine_now(
                        engine, force=True, reason="release"
                    )
                    if not stopped:
                        failures[engine] = ServiceError(
                            "引擎停止失败", code="stop_failed"
                        )
            if failures:
                self._mark_cleanup_pending("release", "stop_failed")
                self._release_failed(
                    operation, "stop_failed", schedule_retry=True
                )
                raise ServiceError("引擎停止失败", code="stop_failed")

            self._clear_cleanup()
            self._state = "releasing"
            try:
                gpu_free = await self._engines.gpu_free_ok()
            except Exception as exc:  # noqa: BLE001 - GPU 状态不可用不得 release
                self._last_gpu_free = None
                self._release_failed(
                    operation, "gpu_busy", schedule_retry=True
                )
                raise ServiceError("整卡 GPU 状态不可用", code="gpu_busy") from exc
            self._last_gpu_free = bool(gpu_free)
            if not gpu_free:
                self._release_failed(
                    operation, "gpu_busy", schedule_retry=True
                )
                raise ServiceError("整卡 GPU 未达标", code="gpu_busy")
            # release 前再次强制复核 owner：中途失配绝不 release。
            await self._verify_owner_or_mismatch()

            if self._lease is not None:
                await self._lease_client.release(self._lease)
                self._lease = None
            self._clear_activity()
            self._state = "idle"
            if origin_state in FATAL_DOMAIN_STATES:
                self._last_error = None
            self._release_backoff_s = self._release_retry_base_s
            operation.status = "succeeded"
            operation.finished_at = self._now().isoformat()
        except asyncio.CancelledError:
            operation.status = "failed"
            operation.error = "cancelled"
            operation.finished_at = self._now().isoformat()
            raise
        except Exception as exc:  # noqa: BLE001 - 保留租约，不写域 error
            error_code = self._stable_release_error_code(exc)
            origin_fatal = origin_state in FATAL_DOMAIN_STATES
            # 稳定错误码写域级观测字段，但不把域 state 置为 error；引擎故障
            # 只反映在各自 EngineRuntime.last_error。owner 失配 / cleanup 释放
            # 失败的 fatal 状态保留原状态与原错误，绝不回退成 idle/ready。
            if self._state != "owner_mismatch" and not origin_fatal:
                self._last_error = error_code
            operation.status = "failed"
            operation.error = error_code
            operation.finished_at = self._now().isoformat()
            if (
                error_code != "owner_mismatch"
                and self._state != "owner_mismatch"
                and not origin_fatal
                and self._release_retry_at is None
            ):
                # 非 owner 失败按退避重查；owner_mismatch / fatal origin 必须
                # fail-closed 等待运维，且进入 mismatch 时已取消既有 retry。
                self._schedule_release_retry()
            if self._state == "owner_mismatch":
                if origin_fatal:
                    self._release_retry_at = None
                    self._cancel_release_retry()
            elif origin_fatal:
                self._state = origin_state
                self._release_retry_at = None
                self._cancel_release_retry()
                if origin_error is not None:
                    self._last_error = origin_error
            elif self._state in BLOCKED_RELEASE_STATES or self._state not in (
                "error",
                "lease_lost",
                "owner_mismatch",
            ):
                self._state = (
                    "ready"
                    if any(
                        runtime.loaded
                        for runtime in self._engine_runtimes.values()
                    )
                    else "idle"
                )
        finally:
            try:
                self._active_release = None
                self._release_origin_state = None
                self._release_origin_error = None
                self._persist_state()
            finally:
                self._recovery_guard.release()
                self._maybe_schedule_domain_release(self._now())

    def _release_failed(
        self, operation: Operation, code: str, *, schedule_retry: bool
    ) -> None:
        operation.status = "failed"
        operation.error = code
        operation.finished_at = self._now().isoformat()
        if schedule_retry:
            self._schedule_release_retry()

    @staticmethod
    def _stable_release_error_code(exc: Exception) -> str:
        code = getattr(exc, "code", None)
        if isinstance(code, str) and code in SAFE_OPERATION_ERROR_CODES:
            return code
        return "release_failed"

    def _schedule_release_retry(self) -> None:
        now = self._now()
        if self._release_retry_at is None:
            self._release_retry_at = now + timedelta(
                seconds=self._release_backoff_s
            )
            self._release_backoff_s = min(
                self._release_backoff_s * 2, self._release_retry_max_s
            )
        if self._release_retry_task is not None and not self._release_retry_task.done():
            return
        try:
            self._release_retry_task = asyncio.create_task(
                self._release_retry_loop()
            )
        except RuntimeError:
            self._release_retry_task = None

    async def _release_retry_loop(self) -> None:
        current = asyncio.current_task()
        try:
            while True:
                retry_at = self._release_retry_at
                if retry_at is None:
                    return
                now = self._now()
                if now < retry_at:
                    await self._timer_sleep((retry_at - now).total_seconds())
                    continue
                if self._state in BLOCKED_RELEASE_STATES:
                    return
                if (
                    self._ensure_waiters > 0
                    or self.activity.active_count() > 0
                ):
                    self._release_retry_at = None
                    return
                self._release_retry_at = None
                if self._can_attempt_domain_release(now):
                    try:
                        self._begin_release(force=False)
                    except ReleaseConflictError:
                        pass
                return
        except asyncio.CancelledError:
            raise
        finally:
            if self._release_retry_task is current:
                self._release_retry_task = None

    def _cancel_release_retry(self) -> None:
        task = self._release_retry_task
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()
        self._release_retry_task = None
        self._release_retry_at = None
        self._release_backoff_s = self._release_retry_base_s

    def _cancel_release_retry_for_new_request(self) -> None:
        if self._state in BLOCKED_RELEASE_STATES:
            return
        self._cancel_release_retry()

    def _can_attempt_domain_release(self, now: datetime) -> bool:
        if self._lease is None:
            return False
        if self._state not in IDLE_RELEASABLE_STATES:
            return False
        if self._ensure_waiters > 0 or self.activity.active_count() > 0:
            return False
        if any(
            runtime.warmup_until is not None and now < runtime.warmup_until
            for runtime in self._engine_runtimes.values()
        ):
            return False
        if self._active_release is not None:
            return False
        for runtime in self._engine_runtimes.values():
            if runtime.loaded or runtime.stop_pending:
                return False
            if runtime.stop_retry_at is not None:
                # stop 失败的退避期内不得立即重启全域回收，避免绕过退避。
                return False
            if runtime.load_task is not None and not runtime.load_task.done():
                return False
            if runtime.stop_task is not None and not runtime.stop_task.done():
                return False
        if self._recovery_until is not None and now < self._recovery_until:
            return False
        if self._release_retry_at is not None and now < self._release_retry_at:
            return False
        return True

    def _maybe_schedule_domain_release(self, now: datetime) -> None:
        if not self.settings.enabled or self._closing:
            return
        if not self._can_attempt_domain_release(now):
            return
        if self._release_retry_at is not None:
            self._release_retry_at = None
        try:
            self._begin_release(force=False)
        except ReleaseConflictError:
            pass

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
        for engine in self._engine_runtimes:
            self._cancel_idle_timer(engine)
        for runtime in self._engine_runtimes.values():
            task = runtime.load_task
            if task is not None and not task.done():
                self._release_cancelled_tasks.add(task)
                task.cancel()
        for task in list(self._load_tasks_snapshot()):
            if not task.done():
                self._release_cancelled_tasks.add(task)
                task.cancel()

    def _load_tasks_snapshot(self) -> list[asyncio.Task]:
        return [
            runtime.load_task
            for runtime in self._engine_runtimes.values()
            if runtime.load_task is not None
        ]

    def _clear_activity(self) -> None:
        now = self._now()
        for engine, request_id in list(self._tracked_activity):
            self.activity.end(engine, request_id, now)
        self._tracked_activity.clear()

    async def _cancel_and_wait_acquire_task(self) -> None:
        task = self._acquire_task
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def shutdown(self) -> dict:
        self._closing = True
        if not self.settings.enabled:
            self._state = "disabled"
            return self.snapshot()
        await self._cancel_and_wait_acquire_task()
        if self._active_release is not None and self._active_release.task is not None:
            await asyncio.shield(self._active_release.task)
            return self.snapshot()
        if self._lease is None and not any(
            runtime.loaded for runtime in self._engine_runtimes.values()
        ):
            if self._state not in FATAL_DOMAIN_STATES:
                self._state = "idle"
            return self.snapshot()
        if not self.settings.write_operations_available:
            if self._state not in FATAL_DOMAIN_STATES:
                self._last_error = "shutdown_write_unavailable"
            return self.snapshot()
        operation = self._begin_release(force=False, allow_closing=True)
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
        for engine, runtime in self._engine_runtimes.items():
            runtime.inflight = self.activity.active_count(engine)
            engines[engine] = runtime.summary(detailed=True)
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
            "release_retry_at": _iso(self._release_retry_at),
            "startup_retry_at": _iso(self._startup_retry_at),
            "startup_pending": self._state in STARTUP_PENDING_STATES,
            "owner_verified": bool(self._owner_verified),
        }

    def health_snapshot(self) -> dict:
        """免鉴权健康快照：不含 lease 身份、operation 与详细错误。"""

        engines = {
            engine: runtime.summary(detailed=False)
            for engine, runtime in self._engine_runtimes.items()
        }
        return {
            "state": self._state,
            "enabled": self.settings.enabled,
            "dry_run": self.settings.dry_run,
            "takeover": self.settings.takeover,
            "write_operations_available": self.settings.write_operations_available,
            "lease_held": self._lease is not None,
            "engines": engines,
            "inflight": {
                "total": self.activity.active_count(),
                "vl": self.activity.active_count("vl"),
                "v6": self.activity.active_count("v6"),
            },
            "gpu_free": self._last_gpu_free,
            "startup_pending": self._state in STARTUP_PENDING_STATES,
            "owner_verified": bool(self._owner_verified),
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

        if not self._startup_done:
            if self._startup_retry_at is not None and now >= self._startup_retry_at:
                self._startup_retry_at = None
                try:
                    await asyncio.shield(self.start_startup())
                except asyncio.CancelledError:
                    raise
                except ServiceError:
                    # 重试仍失败：状态机已记录 owner_mismatch/startup retry，
                    # tick 循环继续，不得让异常终止后台 tick。
                    pass

        if (
            self._cleanup_pending
            and self._state in ("error", "lease_lost")
        ):
            await self._retry_error_cleanup()

        if self._lease is not None:
            expiry = self._lease_expiry()
            if expiry is not None and now >= expiry:
                await self._lose_lease("lease_expired")
            elif (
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

        await self._maybe_owner_recheck(now)

        self.activity.expire_stale(now)
        stale_s = self.activity.stale_s
        for key in [
            key
            for key, last_seen in self._tracked_activity.items()
            if (now - last_seen).total_seconds() >= stale_s
        ]:
            self._tracked_activity.pop(key, None)
        for engine, runtime in self._engine_runtimes.items():
            # warmup_until 是 idle baseline 的一部分：到期后 deadline 仍应保持
            # 为 warmup_until + 5 秒，不能在这里清掉并让 baseline 回退到
            # load_done 造成提前回收。stop 成功时才清除。
            runtime.inflight = self.activity.active_count(engine)

        if self._state == "lease_lost" and self._lease is None:
            if (
                not self._cleanup_pending
                and self._lease_lost_retry_at is not None
                and now >= self._lease_lost_retry_at
            ):
                await self._retry_lease_lost_gpu(now)

        if self._state not in (
            "owner_mismatch",
            "lease_lost",
            "startup_incomplete",
            "takeover_pending",
            *BLOCKED_RELEASE_STATES,
        ):
            await self._sweep_engine_deadlines(now)
            await self._retry_engine_stops(now)

        self._refresh_domain_state()
        self._maybe_schedule_domain_release(now)
        return self.snapshot()

    async def _sweep_engine_deadlines(self, now: datetime) -> None:
        if self._state in (
            "owner_mismatch",
            "lease_lost",
            "error",
            *BLOCKED_RELEASE_STATES,
        ):
            return
        for engine, runtime in self._engine_runtimes.items():
            if runtime.stop_pending or not runtime.loaded:
                continue
            if runtime.waiters > 0 or self.activity.active_count(engine) > 0:
                continue
            if not self._idle_timer_allowed(engine):
                continue
            deadline = runtime.idle_deadline or self._compute_idle_deadline(
                engine, now
            )
            runtime.idle_deadline = deadline
            if now < deadline:
                self._schedule_idle_timer_if_idle(engine, now)
                continue
            runtime.generation += 1
            task = self._begin_engine_stop(
                engine,
                runtime.generation,
                force=False,
                reason="idle_sweep",
            )
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - stop 结果在 runtime 中
                pass

    async def _retry_engine_stops(self, now: datetime) -> None:
        for engine, runtime in list(self._engine_runtimes.items()):
            retry_at = runtime.stop_retry_at
            if retry_at is None or now < retry_at:
                continue
            if runtime.loaded:
                runtime.stop_retry_at = None
                continue
            # ensure/load/活动/已有 stop 进行时不得强制 stop：否则可能把刚
            # 启动的新引擎杀掉。跳过本轮，交给 ensure 重新对账或稍后重试。
            if (
                runtime.stop_pending
                or runtime.waiters > 0
                or self.activity.active_count(engine) > 0
                or (
                    runtime.load_task is not None
                    and not runtime.load_task.done()
                )
            ):
                runtime.stop_retry_at = None
                continue
            runtime.stop_retry_at = None
            # force=False：遵守 generation 与 stop 锁内二次校验。
            await self._stop_engine_now(
                engine, force=False, reason="stop_retry"
            )

    def _enter_owner_mismatch(self, detail: str = "owner_mismatch") -> None:
        """进入 owner_mismatch：拒绝新动作、取消回收重试、不 stop/release。"""

        self._state = "owner_mismatch"
        self._last_error = detail
        self._owner_verified = False
        self._cancel_release_retry()
        for engine in self._engine_runtimes:
            self._cancel_idle_timer(engine)
        self._persist_state()

    async def _verify_owner_or_mismatch(self) -> None:
        """运行期强制复核 owner；异常/非 dict/字段失配一律 fail-closed。"""

        if not (
            self.settings.takeover
            and self.settings.write_operations_available
        ):
            return
        if self._takeover_probe is None:
            self._enter_owner_mismatch("owner_probe_failed")
            raise OwnerMismatchError("owner 探针未配置")
        try:
            health = await self._takeover_probe()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 探针异常必须 fail-closed
            self._enter_owner_mismatch("owner_probe_failed")
            raise OwnerMismatchError("owner 探针失败") from None
        if not isinstance(health, dict):
            self._enter_owner_mismatch("owner_probe_failed")
            raise OwnerMismatchError("owner 探针响应非法")
        try:
            self._validate_owner_fields(health)
        except _OwnerFieldsMismatch as exc:
            self._enter_owner_mismatch("owner_mismatch")
            raise OwnerMismatchError(
                f"5562 owner 不匹配: {exc.reason}"
            ) from exc

    async def _maybe_owner_recheck(self, now: datetime) -> None:
        if not self.settings.takeover or not self.settings.write_operations_available:
            return
        if not self._startup_done:
            return
        if self._state in (
            "error",
            "lease_lost",
            "startup_incomplete",
            *BLOCKED_RELEASE_STATES,
        ):
            return
        if self._owner_recheck_at is not None and now < self._owner_recheck_at:
            return
        self._owner_recheck_at = now + timedelta(seconds=self._owner_recheck_s)
        was_mismatch = self._state == "owner_mismatch"
        try:
            await self._verify_owner_or_mismatch()
        except OwnerMismatchError:
            return
        if was_mismatch or self._state == "owner_mismatch":
            # 恢复前重新执行完整 takeover 校验（探针 + 三字段 + takeover.ok），
            # 只有真实成功才允许 owner_verified=True；否则保持 fail-closed。
            try:
                await self._check_takeover()
            except (_OwnerFieldsMismatch, _TakeoverRetry):
                self._enter_owner_mismatch("owner_mismatch")
                return
            # 恢复：按 lease/loaded 清理 state，重建每引擎 idle timer 并持久化。
            self._last_error = None
            if self._lease is None:
                self._state = "idle"
            else:
                self._state = "ready"
            self._refresh_domain_state()
            for engine in self._engine_runtimes:
                self._schedule_idle_timer_if_idle(engine, now)
            self._persist_state()
        elif self._last_error == "owner_probe_failed":
            self._last_error = None

    async def _retry_error_cleanup(self) -> None:
        """error 下 stop 失败后，每个 tick 继续尝试清理受管引擎。

        保留清理来源与原始稳定错误码：只有真正租约丢失（origin=lease_lost）
        且清理与 GPU 校验完成才允许回到 idle；release/startup 清理成功仍保持
        error。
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
            runtime = self._engine(engine)
            if runtime.loaded or _engine_has_running(
                states, engine, self._containers
            ):
                stopped = await self._stop_engine_now(
                    engine, force=True, reason="cleanup_retry"
                )
                if not stopped:
                    failures[engine] = ServiceError(
                        "stop failed", code="stop_failed"
                    )
        if failures:
            if origin == "lease_lost":
                self._last_error = "lease_lost_stop_failed"
            else:
                self._last_error = code
            self._persist_state()
            return

        self._clear_cleanup()
        if origin == "lease_lost" and self._lease is None:
            await self._finalize_lease_lost_cleanup()
        else:
            self._state = "error"
            self._last_error = code
        self._persist_state()

    async def _finalize_lease_lost_cleanup(self) -> None:
        now = self._now()
        for runtime in self._engine_runtimes.values():
            runtime.loaded = False
            if runtime.state in ("ready", "serving", "stopping"):
                runtime.state = "idle"
        try:
            gpu_free = await self._engines.gpu_free_ok()
        except Exception:  # noqa: BLE001 - GPU 不可用不得当空闲
            self._state = "lease_lost"
            self._last_error = "lease_lost_gpu_check_failed"
            self._lease_lost_retry_at = now + timedelta(
                seconds=self._lease_lost_backoff_s
            )
            self._lease_lost_backoff_s = min(
                self._lease_lost_backoff_s * 2, self._release_retry_max_s
            )
            return
        self._last_gpu_free = bool(gpu_free)
        if not gpu_free:
            self._state = "lease_lost"
            self._last_error = "lease_lost_gpu_busy"
            self._lease_lost_retry_at = now + timedelta(
                seconds=self._lease_lost_backoff_s
            )
            self._lease_lost_backoff_s = min(
                self._lease_lost_backoff_s * 2, self._release_retry_max_s
            )
            return
        self._lease_lost_retry_at = None
        self._lease_lost_backoff_s = self._release_retry_base_s
        if not self._startup_done:
            # 启动阶段租约显式丢失：清理完成后仍是 startup 未完成，不能
            # 直接当作健康 idle；由 startup backoff 重新对账。
            self._state = "startup_incomplete"
            self._schedule_startup_retry()
        else:
            self._state = "idle"
        self._last_error = "lease_lost"

    async def _retry_lease_lost_gpu(self, now: datetime) -> None:
        self._lease_lost_retry_at = None
        await self._finalize_lease_lost_cleanup()
        self._persist_state()

    def _can_idle_release(self, now: datetime) -> bool:
        return self._can_attempt_domain_release(now)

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
        except Exception:  # noqa: BLE001 - 不延长本地有效期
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
        if (
            self._state == "lease_lost"
            and self._lease is None
            and not self._cleanup_pending
        ):
            return
        was_error = self._state == "error"
        if not was_error:
            self._state = "lease_lost"
        self._last_error = (
            "lease_expired" if reason == "lease_expired" else "lease_lost"
        )
        self._lease = None
        # 显式丢失/过期：清除 startup stored lease 缓存，后续 persist 不再写
        # pending lease（state file 中的 lease 也随之清空）。
        self._startup_stored = None
        self._startup_pending_lease = None
        self._renew_at = None
        self._renew_failed = False
        self._lease_lost_retry_at = None
        for engine in self._engine_runtimes:
            self._cancel_idle_timer(engine)
            self._engine(engine).warmup_until = None
        for runtime in self._engine_runtimes.values():
            task = runtime.load_task
            if task is not None and not task.done():
                task.cancel()

        if not self.settings.write_operations_available:
            for runtime in self._engine_runtimes.values():
                runtime.loaded = False
                runtime.state = "idle"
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
            runtime = self._engine(engine)
            if not (
                reconcile_failed
                or runtime.loaded
                or _engine_has_running(states, engine, self._containers)
            ):
                runtime.loaded = False
                if runtime.state in ("ready", "serving", "stopping"):
                    runtime.state = "idle"
                continue
            stopped = await self._stop_engine_now(
                engine, force=True, reason="lease_lost"
            )
            if not stopped:
                failures[engine] = ServiceError(
                    "stop failed", code="stop_failed"
                )

        if failures or reconcile_failed:
            # 租约已丢失且清理未完成：fail-closed 的 lease_lost，而不是会触发
            # watchdog 全域停止的普通 error。
            self._state = "lease_lost"
            if reconcile_failed:
                self._last_error = "lease_lost_reconcile_failed"
            else:
                self._last_error = "lease_lost_stop_failed"
            self._mark_cleanup_pending("lease_lost", self._last_error)
            self._persist_state()
            return
        # 真正丢失且清理完成：只有 GPU 也达标才允许回到 idle 重新 acquire。
        self._clear_cleanup()
        await self._finalize_lease_lost_cleanup()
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
        completed = False
        try:
            now = self._now()
            # 必须在任何 takeover 探针/persist 之前读取并缓存 stored lease：
            # startup pending 期间的原子覆盖写依赖该缓存继续写 lease，否则下一
            # 轮会把“暂时无法确认”误判为 unleased 并停掉运行中的引擎。
            if self._startup_stored is None and self._state_store is not None:
                loaded = self._state_store.load()
                if getattr(self._state_store, "read_failed", False):
                    # 读取失败不等于“没有 stored lease”：不得继续 unleased
                    # 清理，也不得用空内存状态原子覆盖原文件。owner 未验证，
                    # 保持 takeover_pending 并退避重试，watchdog 不动作。
                    self._startup_store_unreadable = True
                    self._owner_verified = False
                    self._state = "takeover_pending"
                    self._last_error = "state_store_error"
                    self._schedule_startup_retry()
                    raise TakeoverPendingError("状态文件不可读，启动对账重试")
                # 成功读取（即使丢弃了非法字段）即解除“禁止写盘”保护。
                self._startup_store_unreadable = False
                self._startup_stored = loaded
                if self._state_store.last_error:
                    self._last_error = self._state_store.last_error
            stored = self._startup_stored or {}
            self._startup_pending_lease = self._stored_lease(stored, now)

            if self.settings.takeover:
                try:
                    await self._check_takeover()
                except _OwnerFieldsMismatch as exc:
                    self._owner_verified = False
                    self._state = "owner_mismatch"
                    self._last_error = f"takeover_refused: {exc.reason}"
                    self._schedule_startup_retry()
                    self._persist_state()
                    raise OwnerMismatchError(
                        f"拒绝 TAKEOVER: {exc.reason}"
                    ) from exc
                except _TakeoverRetry as exc:
                    # owner 尚未验证：阻断 ensure/touch/release，但 watchdog
                    # 必须因为 owner_verified=False 而不执行任何破坏性动作。
                    self._owner_verified = False
                    self._state = "takeover_pending"
                    self._last_error = f"takeover_refused: {exc.reason}"
                    self._schedule_startup_retry()
                    self._persist_state()
                    raise TakeoverPendingError(
                        f"启动对账重试: {exc.reason}"
                    ) from exc

            now = self._now()
            self._recovery_until = now + timedelta(
                seconds=self.settings.recovery_grace_s
            )
            adopted = False
            stored_lease = self._startup_pending_lease
            if stored_lease is not None and self.settings.write_operations_available:
                try:
                    renewed = await self._lease_client.renew(stored_lease)
                except LeaseError as exc:
                    if _is_explicit_lost(exc):
                        # explicit lost：清内存租约并走受控 lose/cleanup，
                        # 不得把旧租约直接当作健康 unleased 完成。
                        await self._lose_lease("lease_lost")
                        if self._state == "idle":
                            self._state = "startup_incomplete"
                            self._last_error = "lease_lost"
                            self._schedule_startup_retry()
                        self._persist_state()
                        return self.snapshot()
                    # 网络/暂时失败：保留存储租约，不 stop 未持租约引擎，
                    # startup 保持未完成并按 backoff 重试。persist 会继续写
                    # _startup_pending_lease，磁盘 lease 不得被抹掉。
                    self._state = "startup_incomplete"
                    self._last_error = "stored_lease_renew_failed"
                    self._schedule_startup_retry()
                    self._persist_state()
                    return self.snapshot()
                else:
                    self._adopt_lease(renewed)
                    adopted = True

            if adopted:
                try:
                    states = await self._read_states()
                except Exception:  # noqa: BLE001 - 无法确认引擎状态
                    # adopted 分支的 docker.ps 瞬时失败同样按 startup backoff
                    # 重试；不得进入永久 error，也不置 startup_done。
                    self._state = "startup_incomplete"
                    self._last_error = "reconcile_failed"
                    self._schedule_startup_retry()
                    self._persist_state()
                    return self.snapshot()
                for engine, runtime in self._engine_runtimes.items():
                    runtime.loaded = False
                    runtime.state = "idle"
                    if not _engine_has_running(
                        states, engine, self._containers
                    ):
                        continue
                    try:
                        healthy = await self._engines.health(engine)
                    except Exception:  # noqa: BLE001 - 健康不可用不得当 ready
                        healthy = False
                    if healthy:
                        runtime.loaded = True
                        runtime.state = "ready"
                        runtime.load_done = now
                self._state = (
                    "ready"
                    if any(
                        runtime.loaded
                        for runtime in self._engine_runtimes.values()
                    )
                    else "idle"
                )
            else:
                ok = await self._startup_stop_unleased()
                if not ok:
                    self._schedule_startup_retry()
                    self._persist_state()
                    return self.snapshot()

            self._startup_retry_at = None
            self._startup_backoff_s = self._startup_retry_base_s
            self._last_error = None
            self._owner_recheck_at = self._now() + timedelta(
                seconds=self._owner_recheck_s
            )
            completed = True
            # startup 完成后不再保留 pending stored lease：adopted 由内存
            # lease 接管，unleased 则明确不写 lease。
            self._startup_stored = None
            self._startup_pending_lease = None
            for engine in self._engine_runtimes:
                self._schedule_idle_timer_if_idle(engine, self._now())
            self._persist_state()
            return self.snapshot()
        except asyncio.CancelledError:
            # 取消不是一次完成的对账；不得置 startup_done，后续 ensure 可重试。
            cancelled = True
            raise
        finally:
            if not cancelled and completed:
                self._startup_done = True
                self._startup_stored = None
                self._startup_pending_lease = None
            self._recovery_guard.release()

    def _schedule_startup_retry(self) -> None:
        now = self._now()
        self._startup_retry_at = now + timedelta(
            seconds=self._startup_backoff_s
        )
        self._startup_backoff_s = min(
            self._startup_backoff_s * 2, self._startup_retry_max_s
        )

    async def _startup_stop_unleased(self) -> bool:
        """启动对账：停止未持租约的受管引擎。

        Returns ``True`` 表示对账完成；``False`` 表示 GPU/启动对账暂不可用，
        需要退避重试（不得变成永久 error，也不能让 watchdog 全域 stop）。
        """

        try:
            states = await self._read_states()
        except Exception:  # noqa: BLE001 - docker.ps 瞬时失败按 startup backoff 重试
            self._last_error = "reconcile_failed"
            for runtime in self._engine_runtimes.values():
                runtime.loaded = False
            self._state = "startup_incomplete"
            return False

        for engine, runtime in self._engine_runtimes.items():
            runtime.loaded = _engine_has_running(
                states, engine, self._containers
            )
            runtime.state = "ready" if runtime.loaded else "idle"
        if not (self.settings.takeover and self.settings.write_operations_available):
            self._state = "idle"
            return True

        failures: dict[str, Exception] = {}
        for engine in reversed(ENGINE_ORDER):
            if _engine_has_running(states, engine, self._containers):
                stopped = await self._stop_engine_now(
                    engine, force=True, reason="startup"
                )
                if not stopped:
                    failures[engine] = ServiceError(
                        "stop failed", code="stop_failed"
                    )
        if failures:
            # stop 瞬时失败只记录引擎级 degraded，并按 startup backoff 重试；
            # 不进入会触发 watchdog 全域停止的 error，也不置 startup_done。
            self._state = "startup_incomplete"
            self._last_error = "startup_stop_failed"
            return False
        self._clear_cleanup()
        try:
            gpu_free = await self._engines.gpu_free_ok()
        except Exception:  # noqa: BLE001 - GPU 不可用不得当空闲
            self._state = "startup_incomplete"
            self._last_error = "startup_gpu_check_failed"
            return False
        self._last_gpu_free = bool(gpu_free)
        if not gpu_free:
            self._state = "startup_incomplete"
            self._last_error = "startup_gpu_busy"
            return False
        for runtime in self._engine_runtimes.values():
            runtime.loaded = False
            runtime.state = "idle"
        self._state = "idle"
        return True

    async def _check_takeover(self) -> None:
        # 只有本函数真实成功才允许 owner_verified=True；任何失败/异常先置 False。
        self._owner_verified = False
        if self._takeover_probe is None:
            raise _TakeoverRetry("probe_not_configured")
        try:
            health = await self._takeover_probe()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 瞬时失败退避重试，不永久锁死
            raise _TakeoverRetry("probe_failed") from None
        if not isinstance(health, dict):
            raise _TakeoverRetry("probe_invalid")
        self._validate_owner_fields(health)
        try:
            ok_file = self._takeover_ok_path.is_file()
        except OSError:
            ok_file = False
        if not ok_file:
            raise _TakeoverRetry("takeover_ok_missing")
        self._owner_verified = True

    @staticmethod
    def _validate_owner_fields(health: dict) -> None:
        if health.get("lifecycle_owner") != "paddleocr-controller":
            raise _OwnerFieldsMismatch("lifecycle_owner")
        if health.get("lease_management") is not False:
            raise _OwnerFieldsMismatch("lease_management")
        if health.get("container_management") is not False:
            raise _OwnerFieldsMismatch("container_management")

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
        if expires_at > MAX_EXPIRES_AT:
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
        if (
            self._startup_store_unreadable
            and not self._startup_done
            and self._lease is None
        ):
            # 原文件不可读且尚无可靠 lease 真相：任何 save 都会把“未知”
            # 原子覆盖成“无租约”，导致修复后重读误走 unleased 清理。
            # 直接返回，不调用 StateStore.save，不改变原文件任何字节。
            return
        payload = {
            "state": self._state,
            "updated_at": self._now().isoformat(),
            "engines": sorted(
                engine
                for engine, runtime in self._engine_runtimes.items()
                if runtime.loaded
            ),
        }
        if self._lease is not None:
            lease = self._lease
        elif not self._startup_done:
            # startup pending 且未 explicit lost：继续持久化读取到的 stored
            # lease，避免原子覆盖写把磁盘 lease 抹掉后误判 unleased。
            lease = self._startup_pending_lease
        else:
            lease = None
        if lease is not None:
            payload.update(
                {
                    "lease_id": lease.lease_id,
                    "epoch": lease.epoch,
                    "expires_at": lease.expires_at,
                    "domain": self.settings.domain,
                    "server_id": lease.server_id,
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
        self._closing = True
        tasks: list[asyncio.Task] = []
        for runtime in self._engine_runtimes.values():
            if runtime.idle_timer is not None and not runtime.idle_timer.done():
                tasks.append(runtime.idle_timer)
            if runtime.stop_task is not None and not runtime.stop_task.done():
                tasks.append(runtime.stop_task)
            if runtime.load_task is not None and not runtime.load_task.done():
                tasks.append(runtime.load_task)
        for task in (
            self._acquire_task,
            self._startup_task,
            self._release_retry_task,
            *tasks,
            *(op.task for op in self._operations.values() if op.task is not None),
        ):
            if task is not None and not task.done():
                tasks.append(task)
        unique = list(dict.fromkeys(tasks))
        for task in unique:
            task.cancel()
        if unique:
            await asyncio.gather(*unique, return_exceptions=True)
        for runtime in self._engine_runtimes.values():
            runtime.idle_timer = None
            runtime.stop_task = None
            runtime.load_task = None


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
