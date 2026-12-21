"""多卡按需控制器核心。

每张物理卡一个独立域级单卡租约（``group_id = grp-<sha256>``，与中心
0.40.x PA 域级算法一致），每卡最多 1 个 VL + 1 个 v6 实例，可共卡；
按需加载、整卡空闲回收：两引擎都空闲满 ``idle_grace_s`` 后先停 v6 再逆序
停 VL 容器，只有全部实例停止且 GPU 显存达标后才释放该卡租约。

支持中心 PA placement adopt（``POST /api/cluster/lease/adopt``）并上报模型级
心跳；placement 流量绝不回退 acquire(default)。
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import math
import re
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from controller import __version__ as CONTROLLER_VERSION
from controller.card_cleanup import CardCleaner, CardCleanupError
from controller.center_config import (
    AllowedConfig,
    lease_shape_for_gpus,
    make_group_id,
    placement_group_id,
)
from controller.lease import (
    LeaseConflict,
    LeaseError,
    LeaseInfo,
    LeaseProtocolError,
    LeaseWaitTimeout,
)
from controller.multicard_config import CardSpecs
from controller.service import (
    DEFAULT_MAX_ACTIVITY_ENTRIES,
    ActivityLimitError,
    EngineLoadTimeoutError,
    EngineNotLoadedError,
    LeaseWaitTimeoutError,
    ServiceDisabledError,
    ServiceError,
    WriteUnavailableError,
)

LOGGER = logging.getLogger("paddleocr.controller.multicard")
ENGINE_ORDER = ("vl", "v6")
ALLOWED_TOUCH_PHASES = frozenset({"start", "heartbeat", "end"})
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
LOST_HTTP_STATUSES = frozenset({401, 403, 404, 409, 410})
RUNNING_STATES = frozenset({"running", "restarting"})
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
POLL_INTERVAL_S = 0.02
HEALTH_POLL_INTERVAL_S = 1.0
PLACEMENT_ID_RE = re.compile(r"plc_[A-Za-z0-9._:-]{1,127}")
IDLE_STOP_ENGINE_ORDER = ("v6", "vl")
RUNNING_OR_PAUSED_STATES = frozenset({"running", "restarting", "paused"})
HEALTH_HTTP_TIMEOUT_S = 5.0
DOCKER_CMD_TIMEOUT_S = 60.0
MAX_ERROR_LEN = 200
MAX_BACKOFF_S = 60.0
WARM_GPU_POLL_INTERVAL_S = 0.2
SCOPED_RELEASE_MAX_WAIT_S = 8.0
# tick warm 卡健康 URL 复核间隔/单 URL 超时（并发探测，避免拖住 tick）。
WARM_HEALTH_CHECK_INTERVAL_S = 5.0
WARM_HEALTH_CHECK_TIMEOUT_S = 0.5


class NoAllowedGpuError(ServiceError):
    code = "no_allowed_gpu"


class CapacityWaitTimeoutError(ServiceError):
    code = "capacity_timeout"


class ContainerBackendError(ServiceError):
    code = "container_backend_error"


class StartupFailedError(ServiceError):
    code = "startup_failed"


class PlacementError(ServiceError):
    """placement 路径错误；入口层按 ``http_status``/``code`` 映射脱敏响应。"""

    code = "placement_unavailable"
    http_status = 503


class PlacementRejectedError(PlacementError):
    code = "placement_rejected"
    http_status = 400


class PlacementNotAdmittedError(PlacementError):
    """adopt 前失败/拒绝或中心明确拒绝：入口层返回严格 not_admitted。

    ``executed`` 恒为 False（节点尚未 adopt/执行），``retryable`` 对应
    ``X-Aster-Not-Admitted-Retryable``。中心网络超时/断连不得使用此异常。
    """

    code = "not_admitted"
    http_status = 400

    def __init__(
        self,
        message: str = "not_admitted",
        *,
        http_status: int = 400,
        retryable: bool = False,
        placement_id: str = "",
    ) -> None:
        self.http_status = int(http_status)
        self.retryable = bool(retryable)
        self.placement_id = str(placement_id or "")
        self.executed = False
        super().__init__(message, code="not_admitted")


class PlacementConflictError(PlacementError):
    code = "placement_conflict"
    http_status = 409


class PlacementUnavailableError(PlacementError):
    code = "placement_unavailable"
    http_status = 503


class PlacementTimeoutError(PlacementError):
    code = "placement_timeout"
    http_status = 504


class PlacementAdoptError(PlacementError):
    """中心 adopt 失败；保留稳定 code/status，不携带中心正文或令牌。"""

    code = "placement_unavailable"
    http_status = 503


class ScopedReleaseBusyError(ServiceError):
    """scoped /release 目标卡仍被工作占用；不修改任何卡。"""

    error = "busy"
    code = "active"
    http_status = 409

    def __init__(self, message: str = "release_busy") -> None:
        super().__init__(message, code="active")


class ScopedReleaseInProgressError(ServiceError):
    """目标卡正在 release/evict 中。"""

    error = "release_conflict"
    code = "release_in_progress"
    http_status = 409

    def __init__(self, message: str = "release_in_progress") -> None:
        super().__init__(message, code="release_in_progress")


class ScopedReleaseFailedError(ServiceError):
    """scoped /release 停止容器或显存核验失败。"""

    error = "release_failed"
    code = "cleanup_failed"
    http_status = 503

    def __init__(self, message: str = "cleanup_failed") -> None:
        super().__init__(message, code="cleanup_failed")


class _StopCancelled(Exception):
    """停止循环被取消；``remaining`` 为尚未确认停止的容器（按停止顺序）。"""

    def __init__(self, remaining: tuple[str, ...]) -> None:
        self.remaining = remaining
        super().__init__("stop cancelled")


@runtime_checkable
class ContainerBackend(Protocol):
    """受管容器启停与状态查询抽象。"""

    async def start(self, name: str) -> None: ...

    async def stop(self, name: str) -> None: ...

    async def list_states(self) -> dict[str, str]: ...


class AgentContainerBackend:
    """通过 71 Agent 白名单 ``docker.start/stop/ps`` 操作容器。"""

    def __init__(self, agent) -> None:
        self._agent = agent

    async def start(self, name: str) -> None:
        await self._agent.docker_action("start", name)

    async def stop(self, name: str) -> None:
        await self._agent.docker_action("stop", name)

    async def list_states(self) -> dict[str, str]:
        states = await self._agent.container_states()
        if not isinstance(states, dict):
            raise ContainerBackendError("docker.ps 状态不是映射")
        return {str(name): str(state) for name, state in states.items()}


class DockerCliBackend:
    """直接调用 docker CLI；用于 Agent manifest 不含每卡容器的场景。"""

    def __init__(
        self,
        docker_bin: str = "docker",
        *,
        timeout: float = DOCKER_CMD_TIMEOUT_S,
    ) -> None:
        if not isinstance(docker_bin, str) or not docker_bin.strip():
            raise ValueError("docker_bin 必须是非空字符串")
        self._docker_bin = docker_bin
        self._timeout = timeout

    def _validate_name(self, name: str) -> None:
        if not isinstance(name, str) or not CONTAINER_NAME_RE.match(name):
            raise ContainerBackendError("容器名不合法")

    async def _run(self, action: str, *args: str) -> str:
        try:
            proc = await asyncio.create_subprocess_exec(
                self._docker_bin,
                action,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            raise ContainerBackendError(
                f"无法启动 docker CLI: {type(exc).__name__}"
            ) from exc
        try:
            stdout, _stderr = await asyncio.wait_for(
                proc.communicate(), timeout=self._timeout
            )
        except asyncio.TimeoutError as exc:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            try:
                await proc.wait()
            except Exception:  # noqa: BLE001
                pass
            raise ContainerBackendError(f"docker {action} 超时") from exc
        if proc.returncode != 0:
            raise ContainerBackendError(
                f"docker {action} 失败 (rc={proc.returncode})"
            )
        return stdout.decode("utf-8", errors="replace")

    async def start(self, name: str) -> None:
        self._validate_name(name)
        await self._run("start", name)

    async def stop(self, name: str) -> None:
        self._validate_name(name)
        await self._run("stop", name)

    async def list_states(self) -> dict[str, str]:
        out = await self._run(
            "ps", "-a", "--format", "{{.Names}}\t{{.State}}"
        )
        states: dict[str, str] = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) < 2:
                continue
            name = parts[0].strip()
            state = parts[1].strip()
            if name:
                states[name] = state
        return states


def _sanitize(message: object) -> str:
    text = str(message) if message is not None else ""
    text = " ".join(text.split())
    if not text:
        return "error"
    return text[:MAX_ERROR_LEN]


def _iso_from_epoch(value: float | None) -> str | None:
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat()
    except (OverflowError, OSError, ValueError):
        return None


@dataclass
class EngineSlot:
    """单张卡单个引擎的实例槽位。"""

    engine: str
    gpu: int
    state: str = "stopped"
    healthy: bool = False
    active_rids: set[str] = field(default_factory=set)
    proxy_active: int = 0
    # placement 路径的转发占用与等待队列（不与 ensure/代理预约混用）。
    placement_active: set[str] = field(default_factory=set)
    pending_placements: dict[str, float] = field(default_factory=dict)
    proxy_rids: set[str] = field(default_factory=set)
    # 实例代次：租约丢失/清理/重新加载时递增，代理释放需匹配代次。
    proxy_epoch: int = 0
    last_activity: float | None = None
    load_done: float | None = None
    load_task: asyncio.Task | None = field(default=None, repr=False)
    last_error: str | None = None
    retry_at: float | None = None
    stop_backoff_s: float | None = None
    pending_stop: tuple[str, ...] = ()
    managed_without_lease: bool = False

    @property
    def loaded(self) -> bool:
        return self.state == "ready"

    @property
    def active(self) -> int:
        # ensure 登记的 active_rids 与代理转发期间的 proxy_active 对应同一批
        # 请求的预约/转发阶段，容量按两者较大值计算，避免同一请求重复计数；
        # placement_active 是独立的已获容量转发请求，需累加。
        return (
            max(len(self.active_rids), self.proxy_active)
            + len(self.placement_active)
        )

    def summary(self) -> dict:
        return {
            "state": self.state,
            "loaded": self.loaded,
            "healthy": bool(self.healthy),
            "active": self.active,
            "active_requests": len(self.active_rids),
            "proxy_active": self.proxy_active,
            "placement_active": len(self.placement_active),
            "pending_placements": len(self.pending_placements),
            "last_error": self.last_error,
        }


@dataclass(frozen=True)
class ProxySelection:
    """代理选中实例：``epoch`` 绑定槽位代次，供释放时校验匹配。"""

    engine: str
    gpu: int
    epoch: int
    slot: "EngineSlot" = field(repr=False, compare=False)
    request_id: str | None = None

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.slot, name)


@dataclass
class PlacementReservation:
    """placement 请求在某卡槽位取得的转发占用；释放需匹配代次与 token。"""

    engine: str
    gpu: int
    epoch: int
    token: str
    lease_id: str
    lease_epoch: int


@dataclass
class ResidualLease:
    """待释放残余租约的持久内存重试记录（不随卡状态丢失）。"""

    lease: LeaseInfo
    reason: str
    card_gpu: int | None = None
    retry_at: float | None = None
    backoff_s: float | None = None
    attempts: int = 0


@dataclass
class CardState:
    gpu: int
    group_id: str
    vl: EngineSlot
    v6: EngineSlot
    lease: LeaseInfo | None = None
    lease_state: str = "idle"
    lease_error: str | None = None
    renew_at: float | None = None
    renew_retry_at: float | None = None
    release_retry_at: float | None = None
    release_backoff_s: float | None = None
    acquire_task: asyncio.Task | None = field(default=None, repr=False)
    acquire_backoff_s: float | None = None
    acquire_retry_at: float | None = None
    last_error: str | None = None
    generation: int = 0
    # 确保等待者登记到卡：engine -> {waiter_key: since}，用于空闲/释放判定与心跳 queue。
    pending_ensure: dict[str, dict[object, float]] = field(default_factory=dict)
    # 已进入 adopt RTT、尚未绑定/登记的 in-flight placement 请求数（阻止空闲停止/退租）。
    adopting_inflight: int = 0
    # 中心 heartbeat yield_leases 让路状态（针对本卡 group/gpu；停止新任务/新 adopt，不打断在途）。
    yielded: bool = False
    yield_info: dict | None = None
    yield_lease_id: str | None = None
    yield_epoch: int | None = None
    yield_to: str | None = None
    yield_reason: str | None = None
    # yield 前已登记的 ensure waiter_key：yield 后仍允许在已加载/释放容量的该卡完成接单。
    yield_preserved_waiters: set[object] = field(default_factory=set)
    # 热退租状态：租约已释放但容器仍在运行（无 lease，slots 保持 ready）。
    warm: bool = False
    # 正在停止 warm 容器/核验显存（阻止 adopt/ensure/并发 release）。
    warm_evicting: bool = False
    # scoped /release 已停容器但 GPU 显存尚未通过核验（失败后保留，重试必须复核）。
    warm_memory_pending: bool = False
    # 下一次 tick 复核 warm 卡健康 URL 的时间（首次为 None，立即复核）。
    warm_health_next_at: float | None = None

    def slot(self, engine: str) -> EngineSlot:
        if engine == "vl":
            return self.vl
        if engine == "v6":
            return self.v6
        raise ValueError(f"未知引擎: {engine}")


class MultiCardService:
    """70 多卡按需模式控制器服务。

    有效写闸门 = ``settings.write_operations_available``（ENABLED=1、
    DRY_RUN=0、TAKEOVER=1 且配置控制 token 文件）且 ``takeover_ok_path``
    （生产为 ``PADDLEOCR_CTRL_TAKEOVER_OK_FILE``）存在；70 不依赖 5562
    owner probe。启动对账失败会进入 degraded 并关闭写闸门。
    """

    # 多卡 ensure 只支持单引擎 vl/v6；api 层对 both 返回 400。
    supports_engine_both = False

    def __init__(
        self,
        settings,
        card_specs: CardSpecs,
        lease_client,
        agent,
        backend: ContainerBackend,
        center_config,
        *,
        clock=None,
        sleep=None,
        http_get=None,
        max_activity_entries: int = DEFAULT_MAX_ACTIVITY_ENTRIES,
        takeover_ok_path: str | Path | None = None,
        card_cleaner: CardCleaner | None = None,
    ) -> None:
        if (
            not isinstance(max_activity_entries, int)
            or isinstance(max_activity_entries, bool)
            or max_activity_entries <= 0
        ):
            raise ValueError("max_activity_entries 必须是正整数")
        self.settings = settings
        self.card_specs = card_specs
        self._lease_client = lease_client
        self._agent = agent
        self._backend = backend
        self._center_config = center_config
        self._clock = clock if clock is not None else time.time
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._http_get = http_get
        self._http_client: httpx.AsyncClient | None = None
        self._owns_http = http_get is None
        self._takeover_ok_path = (
            Path(takeover_ok_path)
            if takeover_ok_path is not None
            else None
        )
        self._card_cleaner = (
            card_cleaner
            if card_cleaner is not None
            else CardCleaner("", None)
        )
        self._startup_failed = False

        self._cards: dict[int, CardState] = {
            gpu: CardState(
                gpu=gpu,
                group_id=make_group_id(settings.domain, [gpu]),
                vl=EngineSlot("vl", gpu),
                v6=EngineSlot("v6", gpu),
            )
            for gpu in sorted(card_specs.cards)
        }
        self._adopt_locks: dict[int, asyncio.Lock] = {
            gpu: asyncio.Lock() for gpu in self._cards
        }
        self._waiters = {engine: 0 for engine in ENGINE_ORDER}
        self._waiter_since: dict[str, list[float]] = {
            engine: [] for engine in ENGINE_ORDER
        }
        self._request_slots: dict[tuple[str, str], int] = {}
        self._request_seen: dict[tuple[str, str], float] = {}
        self._max_activity_entries = max_activity_entries
        self._allowed = AllowedConfig()
        self._config_last_attempt: float | None = None
        self._config_error: str | None = None
        self._state = "idle" if settings.enabled else "disabled"
        self._last_error: str | None = None
        self._last_gpu_free: bool | None = None
        self._lock = asyncio.Lock()
        self._tick_lock = asyncio.Lock()
        self._closed = False
        self._heartbeat_error: str | None = None
        self._heartbeat_ok_at: float | None = None
        self._yield_error: str | None = None
        self._residual_leases: dict[tuple[str, int], ResidualLease] = {}
        self._adopts_idle = asyncio.Event()
        self._adopts_idle.set()

    # ------------------------------------------------------------- utilities
    def _now(self) -> float:
        return float(self._clock())

    def _engine_spec(self, gpu: int, engine: str):
        card_spec = self.card_specs.cards[gpu]
        return card_spec.vl if engine == "vl" else card_spec.v6

    def _write_allowed(self) -> bool:
        """有效写闸门：settings 写权限 + 启动对账成功 + takeover.ok 存在。"""

        if self._startup_failed:
            return False
        if not self.settings.write_operations_available:
            return False
        if self._takeover_ok_path is None:
            return True
        try:
            return self._takeover_ok_path.is_file()
        except OSError:
            return False

    def _require_write(self) -> None:
        if self._closed:
            raise ServiceDisabledError("控制器已关闭")
        if not self.settings.enabled:
            raise ServiceDisabledError("控制器未启用")
        if not self._write_allowed():
            raise WriteUnavailableError("写操作不可用")

    def _allowed_gpus(self, engine: str) -> tuple[int, ...]:
        raw = (
            self._allowed.vl_gpus
            if engine == "vl"
            else self._allowed.v6_gpus
        )
        return tuple(
            sorted(
                {
                    gpu
                    for gpu in raw
                    if isinstance(gpu, int)
                    and not isinstance(gpu, bool)
                    and gpu >= 0
                    and gpu in self._cards
                }
            )
        )

    def _compute_renew_at(self, lease: LeaseInfo) -> float:
        margin = self.settings.lease_ttl_s * (
            1 - self.settings.renew_at_ratio
        )
        return float(lease.expires_at) - margin

    def _lease_identity_matches(
        self, card: CardState, lease_id: str, lease_epoch: int
    ) -> bool:
        lease = card.lease
        return (
            lease is not None
            and lease.lease_id == lease_id
            and lease.epoch == lease_epoch
        )

    def _card_pending_work_ignoring_adopting_locked(
        self, card: CardState
    ) -> bool:
        if any(
            card.pending_ensure.get(engine)
            for engine in ENGINE_ORDER
        ):
            return True
        for engine in ENGINE_ORDER:
            if card.slot(engine).pending_placements:
                return True
        return False

    def _card_pending_work_locked(self, card: CardState) -> bool:
        if int(card.adopting_inflight) > 0:
            return True
        return self._card_pending_work_ignoring_adopting_locked(card)

    def _card_accepting_new_work_locked(
        self, card: CardState, *, allow_yielded: bool = False
    ) -> bool:
        """卡当前可接新工作（租约 held 且未在停止/退租/退避/让路中）。"""

        if self._closed or not self.settings.enabled:
            return False
        if not self._write_allowed():
            return False
        if card.yielded and not allow_yielded:
            return False
        if card.lease is None or card.lease_state != "held":
            return False
        if card.release_retry_at is not None:
            return False
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state in ("stopping", "stop_failed", "failed"):
                return False
        return True

    def _slot_has_activity_locked(self, slot: EngineSlot) -> bool:
        return bool(
            slot.active != 0
            or slot.active_rids
            or slot.proxy_active != 0
            or slot.placement_active
            or slot.pending_placements
            or (
                slot.load_task is not None
                and not slot.load_task.done()
            )
        )

    def _card_idle_for_stop_locked(self, card: CardState) -> bool:
        """整卡两槽均无活动/等待/加载/错误且租约 held 或正在卡级停止。"""

        if card.lease is None:
            return False
        if card.lease_state not in ("held", "stopping"):
            return False
        if card.release_retry_at is not None:
            return False
        if self._card_pending_work_locked(card):
            return False
        allowed_states = (
            ("ready", "stopped", "stop_failed", "failed")
            if card.lease_state == "stopping"
            else ("ready", "stopped")
        )
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state not in allowed_states:
                return False
            if self._slot_has_activity_locked(slot):
                return False
        return True

    def _card_idle_for_warm_release_locked(self, card: CardState) -> bool:
        """热退租整卡空闲判定：无活动/等待/加载且至少一个 ready 槽。"""

        if card.lease is None or card.lease_state != "held":
            return False
        if card.warm_evicting:
            return False
        if self._card_pending_work_locked(card):
            return False
        if (
            card.acquire_task is not None
            and not card.acquire_task.done()
        ):
            return False
        loaded = False
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state not in ("ready", "stopped"):
                return False
            if slot.pending_stop:
                return False
            if self._slot_has_activity_locked(slot):
                return False
            if slot.state == "ready":
                loaded = True
        return loaded

    def _bind_adopted_lease_locked(
        self, card: CardState, lease: LeaseInfo, *, warm_reused: bool = False
    ) -> None:
        """绑定 adopt 租约；热复用保留 slots ready 且不清容器，冷路径同样清理热标记。"""

        card.lease = lease
        card.lease_state = "held"
        card.warm = False
        card.warm_evicting = False
        card.warm_memory_pending = False
        card.warm_health_next_at = None
        card.lease_error = None
        card.last_error = None
        card.renew_at = self._compute_renew_at(lease)
        card.renew_retry_at = None
        card.release_retry_at = None
        card.release_backoff_s = float(
            self.settings.release_retry_base_s
        )
        card.acquire_task = None
        card.acquire_backoff_s = None
        card.acquire_retry_at = None
        if not warm_reused:
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if slot.state == "stopped":
                    slot.healthy = False
                    slot.load_done = None
        self._update_state_locked()

    def _release_preconditions_locked(self, card: CardState) -> bool:
        if self._card_pending_work_locked(card):
            return False
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state != "stopped":
                return False
            if (
                slot.load_task is not None
                and not slot.load_task.done()
            ):
                return False
            if (
                slot.active != 0
                or slot.active_rids
                or slot.proxy_active != 0
                or slot.placement_active
                or slot.pending_placements
            ):
                return False
        return True

    def _update_state_locked(self) -> None:
        if not self.settings.enabled:
            self._state = "disabled"
            return
        if self._startup_failed:
            self._state = "degraded"
            return
        # 任一卡租约 error 必须使整体 degraded，不能被其他卡 ready/loading 覆盖。
        if any(
            card.lease_state == "error"
            for card in self._cards.values()
        ):
            self._state = "degraded"
            return
        slots = [
            card.slot(engine)
            for card in self._cards.values()
            for engine in ENGINE_ORDER
        ]
        if any(slot.state == "ready" for slot in slots):
            self._state = "ready"
            return
        pending = any(
            slot.state in ("waiting_lease", "loading", "stopping")
            for slot in slots
        ) or any(
            card.lease_state in (
                "acquiring",
                "adopting",
                "releasing",
                "stopping",
            )
            for card in self._cards.values()
        )
        if pending:
            self._state = "loading"
            return
        if any(
            slot.state in ("stop_failed", "failed") for slot in slots
        ):
            self._state = "degraded"
            return
        self._state = "idle"

    def _engine_active_count_locked(self, engine: str) -> int:
        return sum(
            len(card.slot(engine).active_rids)
            for card in self._cards.values()
        )

    def _engine_active_allowed_locked(
        self, engine: str, allowed: tuple[int, ...]
    ) -> int:
        allowed_set = set(allowed)
        return sum(
            card.slot(engine).active
            for card in self._cards.values()
            if card.gpu in allowed_set
        )

    def _engine_inflight_locked(self, engine: str) -> int:
        return sum(
            card.slot(engine).active for card in self._cards.values()
        )

    def _has_pending_engine_locked(self, engine: str) -> bool:
        for card in self._cards.values():
            slot = card.slot(engine)
            if slot.state in ("waiting_lease", "loading"):
                return True
        return False

    def _find_ready_capacity_slot_locked(
        self,
        engine: str,
        request_id: str,
        waiter_key: object | None = None,
    ) -> EngineSlot | None:
        key = (engine, request_id)
        existing_gpu = self._request_slots.get(key)
        if existing_gpu is not None:
            card = self._cards.get(existing_gpu)
            if card is not None:
                slot = card.slot(engine)
                if (
                    slot.state == "ready"
                    and self._card_accepting_new_work_locked(
                        card, allow_yielded=True
                    )
                ):
                    return slot
            self._request_slots.pop(key, None)
            self._request_seen.pop(key, None)

        capacity = self.settings.instance_capacity
        allowed = set(self._allowed_gpus(engine))
        candidates: list[tuple[int, int, EngineSlot]] = []
        for card in self._cards.values():
            if card.gpu not in allowed:
                continue
            yield_eligible = (
                waiter_key is not None
                and waiter_key in card.yield_preserved_waiters
            )
            if not self._card_accepting_new_work_locked(
                card, allow_yielded=yield_eligible
            ):
                continue
            slot = card.slot(engine)
            if slot.state != "ready":
                continue
            if slot.active >= capacity:
                continue
            candidates.append((slot.active, card.gpu, slot))
        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]))
        return candidates[0][2]

    def _register_request_locked(
        self,
        engine: str,
        request_id: str,
        slot: EngineSlot,
        waiter_key: object | None = None,
    ) -> None:
        """统一登记/刷新 active request_id，校验卡 lease、实例状态与容量。"""

        card = self._cards.get(slot.gpu)
        key = (engine, request_id)
        existing_request = (
            request_id in slot.active_rids
            or self._request_slots.get(key) == slot.gpu
            or (
                waiter_key is not None
                and card is not None
                and waiter_key in card.yield_preserved_waiters
            )
        )
        if (
            card is None
            or card.slot(engine) is not slot
            or slot.state != "ready"
            or not self._card_accepting_new_work_locked(
                card, allow_yielded=existing_request
            )
        ):
            raise EngineNotLoadedError(
                "引擎未加载或正在停止，请重新 ensure"
            )
        is_new_entry = key not in self._request_slots
        if (
            is_new_entry
            and len(self._request_slots)
            >= self._max_activity_entries
        ):
            raise ActivityLimitError("活动条目已达上限")
        old_gpu = self._request_slots.get(key)
        if is_new_entry or old_gpu != slot.gpu:
            target_active = slot.active
            if request_id in slot.active_rids:
                target_active -= 1
            if target_active >= self.settings.instance_capacity:
                raise EngineNotLoadedError(
                    "目标引擎容量已满，请重新 ensure"
                )
        if old_gpu is not None and old_gpu != slot.gpu:
            old_card = self._cards.get(old_gpu)
            if old_card is not None:
                old_slot = old_card.slot(engine)
                old_slot.active_rids.discard(request_id)
                old_slot.last_activity = self._now()
        now = self._now()
        slot.active_rids.add(request_id)
        slot.last_activity = now
        self._request_slots[key] = slot.gpu
        self._request_seen[key] = now

    def _clear_slot_requests_locked(self, engine: str, slot: EngineSlot) -> None:
        for rid in list(slot.active_rids):
            key = (engine, rid)
            if self._request_slots.get(key) == slot.gpu:
                self._request_slots.pop(key, None)
                self._request_seen.pop(key, None)
        slot.active_rids.clear()
        slot.proxy_active = 0
        slot.placement_active.clear()
        slot.pending_placements.clear()
        slot.proxy_rids.clear()
        slot.proxy_epoch += 1

    # ------------------------------------------------------------ config pull
    async def refresh_config(self, force: bool = False) -> AllowedConfig:
        now = self._now()
        if (
            not force
            and self._config_last_attempt is not None
            and now - self._config_last_attempt
            < float(self.settings.config_ttl_s)
        ):
            return self._allowed
        self._config_last_attempt = now
        try:
            fetched = await self._center_config.fetch()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 拉取失败保留旧配置
            self._config_error = _sanitize(
                f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            )
            return self._allowed

        fetched_error = getattr(fetched, "last_error", None)
        if fetched_error:
            # 失败时 fetch 返回 last-known-good + last_error；保留我们自己
            # 记录的旧 allowed 值，仅记录错误。
            self._config_error = _sanitize(fetched_error)
            return self._allowed

        if not isinstance(fetched, AllowedConfig):
            self._config_error = "中心配置返回值类型非法"
            return self._allowed
        self._allowed = fetched
        self._config_error = None
        return self._allowed

    # --------------------------------------------------------------- startup
    async def _record_startup_failure(self, exc: BaseException) -> None:
        message = (
            f"startup_failed: {type(exc).__name__}: {exc}"
            if str(exc)
            else f"startup_failed: {type(exc).__name__}"
        )
        async with self._lock:
            self._startup_failed = True
            self._last_error = _sanitize(message)
            self._update_state_locked()

    async def startup(self) -> None:
        if not self.settings.enabled:
            async with self._lock:
                self._state = "disabled"
            return
        await self.refresh_config(force=True)
        write_available = bool(self._write_allowed())
        states: dict[str, str] = {}
        try:
            states = await self._backend.list_states()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 启动失败必须 fail-closed
            await self._record_startup_failure(exc)
            raise StartupFailedError("启动对账失败") from exc
        if not isinstance(states, dict):
            exc = ValueError("list_states 返回值不是映射")
            await self._record_startup_failure(exc)
            raise StartupFailedError("启动对账失败") from exc
        now = self._now()
        orphans: list[tuple[CardState, str]] = []
        async with self._lock:
            for card in self._cards.values():
                # 重启不保留虚假 warm；运行中容器按孤儿清理后冷启动。
                card.warm = False
                card.warm_evicting = False
                card.warm_memory_pending = False
                card.warm_health_next_at = None
                for engine in ENGINE_ORDER:
                    slot = card.slot(engine)
                    spec = self._engine_spec(card.gpu, engine)
                    running_names = [
                        name
                        for name in spec.containers
                        if str(states.get(name, "")).strip().lower()
                        in RUNNING_STATES
                    ]
                    slot.healthy = False
                    slot.load_done = None
                    slot.last_activity = None
                    slot.managed_without_lease = False
                    if running_names:
                        stop_order = tuple(reversed(running_names))
                        slot.pending_stop = stop_order
                        if write_available:
                            slot.state = "stopping"
                            orphans.append((card, engine))
                        else:
                            # 无写权限时绝不宣称 ready/可复用，保留待停列表
                            # 供写闸门恢复后的 tick 重试清理。
                            slot.state = "stop_failed"
                            slot.last_error = "write_unavailable"
                            slot.stop_backoff_s = float(
                                self.settings.stop_retry_base_s
                            )
                            slot.retry_at = now
                    else:
                        slot.state = "stopped"
                        slot.pending_stop = ()
                        slot.last_error = None
                        slot.retry_at = None
            self._update_state_locked()
        for card, engine in orphans:
            await self._force_stop_slot(card, engine)
        async with self._lock:
            self._update_state_locked()

    # ---------------------------------------------------------------- ensure
    async def ensure(self, engine: str, request_id: str, wait_s: int) -> dict:
        if engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {engine}")
        if not isinstance(request_id, str) or not REQUEST_ID_RE.match(
            request_id
        ):
            raise ValueError("request_id 必须是 1..128 个安全字符")
        if (
            not isinstance(wait_s, int)
            or isinstance(wait_s, bool)
            or wait_s <= 0
        ):
            raise ValueError("wait_s 必须是正整数")
        self._require_write()

        waiter_key = object()
        reserved_since: dict[int, float] = {}
        async with self._lock:
            self._waiters[engine] += 1
            self._waiter_since.setdefault(engine, []).append(self._now())
        deadline = self._now() + wait_s
        try:
            while True:
                async with self._lock:
                    if self._closed:
                        raise ServiceDisabledError("控制器已关闭")
                    slot = self._find_ready_capacity_slot_locked(
                        engine, request_id, waiter_key
                    )
                    if slot is not None:
                        self._register_request_locked(
                            engine, request_id, slot, waiter_key
                        )
                        self._set_ensure_reservations_locked(
                            engine, waiter_key, {}, reserved_since
                        )
                        self._last_error = None
                        self._update_state_locked()
                        return self._snapshot_locked()

                    allowed = self._allowed_gpus(engine)
                    if not allowed and not self._has_pending_engine_locked(
                        engine
                    ):
                        raise NoAllowedGpuError("没有允许的 GPU")

                    self._ensure_instances_locked(engine, wait_s)
                    desired = self._ensure_reservation_targets_locked(
                        engine, allowed, reserved_since, waiter_key
                    )
                    self._set_ensure_reservations_locked(
                        engine, waiter_key, desired, reserved_since
                    )

                    if self._now() >= deadline:
                        if self._has_pending_engine_locked(engine):
                            raise EngineLoadTimeoutError("等待引擎加载超时")
                        if not allowed:
                            raise NoAllowedGpuError("没有允许的 GPU")
                        raise CapacityWaitTimeoutError("等待引擎容量超时")
                await self._sleep(POLL_INTERVAL_S)
        finally:
            async with self._lock:
                self._set_ensure_reservations_locked(
                    engine, waiter_key, {}, reserved_since
                )
                self._waiters[engine] = max(
                    0, self._waiters[engine] - 1
                )
                since = self._waiter_since.get(engine)
                if since:
                    since.pop()
                self._update_state_locked()

    def _ensure_reservation_targets_locked(
        self,
        engine: str,
        allowed: tuple[int, ...],
        reserved_since: dict[int, float],
        waiter_key: object | None = None,
    ) -> dict[int, float]:
        """登记等待者到卡的 pending_ensure（仅可服务/加载中的卡）。

        统一契约：stopping/releasing/cleaning/error/stop_failed 卡不可服务，
        不登记 pending_ensure（否则会阻塞其退租并造成死锁）；等待者应在释放
        完成后重新 acquire 或选择其它可用卡。
        """

        now = self._now()
        capacity = self.settings.instance_capacity
        targets: dict[int, float] = {}
        for gpu in allowed:
            card = self._cards.get(gpu)
            if card is None or card.release_retry_at is not None:
                continue
            slot = card.slot(engine)
            if card.yielded:
                # 仅保留 yield 前已在可服务槽位登记的 waiter；yield 后新
                # waiter 不登记；stopped/stop_failed 等不可服务槽位清理，
                # 避免 waiter 永久阻塞退租/让路清除。
                if slot.state not in ("ready", "loading", "waiting_lease"):
                    self._clear_engine_pending_ensure_locked(card, engine)
                    continue
                existing = card.pending_ensure.get(engine, {})
                if waiter_key is not None and waiter_key in existing:
                    targets[gpu] = existing[waiter_key]
                    card.yield_preserved_waiters.add(waiter_key)
                continue
            serving = False
            if card.lease_state == "acquiring":
                serving = slot.state in ("waiting_lease", "loading") or (
                    card.warm and slot.state == "ready"
                )
            elif card.lease_state == "held":
                serving = self._card_accepting_new_work_locked(card) and (
                    slot.state in ("waiting_lease", "loading")
                    or (
                        slot.state == "ready"
                        and slot.active >= capacity
                    )
                )
            if serving:
                targets[gpu] = reserved_since.get(gpu, now)
        for gpu in list(targets):
            reserved_since.setdefault(gpu, targets[gpu])
        for gpu in list(reserved_since):
            if gpu not in targets:
                reserved_since.pop(gpu, None)
        return targets

    def _set_ensure_reservations_locked(
        self,
        engine: str,
        waiter_key: object,
        desired: dict[int, float],
        reserved_since: dict[int, float],
    ) -> None:
        for gpu, card in self._cards.items():
            mapping = card.pending_ensure.get(engine)
            if not mapping:
                continue
            if gpu not in desired:
                if mapping.pop(waiter_key, None) is not None:
                    card.yield_preserved_waiters.discard(waiter_key)
                if not mapping:
                    card.pending_ensure.pop(engine, None)
        for gpu, since in desired.items():
            card = self._cards.get(gpu)
            if card is None:
                continue
            mapping = card.pending_ensure.setdefault(engine, {})
            if waiter_key not in mapping:
                mapping[waiter_key] = since
            if card.yielded:
                card.yield_preserved_waiters.add(waiter_key)

    def _ensure_instances_locked(self, engine: str, wait_s: int) -> None:
        allowed = self._allowed_gpus(engine)
        if not allowed:
            return
        allowed_set = set(allowed)
        capacity = self.settings.instance_capacity
        demand = (
            self._engine_active_allowed_locked(engine, allowed)
            + self._waiters[engine]
        )
        needed = min(len(allowed), max(1, demand))
        # 只统计可接单卡上仍有容量的 ready 实例或加载中实例；容量已满的
        # ready 卡不当作可服务/免费实例（placement_active 已计入 slot.active）。
        provided = 0
        for card in self._cards.values():
            if card.gpu not in allowed_set or card.yielded:
                continue
            if card.release_retry_at is not None:
                continue
            slot = card.slot(engine)
            if card.lease_state == "acquiring":
                if slot.state in ("waiting_lease", "loading") or (
                    card.warm and slot.state == "ready"
                ):
                    provided += 1
            elif card.lease_state == "held" and self._card_accepting_new_work_locked(
                card
            ):
                if slot.state in ("waiting_lease", "loading"):
                    provided += 1
                elif slot.state == "ready" and slot.active < capacity:
                    provided += 1
        while provided < needed:
            slot = self._pick_co_location_locked(engine, allowed)
            if slot is None:
                slot = self._pick_new_card_locked(engine, allowed, wait_s)
            if slot is None:
                break
            provided += 1

    def _slot_retry_ready(self, slot: EngineSlot, now: float) -> bool:
        return slot.retry_at is None or now >= slot.retry_at

    def _spawn_slot_load_locked(
        self,
        card: CardState,
        engine: str,
        acquire_task: asyncio.Task | None,
    ) -> None:
        slot = card.slot(engine)
        slot.state = "waiting_lease"
        slot.healthy = False
        slot.last_error = None
        slot.retry_at = None
        slot.pending_stop = ()
        slot.managed_without_lease = False
        generation = card.generation
        task = asyncio.create_task(
            self._run_slot_load(card, engine, acquire_task, generation)
        )
        slot.load_task = task

    def _pick_co_location_locked(
        self, engine: str, allowed: tuple[int, ...]
    ) -> EngineSlot | None:
        now = self._now()
        for gpu in allowed:
            card = self._cards.get(gpu)
            if card is None or card.yielded:
                continue
            if card.lease_state not in ("held", "acquiring"):
                continue
            if card.lease_state == "held":
                if (
                    card.lease is None
                    or not self._card_accepting_new_work_locked(card)
                ):
                    continue
            elif card.lease_state == "acquiring":
                if card.lease is not None:
                    continue
            slot = card.slot(engine)
            if slot.state != "stopped":
                continue
            if not self._slot_retry_ready(slot, now):
                continue
            if (
                card.lease is None
                and card.acquire_task is not None
                and card.acquire_task.done()
            ):
                continue
            acquire_task = (
                card.acquire_task if card.lease is None else None
            )
            self._spawn_slot_load_locked(card, engine, acquire_task)
            return slot
        return None

    def _card_warm_reusable_locked(self, card: CardState) -> bool:
        """热卡可被复用：无 lease/残留工作，至少一个 ready 槽且容器状态自洽。"""

        if not card.warm or card.warm_evicting:
            return False
        if card.lease is not None or card.lease_state != "idle":
            return False
        if self._card_pending_work_locked(card):
            return False
        if (
            card.acquire_task is not None
            and not card.acquire_task.done()
        ):
            return False
        loaded = False
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.pending_stop:
                return False
            if self._slot_has_activity_locked(slot):
                return False
            if slot.state not in ("ready", "stopped"):
                return False
            if slot.state == "ready":
                loaded = True
                if card.gpu not in self._allowed_gpus(engine):
                    return False
        return loaded

    def _card_clean_for_new_lease_locked(
        self, card: CardState, *, ignore_adopting_inflight: bool = False
    ) -> bool:
        """新领租约前卡可复用：warm 卡可作为 clean 卡，否则两槽都必须停止。"""

        if card.warm or card.warm_evicting:
            return self._card_warm_reusable_locked(card)
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state != "stopped":
                return False
            if slot.pending_stop:
                return False
            if (
                slot.load_task is not None
                and not slot.load_task.done()
            ):
                return False
            if (
                slot.active != 0
                or slot.active_rids
                or slot.proxy_active != 0
                or slot.placement_active
                or slot.pending_placements
            ):
                return False
        if ignore_adopting_inflight:
            if self._card_pending_work_ignoring_adopting_locked(card):
                return False
        elif self._card_pending_work_locked(card):
            return False
        return True

    def _pick_new_card_locked(
        self, engine: str, allowed: tuple[int, ...], wait_s: int
    ) -> EngineSlot | None:
        now = self._now()
        for gpu in allowed:
            card = self._cards.get(gpu)
            if card is None or card.yielded:
                continue
            if card.lease is not None or card.lease_state != "idle":
                continue
            if (
                card.acquire_retry_at is not None
                and now < card.acquire_retry_at
            ):
                continue
            if (
                card.acquire_task is not None
                and not card.acquire_task.done()
            ):
                continue
            warm_reuse = bool(card.warm)
            if warm_reuse:
                if not self._card_warm_reusable_locked(card):
                    continue
            elif not self._card_clean_for_new_lease_locked(card):
                continue
            slot = card.slot(engine)
            if not self._slot_retry_ready(slot, now):
                continue
            card.lease_state = "acquiring"
            card.lease_error = None
            card.release_retry_at = None
            card.release_backoff_s = float(
                self.settings.release_retry_base_s
            )
            card.acquire_task = asyncio.create_task(
                self._run_card_acquire(
                    card, wait_s, warm_reuse=warm_reuse, engine=engine
                )
            )
            if not warm_reuse:
                self._spawn_slot_load_locked(
                    card, engine, card.acquire_task
                )
            return slot
        return None

    # ------------------------------------------------------------- placement
    def _validate_placement_payload(self, placement: dict) -> dict:
        """校验并规范化 placement adopt 请求（入口与 service 双重 fail-closed）。

        任何校验失败都在调中心 adopt 之前抛出 ``PlacementNotAdmittedError``。
        """

        raw_pid = ""
        if isinstance(placement, dict):
            value = placement.get("placement_id")
            if isinstance(value, str):
                raw_pid = value.strip()[:256]

        def reject(message: str):
            raise PlacementNotAdmittedError(
                "not_admitted",
                http_status=400,
                retryable=False,
                placement_id=raw_pid,
            )

        if not isinstance(placement, dict):
            reject("placement 必须是对象")

        def req_str(name: str, *, max_len: int = 256) -> str:
            value = placement.get(name)
            if (
                not isinstance(value, str)
                or not value
                or len(value) > max_len
                or value != value.strip()
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
            ):
                reject(f"{name} 非法")
            return value

        placement_id = req_str("placement_id", max_len=256)
        if not PLACEMENT_ID_RE.fullmatch(placement_id):
            reject("placement_id 非法")
        request_id = req_str("request_id")
        attempt_id = req_str("attempt_id")
        domain = placement.get("domain", "PADDLEOCR")
        if (
            not isinstance(domain, str)
            or domain.strip().upper() != "PADDLEOCR"
        ):
            reject("domain 非法")
        model = placement.get("model")
        if model not in ENGINE_ORDER:
            reject("model 非法")
        raw_gpus = placement.get("gpus")
        if not isinstance(raw_gpus, (list, tuple)) or not raw_gpus:
            reject("gpus 非法")
        gpus: list[int] = []
        for item in raw_gpus:
            if isinstance(item, bool) or not isinstance(item, int) or item < 0:
                reject("gpus 非法")
            if item in gpus:
                reject("gpus 非法")
            gpus.append(item)
        if len(gpus) != 1:
            reject("gpus 必须是单卡")
        gpu = gpus[0]
        card = self._cards.get(gpu)
        if card is None:
            reject("gpu 不在本机卡片配置中")
        group_id = req_str("group_id", max_len=64)
        expected_group = placement_group_id([gpu])
        if group_id != expected_group or card.group_id != expected_group:
            reject("group_id 不匹配")
        workers = placement.get("workers")
        if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
            reject("workers 非法")
        if "mem_budget_mb" not in placement or placement.get(
            "mem_budget_mb"
        ) is None:
            mem = 0
        else:
            mem = placement.get("mem_budget_mb")
            if isinstance(mem, bool) or not isinstance(mem, int) or mem < 0:
                reject("mem_budget_mb 非法")
        return {
            "placement_id": placement_id,
            "request_id": request_id,
            "attempt_id": attempt_id,
            "domain": "PADDLEOCR",
            "model": model,
            "group_id": group_id,
            "gpus": gpus,
            "workers": workers,
            "mem_budget_mb": mem,
        }

    def _map_adopt_rejection(self, exc: LeaseError, placement_id: str) -> PlacementError:
        """中心明确拒绝 adopt 时映射为严格 not_admitted（executed=false）。

        网络超时/断连（status is None）与协议解析错误不在此处理：前者结果不确定，
        后者中心已返回 200，均必须返回普通错误而非 not_admitted。
        """

        status = getattr(exc, "status", None)
        if status is None:
            return PlacementUnavailableError(
                "adopt_unavailable", code="adopt_unavailable"
            )
        if status in (404, 409, 410):
            return PlacementNotAdmittedError(
                "not_admitted",
                http_status=400,
                retryable=False,
                placement_id=placement_id,
            )
        if status == 400:
            return PlacementNotAdmittedError(
                "not_admitted",
                http_status=400,
                retryable=False,
                placement_id=placement_id,
            )
        if status == 429:
            return PlacementNotAdmittedError(
                "not_admitted",
                http_status=429,
                retryable=True,
                placement_id=placement_id,
            )
        if status == 503:
            return PlacementNotAdmittedError(
                "not_admitted",
                http_status=503,
                retryable=True,
                placement_id=placement_id,
            )
        # 其它中心状态码统一按 503 not_admitted 返回。
        return PlacementNotAdmittedError(
            "not_admitted",
            http_status=503,
            retryable=True,
            placement_id=placement_id,
        )

    @staticmethod
    def _residual_key(lease: LeaseInfo) -> tuple[str, int]:
        return (str(lease.lease_id), int(lease.epoch))

    async def _attempt_release_lease(
        self, lease: LeaseInfo, *, context: str
    ) -> bool:
        """尝试释放租约；404/409/410/LeaseConflict 视为已释放，其它失败返回 False。"""

        try:
            await self._lease_client.release(lease)
            return True
        except asyncio.CancelledError:
            raise
        except LeaseConflict:
            return True
        except LeaseError as exc:
            status = getattr(exc, "status", None)
            if status in (404, 409, 410):
                return True
            LOGGER.warning(
                "lease release failed (%s): %s",
                context,
                (
                    f"http_{status}"
                    if isinstance(status, int)
                    and not isinstance(status, bool)
                    else type(exc).__name__
                ),
            )
            return False
        except Exception as exc:  # noqa: BLE001 - 脱敏
            LOGGER.warning(
                "lease release failed (%s): %s", context, type(exc).__name__
            )
            return False

    def _schedule_residual_lease_locked(
        self,
        lease: LeaseInfo,
        context: str,
        *,
        card_gpu: int | None = None,
        immediate: bool = False,
    ) -> ResidualLease:
        key = self._residual_key(lease)
        existing = self._residual_leases.get(key)
        if existing is not None:
            if existing.card_gpu is None and card_gpu is not None:
                existing.card_gpu = card_gpu
            return existing
        base = min(
            max(float(self.settings.release_retry_base_s), 0.001),
            MAX_BACKOFF_S,
        )
        now = self._now()
        record = ResidualLease(
            lease=lease,
            reason=_sanitize(context),
            card_gpu=card_gpu,
            retry_at=now if immediate else now + base,
            backoff_s=min(base * 2, MAX_BACKOFF_S),
            attempts=0,
        )
        self._residual_leases[key] = record
        return record

    def _record_card_residual_locked(
        self,
        card: CardState,
        lease: LeaseInfo,
        context: str,
        *,
        immediate: bool = False,
    ) -> ResidualLease:
        """卡残留租约进入 error 并登记可重试释放记录（不永久卡死）。"""

        message = _sanitize(f"{context}; release_failed")
        record = self._schedule_residual_lease_locked(
            lease,
            message,
            card_gpu=card.gpu,
            immediate=immediate,
        )
        card.lease = lease
        card.lease_state = "error"
        card.lease_error = message
        card.last_error = _sanitize(context)
        card.acquire_task = None
        card.release_retry_at = record.retry_at
        card.release_backoff_s = record.backoff_s
        if card.acquire_retry_at is None or not immediate:
            card.acquire_retry_at = record.retry_at
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state == "waiting_lease":
                slot.state = "stopped"
            if slot.state == "stopped":
                slot.healthy = False
                slot.last_error = message
                slot.retry_at = record.retry_at
        self._update_state_locked()
        return record

    async def _clear_residual_lease(
        self, key: tuple[str, int], lease: LeaseInfo
    ) -> None:
        async with self._lock:
            record = self._residual_leases.pop(key, None)
            if record is None:
                return
            card = (
                self._cards.get(record.card_gpu)
                if record.card_gpu is not None
                else None
            )
            if card is not None and self._lease_identity_matches(
                card, lease.lease_id, lease.epoch
            ):
                card.lease = None
                card.lease_state = "idle"
                card.renew_at = None
                card.renew_retry_at = None
                card.release_retry_at = None
                card.release_backoff_s = None
                card.lease_error = None
                card.last_error = None
                card.acquire_task = None
                card.acquire_backoff_s = None
                card.acquire_retry_at = None
                for engine in ENGINE_ORDER:
                    slot = card.slot(engine)
                    if slot.state == "waiting_lease":
                        slot.state = "stopped"
                    if slot.state == "stopped":
                        slot.healthy = False
                        slot.pending_stop = ()
                        slot.retry_at = None
                        slot.stop_backoff_s = None
                        slot.last_error = None
            if card is not None and not self._lease_identity_matches(
                card, lease.lease_id, lease.epoch
            ):
                stale_errors = (
                    _sanitize(record.reason),
                    _sanitize(f"{record.reason}; release_failed"),
                )
                if card.lease_error in stale_errors:
                    card.lease_error = None
            for stale in (
                _sanitize(record.reason),
                _sanitize(f"{record.reason}; release_failed"),
            ):
                if self._last_error == stale:
                    self._last_error = None
            self._update_state_locked()

    async def _release_orphan_lease(
        self, card: CardState, lease: LeaseInfo, context: str
    ) -> bool:
        """释放 adopt 成功但本地校验/绑定失败得到的租约；失败进入持续重试。"""

        if card is not None and self._lease_identity_matches(
            card, lease.lease_id, lease.epoch
        ):
            # 该租约正是本卡当前活跃租约（例如复用请求），不得释放；记录失败。
            LOGGER.warning(
                "adopt local validation failed (%s): keep_active_lease",
                context,
            )
            async with self._lock:
                card.lease_error = _sanitize(context)
                self._update_state_locked()
            return False
        key = self._residual_key(lease)
        async with self._lock:
            if key in self._residual_leases:
                # 已在残余重试队列，避免重复释放同一租约。
                return False
        cancelled = False
        try:
            released = await self._attempt_release_lease(
                lease, context=context
            )
        except asyncio.CancelledError:
            released = False
            cancelled = True
        if released:
            async with self._lock:
                if card is not None:
                    if card.lease_state == "adopting" and card.lease is None:
                        card.lease_state = "idle"
                    if card.lease is None or not self._lease_identity_matches(
                        card, lease.lease_id, lease.epoch
                    ):
                        card.lease_error = _sanitize(context)
                    self._update_state_locked()
            if cancelled:
                raise asyncio.CancelledError()
            return True
        message = _sanitize(f"{context}; release_failed")
        async with self._lock:
            if card is not None and card.lease is None:
                self._record_card_residual_locked(card, lease, context)
            else:
                self._schedule_residual_lease_locked(
                    lease,
                    message,
                    card_gpu=card.gpu if card is not None else None,
                )
                if card is not None:
                    card.lease_error = message
            self._last_error = message
            self._update_state_locked()
        if cancelled:
            raise asyncio.CancelledError()
        return False

    async def _fail_adopt_before_bind(
        self,
        card: CardState,
        reserved_new: bool,
        lease: LeaseInfo | None,
        context: str,
    ) -> None:
        if reserved_new:
            if lease is not None:
                await self._discard_acquired_lease(card, lease, context)
            else:
                async with self._lock:
                    if card.lease is None and card.lease_state == "adopting":
                        card.lease_state = "idle"
                        card.lease_error = _sanitize(context)
                        self._update_state_locked()
        else:
            if lease is not None:
                await self._release_orphan_lease(card, lease, context)
            else:
                async with self._lock:
                    card.lease_error = _sanitize(context)
                    self._update_state_locked()

    async def adopt_placement(
        self, placement: dict, *, wait_s: float | None = None
    ) -> PlacementReservation:
        """按 placement 调中心 adopt（绝不 acquire），绑定/清理卡并等待槽位。

        adopt 调用前的任何校验/本地拒绝与中心明确拒绝均抛
        ``PlacementNotAdmittedError``（executed=false）；中心网络超时/断连、
        协议解析错误与 adopt 成功后的任何失败均为普通错误。
        """

        pid_hint = ""
        if isinstance(placement, dict):
            raw = placement.get("placement_id")
            if isinstance(raw, str):
                pid_hint = raw.strip()[:256]
        try:
            self._require_write()
        except ServiceError as exc:
            raise PlacementNotAdmittedError(
                "not_admitted",
                http_status=503,
                retryable=True,
                placement_id=pid_hint,
            ) from exc
        # 先完成完整 payload 校验（失败即 400 not_admitted 且无任何副作用），
        # 再进入 warm 复用/清理判断。
        payload = self._validate_placement_payload(placement)
        placement_id = payload["placement_id"]
        gpu = payload["gpus"][0]
        engine = payload["model"]
        if wait_s is None:
            wait_s = float(self.settings.placement_wait_s)
        if (
            isinstance(wait_s, bool)
            or not isinstance(wait_s, (int, float))
            or not (float(wait_s) > 0)
        ):
            raise PlacementNotAdmittedError(
                "not_admitted",
                http_status=400,
                retryable=False,
                placement_id=placement_id,
            )
        # 每个请求独立不可碰撞 reservation key；相同 placement/request/attempt
        # 并发请求各自计数，不用分隔符拼接（避免登记/释放碰撞超卖）。
        token = secrets.token_hex(16)
        card = self._cards[gpu]
        lease: LeaseInfo | None = None
        warm_reuse = False
        async with self._adopt_locks[gpu]:
            async with self._lock:
                if self._closed:
                    raise PlacementNotAdmittedError(
                        "not_admitted",
                        http_status=503,
                        retryable=True,
                        placement_id=placement_id,
                    )
                card = self._cards[gpu]
                if card.yielded or card.warm_evicting:
                    raise PlacementNotAdmittedError(
                        "not_admitted",
                        http_status=503,
                        retryable=True,
                        placement_id=placement_id,
                    )
                if card.lease is None:
                    if card.lease_state in (
                        "cleaning",
                        "releasing",
                        "error",
                        "acquiring",
                        "stopping",
                        "adopting",
                    ):
                        raise PlacementNotAdmittedError(
                            "not_admitted",
                            http_status=503,
                            retryable=True,
                            placement_id=placement_id,
                        )
                    if card.warm:
                        # 热复用只接受健康且无残留工作的同卡同组 placement；
                        # domain/model/gpu 已由前置校验保证。健康检查与状态
                        # 切换在释放锁后进行。
                        if (
                            not self._card_warm_reusable_locked(card)
                            or payload["group_id"] != card.group_id
                            or payload["gpus"] != [card.gpu]
                        ):
                            raise PlacementNotAdmittedError(
                                "not_admitted",
                                http_status=503,
                                retryable=True,
                                placement_id=placement_id,
                            )
                        warm_reuse = True
                        reserved_new = True
                    else:
                        if not self._card_clean_for_new_lease_locked(card):
                            raise PlacementNotAdmittedError(
                                "not_admitted",
                                http_status=503,
                                retryable=True,
                                placement_id=placement_id,
                            )
                        card.lease_state = "adopting"
                        card.lease_error = None
                        reserved_new = True
                else:
                    # 统一契约：stopping/releasing/cleaning/error/stop_failed
                    # 一律在调用中心 adopt 之前 fail-closed（not_admitted）。
                    if (
                        card.lease_state != "held"
                        or not self._card_accepting_new_work_locked(card)
                    ):
                        raise PlacementNotAdmittedError(
                            "not_admitted",
                            http_status=503,
                            retryable=True,
                            placement_id=placement_id,
                        )
                    reserved_new = False
                card.adopting_inflight += 1
                self._adopts_idle.clear()

            try:
                if warm_reuse:
                    states = await self._read_container_states_safe()
                    healthy = await self._warm_slots_healthy(
                        card, states=states
                    )
                    if healthy:
                        async with self._lock:
                            if (
                                card.lease is not None
                                or not card.warm
                                or card.warm_evicting
                                or card.yielded
                            ):
                                raise PlacementNotAdmittedError(
                                    "not_admitted",
                                    http_status=503,
                                    retryable=True,
                                    placement_id=placement_id,
                                )
                            card.lease_state = "adopting"
                            card.lease_error = None
                    else:
                        # 不健康 warm 不得复用：PA 自己停剩余容器并重置 slots，
                        # 随后按冷启动路径（含 CardCleaner）重新加载。
                        try:
                            cleaned = await self._cleanup_warm_card(
                                card,
                                reason="adopt_unhealthy",
                                verify_gpu=False,
                                states=states,
                                allow_adopting_inflight=True,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception:  # noqa: BLE001
                            cleaned = False
                        warm_reuse = False
                        async with self._lock:
                            if (
                                card.lease is not None
                                or card.warm
                                or not cleaned
                                or not self._card_clean_for_new_lease_locked(
                                    card,
                                    ignore_adopting_inflight=True,
                                )
                                or card.warm_evicting
                            ):
                                raise PlacementNotAdmittedError(
                                    "not_admitted",
                                    http_status=503,
                                    retryable=True,
                                    placement_id=placement_id,
                                )
                            card.lease_state = "adopting"
                            card.lease_error = None
                try:
                    result = await self._lease_client.adopt(payload)
                except asyncio.CancelledError:
                    if reserved_new:
                        async with self._lock:
                            if card.lease is None and card.lease_state == "adopting":
                                card.lease_state = "idle"
                                self._update_state_locked()
                    raise
                except LeaseProtocolError as exc:
                    # 中心已返回 200 但响应形状/文件校验失败：普通错误，非 not_admitted；
                    # 若响应中可提取 lease_id/epoch，安排释放 adopted 租约。
                    lease_info = getattr(exc, "lease_info", None)
                    if not isinstance(lease_info, LeaseInfo):
                        lease_info = None
                    LOGGER.warning("adopt response validation failed: lease_info=%s",
                                   bool(lease_info))
                    await self._fail_adopt_before_bind(
                        card,
                        reserved_new,
                        lease_info,
                        "adopt_invalid_response",
                    )
                    raise PlacementUnavailableError(
                        "adopt_invalid_response",
                        code="adopt_invalid_response",
                    ) from exc
                except LeaseError as exc:
                    if reserved_new:
                        async with self._lock:
                            if card.lease is None and card.lease_state == "adopting":
                                card.lease_state = "idle"
                                card.lease_error = "adopt_failed"
                                self._update_state_locked()
                    mapped = self._map_adopt_rejection(exc, placement_id)
                    if isinstance(mapped, PlacementNotAdmittedError):
                        if reserved_new:
                            async with self._lock:
                                if (
                                    card.lease is None
                                    and card.lease_state == "idle"
                                ):
                                    card.lease_error = "not_admitted"
                                    self._update_state_locked()
                    else:
                        if reserved_new:
                            async with self._lock:
                                if card.lease is None:
                                    card.lease_error = mapped.code
                                    self._update_state_locked()
                    raise mapped from exc
                except ValueError as exc:
                    if reserved_new:
                        async with self._lock:
                            if card.lease is None and card.lease_state == "adopting":
                                card.lease_state = "idle"
                                card.lease_error = "not_admitted"
                                self._update_state_locked()
                    raise PlacementNotAdmittedError(
                        "not_admitted",
                        http_status=400,
                        retryable=False,
                        placement_id=placement_id,
                    ) from exc
                except Exception as exc:  # noqa: BLE001 - 结果不确定按普通错误
                    if reserved_new:
                        async with self._lock:
                            if card.lease is None and card.lease_state == "adopting":
                                card.lease_state = "idle"
                                card.lease_error = "adopt_unavailable"
                                self._update_state_locked()
                    raise PlacementUnavailableError(
                        "adopt_unavailable", code="adopt_unavailable"
                    ) from exc

                if not isinstance(result, LeaseInfo):
                    await self._fail_adopt_before_bind(
                        card, reserved_new, None, "adopt_invalid_response"
                    )
                    LOGGER.warning("adopt response validation failed: no_lease_info")
                    raise PlacementUnavailableError(
                        "adopt_invalid_response",
                        code="adopt_invalid_response",
                    )
                expected_server = (self._allowed.server_id or "").strip()
                if (
                    list(result.gpus) != [gpu]
                    or result.group_id != payload["group_id"]
                    or (
                        expected_server
                        and result.server_id != expected_server
                    )
                ):
                    LOGGER.warning(
                        "adopt response validation failed: shape_mismatch"
                    )
                    await self._fail_adopt_before_bind(
                        card, reserved_new, result, "adopt_invalid_response"
                    )
                    raise PlacementUnavailableError(
                        "adopt_invalid_response",
                        code="adopt_invalid_response",
                    )
                lease = result
                now = self._now()
                if now >= float(lease.expires_at):
                    if reserved_new:
                        await self._discard_acquired_lease(
                            card, lease, "lease_expired"
                        )
                    else:
                        await self._release_orphan_lease(
                            card, lease, "lease_expired"
                        )
                    raise PlacementUnavailableError(
                        "lease_expired", code="adopt_lease_expired"
                    )

                reject_reason = None
                cleanup_needed = False
                orphan_release = False
                async with self._lock:
                    if self._closed:
                        reject_reason = "closed"
                        orphan_release = reserved_new
                    elif reserved_new:
                        if card.lease_state != "adopting" or card.lease is not None:
                            reject_reason = "state_changed"
                            orphan_release = True
                        elif warm_reuse:
                            if (
                                not card.warm
                                or card.warm_evicting
                                or card.yielded
                            ):
                                reject_reason = "unavailable"
                                orphan_release = True
                            else:
                                # 同域同卡精确热复用：不调用 CardCleaner、
                                # 不重启容器，slots 保持 ready。
                                self._bind_adopted_lease_locked(
                                    card, lease, warm_reused=True
                                )
                        else:
                            cleanup_needed = True
                    else:
                        existing = card.lease
                        if (
                            existing is not None
                            and existing.lease_id == lease.lease_id
                            and existing.epoch == lease.epoch
                        ):
                            if not self._card_accepting_new_work_locked(
                                card, allow_yielded=True
                            ):
                                reject_reason = "unavailable"
                            if reject_reason is None:
                                card.lease = lease
                                card.renew_at = self._compute_renew_at(lease)
                                card.renew_retry_at = None
                                card.lease_error = None
                                card.last_error = None
                                self._update_state_locked()
                        elif existing is not None:
                            reject_reason = "conflict"
                        else:
                            reject_reason = "unavailable"
                if reject_reason is not None:
                    if reserved_new and orphan_release:
                        await self._release_orphan_lease(
                            card, lease, f"adopt_{reject_reason}"
                        )
                    elif not reserved_new:
                        await self._release_orphan_lease(
                            card, lease, f"adopt_{reject_reason}"
                        )
                    if reject_reason == "conflict":
                        raise PlacementConflictError(
                            "lease_conflict", code="lease_conflict"
                        )
                    raise PlacementUnavailableError(
                        reject_reason, code=reject_reason
                    )

                if cleanup_needed:
                    remaining_ttl = max(
                        0.0, float(lease.expires_at) - self._now()
                    )
                    cleanup_wait_s = min(
                        float(self.settings.card_cleanup_wait_s),
                        remaining_ttl,
                    )
                    try:
                        await asyncio.wait_for(
                            self._prepare_acquired_card(card, cleanup_wait_s),
                            timeout=remaining_ttl,
                        )
                    except asyncio.TimeoutError:
                        await self._discard_acquired_lease(
                            card, lease, "card_cleanup_timeout"
                        )
                        raise PlacementUnavailableError(
                            "card_cleanup_timeout",
                            code="card_cleanup_timeout",
                        ) from None
                    except asyncio.CancelledError:
                        await self._discard_acquired_lease(
                            card, lease, "card_cleanup_cancelled"
                        )
                        raise
                    except CardCleanupError as exc:
                        code = _sanitize(exc.code)
                        await self._discard_acquired_lease(card, lease, code)
                        raise PlacementUnavailableError(
                            code, code=code
                        ) from exc
                    except Exception:  # noqa: BLE001 - 清卡失败不得绕过
                        await self._discard_acquired_lease(
                            card, lease, "card_cleanup_failed"
                        )
                        raise PlacementUnavailableError(
                            "card_cleanup_failed",
                            code="card_cleanup_failed",
                        ) from None

                    expired_after_cleanup = False
                    orphan_lease = None
                    async with self._lock:
                        if card.lease_state != "adopting":
                            orphan_lease = lease
                        elif self._now() >= float(lease.expires_at):
                            expired_after_cleanup = True
                        else:
                            self._bind_adopted_lease_locked(card, lease)
                    if expired_after_cleanup:
                        await self._discard_acquired_lease(
                            card, lease, "lease_expired"
                        )
                        raise PlacementUnavailableError(
                            "lease_expired", code="adopt_lease_expired"
                        )
                    if orphan_lease is not None:
                        await self._release_orphan_lease(
                            card, orphan_lease, "adopt_state_changed"
                        )
                        raise PlacementUnavailableError(
                            "state_changed", code="state_changed"
                        )

                final_failure = None
                async with self._lock:
                    card = self._cards[gpu]
                    if (
                        card.lease is None
                        or not self._lease_identity_matches(
                            card, lease.lease_id, lease.epoch
                        )
                    ):
                        final_failure = "card_unavailable"
                    elif (
                        card.lease_state != "held"
                        or not self._card_accepting_new_work_locked(
                            card, allow_yielded=True
                        )
                    ):
                        final_failure = "card_unavailable"
                    if final_failure is None:
                        slot = card.slot(engine)
                        if slot.state in ("stop_failed", "failed"):
                            final_failure = "slot_unavailable"
                        else:
                            now = self._now()
                            slot.pending_placements.setdefault(token, now)
                            slot.last_activity = now
                            self._update_state_locked()
                if final_failure is not None:
                    if reserved_new and self._lease_identity_matches(
                        card, lease.lease_id, lease.epoch
                    ):
                        await self._discard_acquired_lease(
                            card, lease, "adopt_local_failed"
                        )
                    else:
                        await self._release_orphan_lease(
                            card, lease, "adopt_local_failed"
                        )
                    raise PlacementUnavailableError(
                        final_failure, code=final_failure
                    )

            finally:
                async with self._lock:
                    card.adopting_inflight = max(
                        0, int(card.adopting_inflight) - 1
                    )
                    if not any(
                        int(c.adopting_inflight) > 0
                        for c in self._cards.values()
                    ):
                        self._adopts_idle.set()
                    self._update_state_locked()
        return await self._wait_placement_slot(
            gpu, engine, token, lease, float(wait_s)
        )

    async def placement_adopt(
        self, placement: dict, *, wait_s: float | None = None
    ) -> PlacementReservation:
        """``adopt_placement`` 别名。"""

        return await self.adopt_placement(placement, wait_s=wait_s)

    async def _wait_placement_slot(
        self,
        gpu: int,
        engine: str,
        token: str,
        lease: LeaseInfo,
        wait_s: float,
    ) -> PlacementReservation:
        deadline = self._now() + wait_s
        try:
            while True:
                async with self._lock:
                    if self._closed:
                        raise PlacementUnavailableError("controller_closed")
                    card = self._cards.get(gpu)
                    if card is None:
                        raise PlacementUnavailableError("card_unavailable")
                    slot = card.slot(engine)
                    if (
                        card.lease is None
                        or not self._lease_identity_matches(
                            card, lease.lease_id, lease.epoch
                        )
                        or not self._card_accepting_new_work_locked(
                            card, allow_yielded=True
                        )
                    ):
                        raise PlacementUnavailableError("card_unavailable")
                    now = self._now()
                    if now >= float(card.lease.expires_at):
                        raise PlacementUnavailableError("lease_expired")
                    if slot.state in (
                        "stopping",
                        "stop_failed",
                        "failed",
                    ):
                        raise PlacementUnavailableError("slot_unavailable")
                    if slot.state == "ready":
                        capacity = self.settings.instance_capacity
                        available = capacity - slot.active
                        if available > 0:
                            pending_keys = list(
                                slot.pending_placements.keys()
                            )
                            try:
                                position = pending_keys.index(token)
                            except ValueError:
                                position = None
                            if position is not None and position < available:
                                slot.pending_placements.pop(token, None)
                                slot.placement_active.add(token)
                                slot.last_activity = now
                                self._update_state_locked()
                                return PlacementReservation(
                                    engine=engine,
                                    gpu=gpu,
                                    epoch=slot.proxy_epoch,
                                    token=token,
                                    lease_id=card.lease.lease_id,
                                    lease_epoch=card.lease.epoch,
                                )
                    elif slot.state == "stopped":
                        if self._slot_retry_ready(slot, now) and not (
                            slot.load_task is not None
                            and not slot.load_task.done()
                        ):
                            self._spawn_slot_load_locked(card, engine, None)
                    if self._now() >= deadline:
                        raise PlacementTimeoutError("placement_timeout")
                await self._sleep(POLL_INTERVAL_S)
        finally:
            self._remove_pending_placement_sync(gpu, engine, token)

    def _remove_pending_placement_sync(
        self, gpu: int, engine: str, token: str
    ) -> None:
        card = self._cards.get(gpu)
        if card is None:
            return
        slot = card.slot(engine)
        if slot.pending_placements.pop(token, None) is not None:
            slot.last_activity = self._now()
            self._update_state_locked()

    def _release_placement_locked_sync(
        self,
        engine: str,
        gpu: int,
        epoch: int | None,
        token: str | None,
    ) -> bool:
        card = self._cards.get(gpu)
        if card is None:
            return False
        slot = card.slot(engine)
        if epoch is not None and epoch != slot.proxy_epoch:
            return False
        if token is not None:
            slot.pending_placements.pop(token, None)
            slot.placement_active.discard(token)
        slot.last_activity = self._now()
        self._update_state_locked()
        return True

    def release_placement_selection(
        self, selection: PlacementReservation
    ) -> bool:
        """同步释放 placement 占用，供取消/断开路径 finally 立即执行。"""

        if not isinstance(selection, PlacementReservation):
            raise ValueError("selection 必须是 PlacementReservation")
        if selection.engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {selection.engine}")
        return self._release_placement_locked_sync(
            selection.engine,
            selection.gpu,
            selection.epoch,
            selection.token,
        )

    async def release_placement(self, selection: PlacementReservation) -> bool:
        return self.release_placement_selection(selection)

    # ----------------------------------------------------------- card lease
    def _next_acquire_backoff_locked(self, card: CardState) -> float:
        base = min(
            float(self.settings.stop_retry_base_s), MAX_BACKOFF_S
        )
        backoff = (
            card.acquire_backoff_s
            if card.acquire_backoff_s is not None
            else base
        )
        card.acquire_backoff_s = min(
            max(backoff, base) * 2, MAX_BACKOFF_S
        )
        return backoff

    async def _fail_card_acquire(
        self, card: CardState, message: str
    ) -> None:
        now = self._now()
        async with self._lock:
            backoff = self._next_acquire_backoff_locked(card)
            retry_at = now + backoff
            card.acquire_retry_at = retry_at
            card.lease = None
            card.lease_state = "idle"
            card.lease_error = _sanitize(message)
            card.acquire_task = None
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if slot.state == "waiting_lease":
                    slot.state = "stopped"
                    slot.healthy = False
                    slot.last_error = card.lease_error
                    slot.retry_at = retry_at
            self._update_state_locked()

    async def _discard_acquired_lease(
        self, card: CardState, lease: LeaseInfo, message: str
    ) -> None:
        """清卡失败/取消/本地校验失败后释放刚拿到的租约；失败进入持续退避重试。"""

        cancelled = False
        try:
            released = await self._attempt_release_lease(
                lease, context=message
            )
        except asyncio.CancelledError:
            released = False
            cancelled = True
        if released:
            await self._fail_card_acquire(card, message)
            if cancelled:
                raise asyncio.CancelledError()
            return
        async with self._lock:
            # 记录残余租约供 tick/shutdown 持续重试释放，绝不永久 dead error。
            self._record_card_residual_locked(card, lease, message)
            self._last_error = _sanitize(f"{message}; release_failed")
            self._update_state_locked()
        if cancelled:
            raise asyncio.CancelledError()

    async def _prepare_acquired_card(
        self, card: CardState, wait_s: float
    ) -> None:
        """调用 CardCleaner.prepare，并在其支持时传入剩余 TTL 上限。"""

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
        await prepare(card.gpu, self._agent, threshold, **kwargs)

    async def _run_card_acquire(
        self,
        card: CardState,
        wait_s: int,
        *,
        warm_reuse: bool = False,
        engine: str | None = None,
    ) -> None:
        try:
            lease = await self._lease_client.acquire(
                wait_s,
                gpus=[card.gpu],
                group_id=card.group_id,
            )
        except asyncio.CancelledError:
            async with self._lock:
                if card.lease_state == "acquiring":
                    card.lease_state = "idle"
                card.acquire_task = None
                now = self._now()
                for engine in ENGINE_ORDER:
                    slot = card.slot(engine)
                    if slot.state == "waiting_lease":
                        slot.state = "stopped"
                        slot.healthy = False
                        slot.retry_at = (
                            now
                            + float(self.settings.stop_retry_base_s)
                        )
                self._update_state_locked()
            raise
        except LeaseWaitTimeout:
            await self._fail_card_acquire(card, "lease_wait_timeout")
            return
        except LeaseError as exc:
            status = getattr(exc, "status", None)
            message = (
                f"lease_error_http_{status}"
                if status is not None
                else _sanitize(exc)
            )
            await self._fail_card_acquire(card, message)
            return
        except Exception as exc:  # noqa: BLE001 - 统一降级为获取失败
            await self._fail_card_acquire(
                card, f"{type(exc).__name__}: {exc}"
            )
            return

        if not isinstance(lease, LeaseInfo) or list(lease.gpus) != [
            card.gpu
        ]:
            if isinstance(lease, LeaseInfo):
                cancelled = False
                try:
                    released = await self._attempt_release_lease(
                        lease, context="lease_gpu_mismatch"
                    )
                except asyncio.CancelledError:
                    released = False
                    cancelled = True
                if released:
                    await self._fail_card_acquire(
                        card, "lease_gpu_mismatch"
                    )
                    if cancelled:
                        raise asyncio.CancelledError()
                    return
                async with self._lock:
                    self._record_card_residual_locked(
                        card, lease, "lease_gpu_mismatch"
                    )
                    self._last_error = "lease_gpu_mismatch; release_failed"
                    self._update_state_locked()
                if cancelled:
                    raise asyncio.CancelledError()
                return
            await self._fail_card_acquire(
                card, "lease_gpu_mismatch"
            )
            return

        # 拿到租约后、清卡/启动容器前检查租约未过期。
        now = self._now()
        if now >= float(lease.expires_at):
            await self._discard_acquired_lease(
                card, lease, "lease_expired"
            )
            return
        remaining_ttl = max(0.0, float(lease.expires_at) - now)
        cleanup_wait_s = min(
            float(self.settings.card_cleanup_wait_s), remaining_ttl
        )

        # 直接 ensure/acquire 命中 warm 卡时同样跳过 CardCleaner 与容器重启：
        # 再次校验容器与健康 URL，健康则保留 slots ready 直接绑定新租约；
        # 不健康则先清理 warm 容器/槽位，再走冷启动清卡+加载。
        warm_reuse_ok = False
        if warm_reuse:
            states = None
            try:
                states = await self._read_container_states_safe()
                healthy = await self._warm_slots_healthy(
                    card, states=states
                )
                if healthy:
                    async with self._lock:
                        warm_reuse_ok = bool(
                            card.lease_state == "acquiring"
                            and card.warm
                            and not card.warm_evicting
                            and not card.yielded
                        )
                if not warm_reuse_ok:
                    cleaned = await self._cleanup_warm_card(
                        card,
                        reason="acquire_unhealthy",
                        verify_gpu=False,
                        states=states,
                        allow_lease_states=("acquiring",),
                        allow_acquire_task=True,
                        allow_pending_ensure=True,
                    )
                    if not cleaned:
                        await self._discard_acquired_lease(
                            card, lease, "warm_cleanup_failed"
                        )
                        return
            except asyncio.CancelledError:
                await self._discard_acquired_lease(
                    card, lease, "acquire_cancelled"
                )
                raise
            except Exception:  # noqa: BLE001 - 清理异常不得绕过
                await self._discard_acquired_lease(
                    card, lease, "warm_cleanup_failed"
                )
                return

        # 拿到租约后、启动容器前必须先确认/清空目标 GPU（warm 复用除外）。
        # 共卡加载第二个引擎复用已 held 的卡，不会再走此路径。
        async with self._lock:
            still_acquiring = card.lease_state == "acquiring"
        if still_acquiring and not warm_reuse_ok:
            try:
                await asyncio.wait_for(
                    self._prepare_acquired_card(
                        card, cleanup_wait_s
                    ),
                    timeout=remaining_ttl,
                )
            except asyncio.TimeoutError:
                await self._discard_acquired_lease(
                    card, lease, "card_cleanup_timeout"
                )
                return
            except asyncio.CancelledError:
                await self._discard_acquired_lease(
                    card, lease, "card_cleanup_cancelled"
                )
                raise
            except CardCleanupError as exc:
                await self._discard_acquired_lease(
                    card, lease, _sanitize(exc.code)
                )
                return
            except Exception:  # noqa: BLE001 - 清卡异常不得绕过
                await self._discard_acquired_lease(
                    card, lease, "card_cleanup_failed"
                )
                return

        expired_after_cleanup = False
        try:
            async with self._lock:
                if card.lease_state != "acquiring":
                    # 期间被 shutdown/lease lost 清理：不采用迟到租约。
                    orphan_lease = lease
                elif self._now() >= float(lease.expires_at):
                    # 清卡可能耗时很久，期间租约过期则不得加载。
                    orphan_lease = None
                    expired_after_cleanup = True
                else:
                    orphan_lease = None
                    if warm_reuse_ok and (
                        not card.warm
                        or card.warm_evicting
                        or card.yielded
                    ):
                        card.lease_state = "idle"
                        card.acquire_task = None
                        orphan_lease = lease
                    elif warm_reuse_ok:
                        self._bind_adopted_lease_locked(
                            card, lease, warm_reused=True
                        )
                        # 请求引擎槽未加载时显式补加载任务；co-location 已
                        # 创建等待本 acquire 的 load_task 时不重复创建。
                        if engine in ENGINE_ORDER:
                            slot = card.slot(engine)
                            if slot.state in (
                                "stopped",
                                "waiting_lease",
                            ):
                                existing_load = slot.load_task
                                if (
                                    existing_load is None
                                    or existing_load.done()
                                ):
                                    self._spawn_slot_load_locked(
                                        card, engine, None
                                    )
                    else:
                        self._bind_adopted_lease_locked(card, lease)
                        # warm 不健康冷回退：绑定租约后显式登记加载任务，
                        # 不依赖 ensure 外层轮询隐式补加载。
                        if (
                            warm_reuse
                            and engine in ENGINE_ORDER
                            and card.slot(engine).state == "stopped"
                        ):
                            existing_load = card.slot(engine).load_task
                            if (
                                existing_load is None
                                or existing_load.done()
                            ):
                                self._spawn_slot_load_locked(
                                    card, engine, None
                                )
        except asyncio.CancelledError:
            await self._discard_acquired_lease(
                card, lease, "acquire_cancelled"
            )
            raise
        if expired_after_cleanup:
            await self._discard_acquired_lease(
                card, lease, "lease_expired"
            )
            return
        if orphan_lease is not None:
            await self._release_orphan_lease(
                card, orphan_lease, "acquire_state_changed"
            )

    # --------------------------------------------------------- slot loading
    async def _http_status(self, url: str) -> int:
        if self._http_get is not None:
            result = self._http_get(url)
            if inspect.isawaitable(result):
                result = await result
            if isinstance(result, bool):
                return 500
            if isinstance(result, int):
                return result
            return int(getattr(result, "status_code", 500))
        if self._http_client is None:
            self._http_client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=HEALTH_HTTP_TIMEOUT_S,
            )
        response = await self._http_client.get(
            url, follow_redirects=False
        )
        return response.status_code

    async def _all_healthy(self, urls: tuple[str, ...]) -> bool:
        for url in urls:
            try:
                parsed = urlsplit(url)
                if parsed.scheme.lower() != "http":
                    return False
                status = await self._http_status(url)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 连接失败视为未就绪
                return False
            if status < 200 or status >= 400:
                return False
        return True

    async def _wait_healthy(self, spec, engine: str) -> None:
        timeout = float(
            self.settings.vl_start_timeout_s
            if engine == "vl"
            else self.settings.v6_start_timeout_s
        )
        deadline = self._now() + timeout
        while True:
            if await self._all_healthy(spec.health_urls):
                return
            if self._now() >= deadline:
                raise EngineLoadTimeoutError("实例健康检查超时")
            await self._sleep(HEALTH_POLL_INTERVAL_S)

    async def _cleanup_partial_start(
        self, card: CardState, engine: str, started: list[str]
    ) -> bool:
        """反向停止已启动容器；失败时保留待停列表并标记 stop_failed。"""

        names = tuple(reversed(started))
        slot = card.slot(engine)
        if not names:
            async with self._lock:
                slot.pending_stop = ()
            return True
        try:
            remaining, error = await self._stop_container_names(names)
        except _StopCancelled as interrupted:
            async with self._lock:
                self._mark_stop_cancelled_locked(
                    card, engine, interrupted.remaining
                )
            raise asyncio.CancelledError()
        async with self._lock:
            if error is None:
                slot.pending_stop = ()
                return True
            slot.state = "stop_failed"
            slot.healthy = False
            slot.pending_stop = remaining
            slot.last_error = _sanitize(error)
            base = float(self.settings.stop_retry_base_s)
            slot.stop_backoff_s = base
            slot.retry_at = self._now() + base
            if card.yielded:
                self._clear_engine_pending_ensure_locked(card, engine)
            self._update_state_locked()
            return False

    async def _run_slot_load(
        self,
        card: CardState,
        engine: str,
        acquire_task: asyncio.Task | None,
        generation: int,
    ) -> None:
        slot = card.slot(engine)
        if acquire_task is not None:
            try:
                await asyncio.shield(acquire_task)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                # acquire task 被取消或失败；由状态检查收尾。
            except Exception:  # noqa: BLE001 - acquire 失败已记录到卡状态
                pass

        lease_expired = False
        async with self._lock:
            if card.generation != generation:
                if slot.load_task is asyncio.current_task():
                    slot.load_task = None
                self._update_state_locked()
                return
            if card.lease is None or card.lease_state != "held":
                if slot.state == "waiting_lease":
                    slot.state = "stopped"
                    slot.healthy = False
                if card.yielded and slot.state in (
                    "stopped",
                    "stop_failed",
                    "failed",
                ):
                    self._clear_engine_pending_ensure_locked(card, engine)
                if slot.load_task is asyncio.current_task():
                    slot.load_task = None
                self._update_state_locked()
                return
            if slot.state != "waiting_lease":
                if slot.load_task is asyncio.current_task():
                    slot.load_task = None
                self._update_state_locked()
                return
            if self._now() >= float(card.lease.expires_at):
                # 置 loading / 首次 start 前再次确认租约未过期。
                lease_expired = True
                if slot.load_task is asyncio.current_task():
                    slot.load_task = None
            else:
                slot.state = "loading"
                slot.healthy = False
                slot.pending_stop = ()
                slot.proxy_epoch += 1
                self._update_state_locked()
        if lease_expired:
            await self._handle_lease_lost(card, "lease_expired")
            return

        spec = self._engine_spec(card.gpu, engine)
        started: list[str] = []
        try:
            for name in spec.containers:
                await self._backend.start(name)
                started.append(name)
            await self._wait_healthy(spec, engine)
        except asyncio.CancelledError:
            cleanup_ok = await self._cleanup_partial_start(
                card, engine, started
            )
            async with self._lock:
                if slot.load_task is asyncio.current_task():
                    slot.load_task = None
                if cleanup_ok and slot.state in (
                    "waiting_lease",
                    "loading",
                    "stopping",
                ):
                    slot.state = "stopped"
                    slot.healthy = False
                    slot.pending_stop = ()
                    slot.retry_at = None
                if card.yielded and slot.state in (
                    "stopped",
                    "stop_failed",
                    "failed",
                ):
                    self._clear_engine_pending_ensure_locked(card, engine)
                self._update_state_locked()
            raise
        except Exception as exc:  # noqa: BLE001 - 加载失败降级重试
            cleanup_ok = await self._cleanup_partial_start(
                card, engine, started
            )
            async with self._lock:
                if slot.load_task is asyncio.current_task():
                    slot.load_task = None
                if cleanup_ok:
                    slot.state = "stopped"
                    slot.healthy = False
                    slot.pending_stop = ()
                    slot.last_error = _sanitize(
                        f"{type(exc).__name__}: {exc}"
                    )
                    slot.retry_at = (
                        self._now()
                        + float(self.settings.stop_retry_base_s)
                    )
                if card.yielded and slot.state in (
                    "stopped",
                    "stop_failed",
                    "failed",
                ):
                    self._clear_engine_pending_ensure_locked(card, engine)
                self._update_state_locked()
            return

        cleanup_needed = False
        async with self._lock:
            if (
                card.generation != generation
                or card.lease is None
                or card.lease_state != "held"
                or slot.state != "loading"
            ):
                cleanup_needed = True
            else:
                now = self._now()
                slot.load_task = None
                slot.state = "ready"
                slot.healthy = True
                slot.last_error = None
                slot.retry_at = None
                slot.pending_stop = ()
                slot.load_done = now
                slot.last_activity = now
                slot.managed_without_lease = False
                self._update_state_locked()
        if cleanup_needed:
            cleanup_ok = await self._cleanup_partial_start(
                card, engine, started
            )
            async with self._lock:
                if slot.load_task is asyncio.current_task():
                    slot.load_task = None
                if cleanup_ok and slot.state in (
                    "waiting_lease",
                    "loading",
                    "stopping",
                ):
                    slot.state = "stopped"
                    slot.healthy = False
                    slot.pending_stop = ()
                if card.yielded and slot.state in (
                    "stopped",
                    "stop_failed",
                    "failed",
                ):
                    self._clear_engine_pending_ensure_locked(card, engine)
                self._update_state_locked()

    # ----------------------------------------------------------------- touch
    async def touch(self, engine: str, request_id: str, phase: str) -> dict:
        self._require_write()
        if engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {engine}")
        if not isinstance(request_id, str) or not REQUEST_ID_RE.match(
            request_id
        ):
            raise ValueError("request_id 必须是 1..128 个安全字符")
        if phase not in ALLOWED_TOUCH_PHASES:
            raise ValueError(f"未知活动阶段: {phase}")

        async with self._lock:
            now = self._now()
            key = (engine, request_id)
            if phase in ("start", "heartbeat"):
                slot = None
                gpu = self._request_slots.get(key)
                if gpu is not None:
                    card = self._cards.get(gpu)
                    if card is not None:
                        candidate = card.slot(engine)
                        if (
                            candidate.state == "ready"
                            and card.lease is not None
                            and card.lease_state == "held"
                        ):
                            slot = candidate
                        else:
                            candidate.active_rids.discard(request_id)
                            self._request_slots.pop(key, None)
                            self._request_seen.pop(key, None)
                if slot is None:
                    # 未知 request_id 只允许 heartbeat 在已有实例且容量
                    # 未满时恢复登记；start 必须先 ensure 登记。
                    if phase != "heartbeat":
                        raise EngineNotLoadedError(
                            "请求未登记，请先 ensure"
                        )
                    slot = self._find_ready_capacity_slot_locked(
                        engine, request_id
                    )
                    if slot is None:
                        raise EngineNotLoadedError(
                            "引擎未加载、容量已满或正在停止，请重新 ensure"
                        )
                self._register_request_locked(engine, request_id, slot)
                active_count = self._engine_active_count_locked(engine)
            else:
                gpu = self._request_slots.pop(key, None)
                self._request_seen.pop(key, None)
                if gpu is not None:
                    card = self._cards.get(gpu)
                    if card is not None:
                        slot = card.slot(engine)
                        slot.active_rids.discard(request_id)
                        slot.last_activity = now
                active_count = self._engine_active_count_locked(engine)
            self._update_state_locked()
            return {
                "engine": engine,
                "phase": phase,
                "active_count": active_count,
                "state": self._state,
            }

    # -------------------------------------------------------------- redirect
    def instance_upstream(self, engine: str, gpu: int) -> str:
        return self._engine_spec(gpu, engine).upstream

    async def select_proxy_instance(
        self,
        engine: str,
        *,
        wait_s: float = 0.0,
        request_id: str | None = None,
    ) -> ProxySelection | None:
        """前端代理选择最少 active 且未满的实例，并登记代理转发占用。

        返回值携带 ``epoch``（槽位实例代次）与槽位快照；释放时必须带同一
        ``epoch``，避免租约丢失/重载后旧请求误减新实例的同槽计数。

        ``request_id`` 存在时把选择绑定到该 ensure 请求的预约（必须在
        ``active_rids`` 中且未被代理）；未传时兼容旧调用并跳过 yielded 卡，
        避免新请求落到已让路卡。
        """

        if engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {engine}")
        if request_id is not None:
            if not isinstance(request_id, str) or not request_id:
                raise ValueError("request_id 必须是非空字符串")
        deadline = self._now() + max(0.0, float(wait_s))
        while True:
            async with self._lock:
                capacity = self.settings.instance_capacity
                allowed = set(self._allowed_gpus(engine))
                candidates: list[
                    tuple[int, int, int, int, EngineSlot]
                ] = []
                for card in self._cards.values():
                    if card.gpu not in allowed:
                        continue
                    slot = card.slot(engine)
                    if request_id is not None:
                        # 绑定具体 ensure 预约：yield 前已登记的请求仍可在
                        # yielded 卡完成；yield 后新请求不在其 active_rids。
                        if request_id not in slot.active_rids:
                            continue
                        if request_id in slot.proxy_rids:
                            continue
                        if not self._card_accepting_new_work_locked(
                            card, allow_yielded=True
                        ):
                            continue
                    else:
                        if card.yielded:
                            continue
                        if not self._card_accepting_new_work_locked(card):
                            continue
                    if slot.state != "ready":
                        continue
                    # 5562 网关契约：先 ensure 预约再代理转发；每个 ensure
                    # 预约最多对应一个 proxy_active，未预约的直连代理不分配。
                    if len(slot.active_rids) <= slot.proxy_active:
                        continue
                    projected = (
                        max(len(slot.active_rids), slot.proxy_active + 1)
                        + len(slot.placement_active)
                    )
                    if projected > capacity:
                        continue
                    candidates.append(
                        (
                            slot.active,
                            projected,
                            len(slot.active_rids),
                            card.gpu,
                            slot,
                        )
                    )
                if candidates:
                    candidates.sort(key=lambda item: item[:4])
                    slot = candidates[0][4]
                    slot.proxy_active += 1
                    if request_id is not None:
                        slot.proxy_rids.add(request_id)
                    slot.last_activity = self._now()
                    epoch = slot.proxy_epoch
                    self._update_state_locked()
                    return ProxySelection(
                        engine=engine,
                        gpu=slot.gpu,
                        epoch=epoch,
                        request_id=request_id,
                        slot=slot,
                    )
            if self._now() >= deadline:
                return None
            await self._sleep(POLL_INTERVAL_S)

    def _release_proxy_locked(
        self,
        engine: str,
        gpu: int,
        epoch: int | None,
        request_id: str | None = None,
    ) -> bool:
        card = self._cards.get(gpu)
        if card is None:
            return False
        slot = card.slot(engine)
        if epoch is not None and epoch != slot.proxy_epoch:
            # 代次不匹配：槽位已换代/清理，旧请求不得影响新实例计数。
            return False
        if request_id is not None:
            slot.proxy_rids.discard(request_id)
        if slot.proxy_active > 0:
            slot.proxy_active -= 1
        slot.last_activity = self._now()
        self._update_state_locked()
        return True

    async def release_proxy_instance(
        self,
        engine: str,
        gpu: int,
        *,
        epoch: int | None = None,
        request_id: str | None = None,
    ) -> None:
        if engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {engine}")
        async with self._lock:
            self._release_proxy_locked(
                engine, gpu, epoch, request_id=request_id
            )

    def release_proxy_selection(self, selection: ProxySelection) -> bool:
        """同步释放代理占用，供取消路径 finally 立即执行。

        ``release`` 不依赖可被取消的 await；服务内 ``self._lock`` 临界区均无
        await，单事件循环下同步扣减不会与锁内状态读写交错。
        """

        if not isinstance(selection, ProxySelection):
            raise ValueError("selection 必须是 ProxySelection")
        if selection.engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {selection.engine}")
        return self._release_proxy_locked(
            selection.engine,
            selection.gpu,
            selection.epoch,
            request_id=selection.request_id,
        )

    def _containers_running_for_engines(
        self,
        card: CardState,
        ready_engines: list[str],
        states: dict[str, str] | None,
    ) -> bool:
        if states is None:
            return False
        for engine in ready_engines:
            spec = self._engine_spec(card.gpu, engine)
            for name in spec.containers:
                state = str(states.get(name, "")).strip().lower()
                if state not in RUNNING_STATES:
                    return False
        return True

    async def _probe_warm_url(self, url: str) -> bool:
        try:
            parsed = urlsplit(url)
            if parsed.scheme.lower() != "http":
                return False
            status = await asyncio.wait_for(
                self._http_status(url),
                timeout=WARM_HEALTH_CHECK_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            return False
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 连接失败视为不健康
            return False
        return 200 <= status < 400

    async def _probe_warm_health_batch(
        self,
        entries: list[tuple[CardState, list[str]]],
    ) -> dict[int, bool]:
        """并发探测多张 warm 卡全部 ready 引擎的健康 URL（单 URL 有超时）。"""

        tasks: list[asyncio.Future | object] = []
        keys: list[int] = []
        for card, ready_engines in entries:
            for engine in ready_engines:
                spec = self._engine_spec(card.gpu, engine)
                for url in spec.health_urls:
                    tasks.append(self._probe_warm_url(url))
                    keys.append(card.gpu)
        results = {card.gpu: True for card, _engines in entries}
        if not tasks:
            return results
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)
        for gpu, outcome in zip(keys, outcomes):
            if outcome is not True:
                results[gpu] = False
        return results

    async def _warm_slots_healthy(
        self,
        card: CardState,
        *,
        states: dict[str, str] | None = None,
        check_health: bool = True,
    ) -> bool:
        """校验 warm 卡 ready 槽的容器全部 running 且健康 URL 可达。"""

        ready_engines: list[str] = []
        async with self._lock:
            if not card.warm or card.warm_evicting:
                return False
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if slot.state == "ready":
                    ready_engines.append(engine)
                elif slot.state in (
                    "stopped",
                    "waiting_lease",
                    "loading",
                ):
                    # stopped / 共卡等待当前 acquire 的槽（尚无容器需校验）；
                    # 仍拒绝 stopping/stop_failed/failed 等异常态。
                    continue
                else:
                    return False
        if not ready_engines:
            return False
        if states is None:
            states = await self._read_container_states_safe()
        if not self._containers_running_for_engines(
            card, ready_engines, states
        ):
            return False
        if not check_health:
            return True
        results = await self._probe_warm_health_batch(
            [(card, ready_engines)]
        )
        return bool(results.get(card.gpu, False))

    async def _verify_gpu_free_once(self, gpu: int) -> bool:
        threshold = int(self.settings.gpu_free_mb_threshold)
        try:
            used = await self._agent.gpu_used_mb(gpu)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            async with self._lock:
                self._last_gpu_free = None
            return False
        free = (
            isinstance(used, int)
            and not isinstance(used, bool)
            and used >= 0
            and used <= threshold
        )
        async with self._lock:
            self._last_gpu_free = free
        return free

    async def _cleanup_warm_card(
        self,
        card: CardState,
        *,
        reason: str = "",
        verify_gpu: bool = True,
        states: dict[str, str] | None = None,
        allow_non_warm: bool = False,
        allow_lease_states: tuple[str, ...] = ("idle",),
        allow_adopting_inflight: bool = False,
        allow_acquire_task: bool = False,
        allow_pending_ensure: bool = False,
        rollback_condition: str | None = None,
    ) -> bool:
        """停止 warm 卡全部容器并清除 warm；成功返回 True。

        锁内原子复核卡状态（warm/lease/slots/活动/pending/在途
        adopting_inflight/acquire_task），拒绝清理在途 adopt/ensure。
        ``warm_evicting`` 在 finally 中复位，任意异常都不泄漏。
        """

        if not card.warm and not allow_non_warm:
            return True
        waiting_tasks: list[asyncio.Task] = []
        async with self._lock:
            if not card.warm and not allow_non_warm:
                return True
            if card.warm_evicting or card.lease is not None:
                return False
            if card.lease_state not in allow_lease_states:
                return False
            if (
                int(card.adopting_inflight) > 0
                and not allow_adopting_inflight
            ):
                return False
            if (
                card.acquire_task is not None
                and not card.acquire_task.done()
                and not allow_acquire_task
            ):
                return False
            if (
                not allow_pending_ensure
                and any(
                    card.pending_ensure.get(engine)
                    for engine in ENGINE_ORDER
                )
            ):
                return False
            waiting_engines: list[str] = []
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if slot.state == "waiting_lease":
                    # 共卡等待当前 acquire 的槽尚未启动容器：允许清理时
                    # 取消其等待任务并复位为 stopped，避免双重拒绝。
                    if (
                        slot.pending_stop
                        or slot.active != 0
                        or slot.active_rids
                        or slot.proxy_active != 0
                        or slot.placement_active
                        or slot.pending_placements
                    ):
                        return False
                    waiting_engines.append(engine)
                    continue
                if slot.state not in ("ready", "stopped"):
                    return False
                if slot.pending_stop:
                    return False
                if self._slot_has_activity_locked(slot):
                    return False
            if (
                rollback_condition == "yielded"
                and not card.yielded
            ):
                return False
            if (
                rollback_condition == "disabled"
                and bool(self.settings.warm_release)
            ):
                return False
            if rollback_condition == "config":
                disallowed = any(
                    card.slot(engine).state == "ready"
                    and card.gpu not in self._allowed_gpus(engine)
                    for engine in ENGINE_ORDER
                )
                if not disallowed:
                    return False
            for engine in waiting_engines:
                slot = card.slot(engine)
                task = slot.load_task
                if task is not None and not task.done():
                    task.cancel()
                    waiting_tasks.append(task)
                slot.state = "stopped"
                slot.healthy = False
                slot.pending_stop = ()
                slot.load_task = None
                slot.retry_at = None
                slot.stop_backoff_s = None
                slot.last_error = None
                slot.load_done = None
            card.warm_evicting = True
            self._update_state_locked()
        all_stopped = False
        try:
            if waiting_tasks:
                await asyncio.gather(
                    *waiting_tasks, return_exceptions=True
                )
            if states is None:
                states = await self._read_container_states_safe()
            for engine in IDLE_STOP_ENGINE_ORDER:
                async with self._lock:
                    state = card.slot(engine).state
                if state != "ready":
                    continue
                await self._run_stop_slot(
                    card,
                    engine,
                    names_override=self._running_names_for_engine(
                        card.gpu, engine, states
                    ),
                )
            async with self._lock:
                all_stopped = all(
                    card.slot(engine).state == "stopped"
                    for engine in ENGINE_ORDER
                )
                if all_stopped:
                    card.warm = False
                    card.warm_health_next_at = None
                    if card.lease_state in ("idle", "adopting"):
                        card.lease_state = "idle"
                self._update_state_locked()
            if all_stopped and verify_gpu:
                await self._verify_gpu_free_once(card.gpu)
            return all_stopped
        finally:
            async with self._lock:
                if card.warm_evicting:
                    card.warm_evicting = False
                    self._update_state_locked()

    async def _reconcile_warm_cards(
        self, cards: list[CardState], current: float
    ) -> None:
        """tick 批量复核 warm 卡：一次性容器状态快照 + 并发健康探测。"""

        warm_cards = [card for card in cards if card.warm]
        if not warm_cards:
            return
        states = await self._read_container_states_safe()
        health_entries: list[tuple[CardState, list[str]]] = []
        for card in warm_cards:
            async with self._lock:
                if not card.warm:
                    continue
                if (
                    card.warm_evicting
                    or card.lease is not None
                    or card.lease_state != "idle"
                    or int(card.adopting_inflight) > 0
                    or (
                        card.acquire_task is not None
                        and not card.acquire_task.done()
                    )
                ):
                    continue
                warm_enabled = (
                    bool(self.settings.warm_release)
                    and not card.yielded
                )
                disallowed = any(
                    card.slot(engine).state == "ready"
                    and card.gpu not in self._allowed_gpus(engine)
                    for engine in ENGINE_ORDER
                )
                ready_engines = [
                    engine
                    for engine in ENGINE_ORDER
                    if card.slot(engine).state == "ready"
                ]
                next_at = card.warm_health_next_at
            if not warm_enabled or disallowed:
                condition = (
                    "yielded"
                    if card.yielded
                    else ("disabled" if not warm_enabled else "config")
                )
                await self._cleanup_warm_card(
                    card,
                    reason=(
                        "warm_rollback"
                        if condition in ("yielded", "disabled")
                        else "config_change"
                    ),
                    states=states,
                    rollback_condition=condition,
                )
                continue
            if not ready_engines:
                await self._cleanup_warm_card(
                    card, reason="warm_unhealthy", states=states
                )
                continue
            if states is not None and not self._containers_running_for_engines(
                card, ready_engines, states
            ):
                await self._cleanup_warm_card(
                    card, reason="warm_unhealthy", states=states
                )
                continue
            if next_at is not None and current < next_at:
                continue
            health_entries.append((card, ready_engines))
        if not health_entries:
            return
        first = await self._probe_warm_health_batch(health_entries)
        failed_entries = [
            (card, engines)
            for card, engines in health_entries
            if not first.get(card.gpu, False)
        ]
        second: dict[int, bool] = {}
        if failed_entries:
            second = await self._probe_warm_health_batch(failed_entries)
        for card, _engines in health_entries:
            healthy = bool(
                first.get(card.gpu, False)
                or second.get(card.gpu, False)
            )
            if healthy:
                async with self._lock:
                    if card.warm and not card.warm_evicting:
                        card.warm_health_next_at = (
                            current + WARM_HEALTH_CHECK_INTERVAL_S
                        )
                continue
            async with self._lock:
                if card.warm:
                    card.warm_health_next_at = current
            await self._cleanup_warm_card(
                card, reason="warm_unhealthy", states=states
            )

    async def _reconcile_warm_card(
        self, card: CardState, current: float
    ) -> None:
        await self._reconcile_warm_cards([card], current)

    async def _clear_lease_to_warm(
        self, card: CardState, lease_id: str, lease_epoch: int
    ) -> bool:
        """退租成功后转 warm；若期间收到 yield/开关关闭则不进入 warm 并返回
        需要立即清理容器的标记。"""

        needs_cleanup = False
        async with self._lock:
            if self._lease_identity_matches(card, lease_id, lease_epoch):
                if card.lease_state == "releasing":
                    card.lease = None
                    card.lease_state = "idle"
                    card.warm_evicting = False
                    card.renew_at = None
                    card.renew_retry_at = None
                    card.release_retry_at = None
                    card.release_backoff_s = None
                    card.lease_error = None
                    card.last_error = None
                    card.acquire_task = None
                    card.acquire_backoff_s = None
                    card.acquire_retry_at = None
                    card.warm_memory_pending = False
                    card.warm_health_next_at = None
                    if card.yielded or not bool(self.settings.warm_release):
                        card.warm = False
                        needs_cleanup = True
                    else:
                        card.warm = True
            elif card.lease_state == "releasing":
                card.lease_state = (
                    "idle" if card.lease is None else "held"
                )
            self._update_state_locked()
        return needs_cleanup

    async def _finalize_warm_release_success(
        self, card: CardState, lease_id: str, lease_epoch: int
    ) -> None:
        needs_cleanup = await self._clear_lease_to_warm(
            card, lease_id, lease_epoch
        )
        if needs_cleanup:
            # release await 期间收到 yield 或开关关闭：不进入 warm，立即
            # 按旧卸载语义停容器/核验显存（已无租约，不调用中心 release）。
            await self._cleanup_warm_card(
                card,
                reason="warm_release_rollback",
                allow_non_warm=True,
            )

    async def _maybe_warm_release_card(
        self, card: CardState, current: float
    ) -> bool:
        """热退租：空闲宽限到期只释放中心租约，不停容器/不查询显存。"""

        grace = float(self.settings.idle_grace_s)
        async with self._lock:
            lease = card.lease
            if lease is None or card.lease_state != "held":
                return False
            if card.yielded:
                return False
            if (
                card.release_retry_at is not None
                and current < card.release_retry_at
            ):
                return False
            if not self._card_idle_for_warm_release_locked(card):
                return False
            baseline_candidates = [
                value
                for engine in ENGINE_ORDER
                for value in (
                    card.slot(engine).last_activity,
                    card.slot(engine).load_done,
                )
                if value is not None
            ]
            baseline = (
                max(baseline_candidates)
                if baseline_candidates
                else current
            )
            if current - baseline < grace:
                return False
            lease_id = lease.lease_id
            lease_epoch = lease.epoch
            card.lease_state = "releasing"
            card.lease_error = None
            self._update_state_locked()

        try:
            await self._lease_client.release(lease)
        except LeaseConflict:
            await self._finalize_warm_release_success(
                card, lease_id, lease_epoch
            )
            return True
        except LeaseError as exc:
            status = getattr(exc, "status", None)
            if status in (404, 409, 410):
                await self._finalize_warm_release_success(
                    card, lease_id, lease_epoch
                )
                return True
            await self._defer_release(
                card,
                lease_id,
                lease_epoch,
                current,
                (
                    f"release_error_http_{status}"
                    if status is not None
                    else str(exc)
                ),
                gpu_free=None,
            )
            return False
        except asyncio.CancelledError:
            await self._rollback_release(
                card, lease_id, lease_epoch, clear_error=True
            )
            raise
        except Exception as exc:  # noqa: BLE001
            await self._defer_release(
                card,
                lease_id,
                lease_epoch,
                current,
                f"{type(exc).__name__}: {exc}",
                gpu_free=None,
            )
            return False
        await self._finalize_warm_release_success(
            card, lease_id, lease_epoch
        )
        return True

    def _scoped_release_card_status_locked(self, card: CardState) -> str:
        if card.warm_evicting or card.lease_state == "releasing":
            return "in_progress"
        if card.warm and any(
            card.slot(engine).state == "stopping"
            for engine in ENGINE_ORDER
        ):
            return "in_progress"
        if card.lease is not None:
            return "busy"
        if card.lease_state in (
            "held",
            "releasing",
            "cleaning",
            "stopping",
            "error",
            "adopting",
            "acquiring",
        ):
            return "busy"
        if int(card.adopting_inflight) > 0 or self._card_pending_work_locked(card):
            return "busy"
        if (
            card.acquire_task is not None
            and not card.acquire_task.done()
        ):
            return "busy"
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if self._slot_has_activity_locked(slot):
                return "busy"
            if (
                slot.load_task is not None
                and not slot.load_task.done()
            ):
                return "busy"
            if slot.pending_stop and not (
                card.warm and slot.state == "stop_failed"
            ):
                return "busy"
        if card.warm:
            if card.lease_state != "idle":
                return "busy"
            for engine in ENGINE_ORDER:
                if card.slot(engine).state not in (
                    "ready",
                    "stopped",
                    "stop_failed",
                ):
                    return "busy"
            return "warm"
        for engine in ENGINE_ORDER:
            if card.slot(engine).state != "stopped":
                return "busy"
            if card.slot(engine).pending_stop:
                return "busy"
        if card.lease_state != "idle":
            return "busy"
        if card.warm_memory_pending:
            return "pending"
        return "noop"

    async def _stop_warm_slot_for_release(
        self,
        card: CardState,
        engine: str,
        states: dict[str, str] | None,
        max_wait_s: float,
    ) -> bool:
        """停止单个 warm 槽；若 tick/其它路径正在 stopping 则等待其结果。"""

        start_clock = self._now()
        start_mono = time.monotonic()
        while True:
            async with self._lock:
                state = card.slot(engine).state
            if state == "stopped":
                return True
            if state == "ready":
                ok = await self._run_stop_slot(
                    card,
                    engine,
                    names_override=self._running_names_for_engine(
                        card.gpu, engine, states
                    ),
                )
                if ok:
                    return True
                async with self._lock:
                    state2 = card.slot(engine).state
                if state2 == "stopped":
                    return True
                if state2 != "stopping":
                    return False
            elif state == "stop_failed":
                ok = await self._run_stop_slot(
                    card, engine, retrying=True
                )
                if ok:
                    return True
                async with self._lock:
                    state2 = card.slot(engine).state
                if state2 == "stopped":
                    return True
                if state2 != "stopping":
                    return False
            elif state != "stopping":
                return False
            elapsed = max(
                self._now() - start_clock,
                time.monotonic() - start_mono,
            )
            if elapsed >= max_wait_s:
                return False
            remaining = max_wait_s - elapsed
            await self._sleep(min(POLL_INTERVAL_S, remaining))

    async def _wait_gpus_free_scoped(
        self, gpus: list[int], max_wait_s: float
    ) -> bool:
        if not gpus:
            return True
        threshold = int(self.settings.gpu_free_mb_threshold)
        start_clock = self._now()
        start_mono = time.monotonic()
        pending = list(gpus)
        while True:
            still: list[int] = []
            for gpu in pending:
                try:
                    used = await self._agent.gpu_used_mb(gpu)
                except asyncio.CancelledError:
                    raise
                except Exception:  # noqa: BLE001
                    async with self._lock:
                        self._last_gpu_free = None
                    return False
                if (
                    isinstance(used, bool)
                    or not isinstance(used, int)
                    or used < 0
                ):
                    async with self._lock:
                        self._last_gpu_free = None
                    return False
                if used > threshold:
                    still.append(gpu)
            if not still:
                async with self._lock:
                    self._last_gpu_free = True
                return True
            async with self._lock:
                self._last_gpu_free = False
            elapsed = max(
                self._now() - start_clock,
                time.monotonic() - start_mono,
            )
            if elapsed >= max_wait_s:
                return False
            remaining = max_wait_s - elapsed
            await self._sleep(
                min(WARM_GPU_POLL_INTERVAL_S, remaining)
            )
            pending = still

    def _scoped_reserved_cards_clean_locked(
        self, cards: list[CardState]
    ) -> bool:
        """最终 200 前复核：预留锁定仍在且所有目标卡无 lease/活动、slots stopped。"""

        for card in cards:
            if not card.warm_evicting:
                return False
            if card.lease is not None or card.lease_state != "idle":
                return False
            if card.warm:
                return False
            if int(card.adopting_inflight) > 0:
                return False
            if (
                card.acquire_task is not None
                and not card.acquire_task.done()
            ):
                return False
            if any(
                card.pending_ensure.get(engine)
                for engine in ENGINE_ORDER
            ):
                return False
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if slot.state != "stopped" or slot.pending_stop:
                    return False
                if self._slot_has_activity_locked(slot):
                    return False
        return True

    async def release_scoped(
        self, force: bool = False, gpus=None
    ) -> dict:
        """按 GPU scoped 热退租：仅停止目标 warm 卡容器并核验显存。

        不调用中心 lease release；目标卡 busy/in-progress 时在任何修改前返回
        对应错误。带 gpus 时成功返回前始终核验全部规范化目标 GPU；显存核验
        失败保留 warm_memory_pending，重试必须重新核验达标后才 200。
        """

        if not isinstance(force, bool):
            raise ValueError("force 必须是布尔值")
        # 先完成 gpus 形状/归属校验，再做写闸门/状态检查（非法参数统一 400）。
        if gpus is None:
            target_gpus: list[int] | None = None
        else:
            if not isinstance(gpus, list) or not gpus:
                raise ValueError("gpus 必须是非空整数列表")
            normalized: list[int] = []
            for item in gpus:
                if (
                    isinstance(item, bool)
                    or not isinstance(item, int)
                    or item < 0
                ):
                    raise ValueError("gpus 必须是非负整数")
                if item in normalized:
                    raise ValueError("gpus 不能重复")
                if item not in self._cards:
                    raise ValueError("gpu 不在本机卡片配置中")
                normalized.append(item)
            target_gpus = sorted(normalized)
        self._require_write()
        start_clock = self._now()
        start_mono = time.monotonic()
        total_budget = min(
            float(self.settings.card_cleanup_wait_s),
            SCOPED_RELEASE_MAX_WAIT_S,
        )

        def remaining_budget() -> float:
            elapsed = max(
                self._now() - start_clock,
                time.monotonic() - start_mono,
            )
            return max(0.0, total_budget - elapsed)

        async with self._lock:
            if self._closed:
                raise ServiceDisabledError("控制器已关闭")
            target_cards = [
                self._cards[gpu]
                for gpu in (
                    target_gpus
                    if target_gpus is not None
                    else sorted(self._cards)
                )
            ]
            statuses = {
                card.gpu: self._scoped_release_card_status_locked(card)
                for card in target_cards
            }
            if any(
                status == "in_progress" for status in statuses.values()
            ):
                raise ScopedReleaseInProgressError("release_in_progress")
            if any(status == "busy" for status in statuses.values()):
                raise ScopedReleaseBusyError("busy")
            warm_cards = [
                card
                for card in target_cards
                if statuses[card.gpu] == "warm"
            ]
            pending_cards = [
                card
                for card in target_cards
                if statuses[card.gpu] == "pending"
            ]
            if target_gpus is None and not warm_cards and not pending_cards:
                return {
                    "status": "completed",
                    "scoped": False,
                    "gpus": [],
                }
            # 所有参与本次清理/核验的目标卡统一预留锁定（含 pending 重试卡
            # 与带 gpus 的 noop 目标卡），阻止 ensure/adopt/并发 release。
            if target_gpus is not None:
                reserved_cards = list(target_cards)
            else:
                reserved_cards = list(warm_cards) + list(pending_cards)
            for card in reserved_cards:
                card.warm_evicting = True
            self._update_state_locked()
        pending_gpus = sorted(card.gpu for card in pending_cards)
        try:
            stop_ok = True
            states = (
                await self._read_container_states_safe()
                if warm_cards
                else None
            )
            for card in warm_cards:
                for engine in IDLE_STOP_ENGINE_ORDER:
                    stopped = await self._stop_warm_slot_for_release(
                        card, engine, states, remaining_budget()
                    )
                    if not stopped:
                        stop_ok = False
            async with self._lock:
                stopped_gpus: list[int] = []
                for card in warm_cards:
                    if all(
                        card.slot(engine).state == "stopped"
                        for engine in ENGINE_ORDER
                    ):
                        card.warm = False
                        card.warm_health_next_at = None
                        card.lease_state = "idle"
                        card.warm_memory_pending = True
                        stopped_gpus.append(card.gpu)
                self._update_state_locked()
            if not stop_ok:
                raise ScopedReleaseFailedError("cleanup_failed")
            if target_gpus is None:
                verify_gpus = sorted(
                    set(stopped_gpus) | set(pending_gpus)
                )
                response_gpus = list(verify_gpus)
            else:
                verify_gpus = list(target_gpus)
                response_gpus = list(target_gpus)
            if not verify_gpus:
                return {
                    "status": "completed",
                    "scoped": False,
                    "gpus": [],
                }
            free = await self._wait_gpus_free_scoped(
                verify_gpus, remaining_budget()
            )
            if not free:
                raise ScopedReleaseFailedError("cleanup_failed")
            async with self._lock:
                if not self._scoped_reserved_cards_clean_locked(
                    reserved_cards
                ):
                    raise ScopedReleaseBusyError("busy")
                for gpu in verify_gpus:
                    card = self._cards.get(gpu)
                    if card is not None:
                        card.warm_memory_pending = False
                self._update_state_locked()
            return {
                "status": "completed",
                "scoped": target_gpus is not None,
                "gpus": response_gpus,
            }
        finally:
            async with self._lock:
                for card in reserved_cards:
                    card.warm_evicting = False
                self._update_state_locked()

    async def _maybe_idle_stop_card(
        self, card: CardState, current: float
    ) -> bool:
        """整卡空闲宽限到期后一次性停止该卡所有已加载引擎容器。"""

        if bool(self.settings.warm_release) and not card.yielded:
            return await self._maybe_warm_release_card(card, current)
        grace = float(self.settings.idle_grace_s)
        entered_stopping = False
        aborted_busy = False
        try:
            async with self._lock:
                if card.lease is None or card.lease_state != "held":
                    return False
                loaded = [
                    engine
                    for engine in IDLE_STOP_ENGINE_ORDER
                    if card.slot(engine).state == "ready"
                ]
                saved_retry_at = card.release_retry_at
                saved_backoff_s = card.release_backoff_s
                if saved_retry_at is not None:
                    # 退租退避到期后，若仍有 warm 遗留容器（如热退租失败后
                    # 关闭了开关），恢复旧卸载流程；无容器时交给 _maybe_release_card。
                    if current < saved_retry_at or not loaded:
                        return False
                    card.release_retry_at = None
                if not self._card_idle_for_stop_locked(card):
                    if saved_retry_at is not None:
                        card.release_retry_at = saved_retry_at
                        card.release_backoff_s = saved_backoff_s
                    return False
                if not loaded:
                    if saved_retry_at is not None:
                        card.release_retry_at = saved_retry_at
                        card.release_backoff_s = saved_backoff_s
                    return False
                baseline_candidates = [
                    value
                    for engine in ENGINE_ORDER
                    for value in (
                        card.slot(engine).last_activity,
                        card.slot(engine).load_done,
                    )
                    if value is not None
                ]
                baseline = (
                    max(baseline_candidates)
                    if baseline_candidates
                    else current
                )
                if current - baseline < grace:
                    if saved_retry_at is not None:
                        card.release_retry_at = saved_retry_at
                        card.release_backoff_s = saved_backoff_s
                    return False
                card.lease_state = "stopping"
                entered_stopping = True
                self._update_state_locked()

            for engine in IDLE_STOP_ENGINE_ORDER:
                async with self._lock:
                    if card.lease is None or card.lease_state != "stopping":
                        aborted_busy = True
                        break
                    if card.slot(engine).state != "ready":
                        continue
                stopped = await self._run_stop_slot(
                    card, engine, require_idle=True
                )
                if not stopped:
                    async with self._lock:
                        if (
                            card.lease is not None
                            and card.lease_state == "stopping"
                            and card.slot(engine).state == "ready"
                        ):
                            aborted_busy = True
                            break
            return not aborted_busy
        finally:
            # 取消/异常也不得永久停在 stopping：恢复 held，stop_failed/
            # pending_stop 由后续 tick 或 shutdown 继续停止并退租。
            if entered_stopping or card.lease_state == "stopping":
                async with self._lock:
                    if (
                        card.lease is not None
                        and card.lease_state == "stopping"
                    ):
                        card.lease_state = "held"
                    self._update_state_locked()

    def _sync_error_cards_residual_locked(self, now: float) -> None:
        for card in self._cards.values():
            lease = card.lease
            if lease is None or card.lease_state != "error":
                continue
            key = self._residual_key(lease)
            if key in self._residual_leases:
                continue
            record = self._schedule_residual_lease_locked(
                lease,
                card.lease_error or "error_lease",
                card_gpu=card.gpu,
                immediate=True,
            )
            card.release_retry_at = record.retry_at
            card.release_backoff_s = record.backoff_s

    async def _retry_residual_leases(self, current: float) -> None:
        async with self._lock:
            self._sync_error_cards_residual_locked(current)
            due = [
                (key, record.lease, record.reason)
                for key, record in list(self._residual_leases.items())
                if record.retry_at is None or current >= record.retry_at
            ]
        for key, lease, reason in due:
            async with self._lock:
                record = self._residual_leases.get(key)
                if record is None:
                    continue
                if (
                    record.retry_at is not None
                    and current < record.retry_at
                ):
                    continue
            try:
                released = await self._attempt_release_lease(
                    lease, context=reason
                )
            except asyncio.CancelledError:
                raise
            if released:
                await self._clear_residual_lease(key, lease)
                continue
            async with self._lock:
                record = self._residual_leases.get(key)
                if record is None:
                    continue
                base = min(
                    max(float(self.settings.release_retry_base_s), 0.001),
                    MAX_BACKOFF_S,
                )
                backoff = (
                    record.backoff_s
                    if record.backoff_s is not None
                    else base
                )
                record.retry_at = current + backoff
                record.backoff_s = min(
                    max(backoff, base) * 2, MAX_BACKOFF_S
                )
                record.attempts += 1
                card = (
                    self._cards.get(record.card_gpu)
                    if record.card_gpu is not None
                    else None
                )
                if (
                    card is not None
                    and self._lease_identity_matches(
                        card, lease.lease_id, lease.epoch
                    )
                    and card.lease_state == "error"
                ):
                    card.release_retry_at = record.retry_at
                    card.release_backoff_s = record.backoff_s
                self._update_state_locked()

    # ------------------------------------------------------------------ tick
    async def tick(self, now: float | None = None) -> dict:
        if not self.settings.enabled:
            async with self._lock:
                self._state = "disabled"
            return self.snapshot()
        if not self._write_allowed():
            # 写闸门不可用：仅做只读配置刷新与内存活动过期清理，
            # 不调用租约/容器/Agent 任何写或副作用动作。
            async with self._tick_lock:
                await self.refresh_config()
                current = (
                    self._now() if now is None else float(now)
                )
                await self._expire_stale_requests(current)
                async with self._lock:
                    self._update_state_locked()
            return self.snapshot()
        async with self._tick_lock:
            await self.refresh_config()
            current = self._now() if now is None else float(now)
            await self._expire_stale_requests(current)

            for card in list(self._cards.values()):
                await self._tick_card_lease(card, current)

            # 重试停止失败的槽位（先 v6 再 vl，与整卡回收顺序一致）。
            for card in list(self._cards.values()):
                for engine in IDLE_STOP_ENGINE_ORDER:
                    slot = card.slot(engine)
                    if (
                        slot.state == "stop_failed"
                        and slot.retry_at is not None
                        and current >= slot.retry_at
                    ):
                        await self._run_stop_slot(
                            card, engine, retrying=True
                        )

            # 残余租约（error/孤儿/清理失败）持续退避重试释放。
            await self._retry_residual_leases(current)

            # warm 卡自愈/回滚：外部 stop（批量一次容器状态快照）、周期性并发
            # 健康探测；warm_release 关闭、yield、配置失效时清理。
            await self._reconcile_warm_cards(
                list(self._cards.values()), current
            )

            # 整卡空闲回收：warm_release 开启时只退租不停容器；否则旧卸载语义。
            for card in list(self._cards.values()):
                await self._maybe_idle_stop_card(card, current)

            # 卡上无实例/加载中后按 GPU 显存达标退租。
            for card in list(self._cards.values()):
                await self._maybe_release_card(card, current)

            async with self._lock:
                self._update_state_locked()
        return self.snapshot()

    async def _expire_stale_requests(self, now: float) -> None:
        stale_s = float(self.settings.activity_stale_s)
        async with self._lock:
            expired = [
                key
                for key, seen in self._request_seen.items()
                if now - seen >= stale_s
            ]
            for engine, request_id in expired:
                key = (engine, request_id)
                gpu = self._request_slots.pop(key, None)
                self._request_seen.pop(key, None)
                if gpu is not None:
                    card = self._cards.get(gpu)
                    if card is not None:
                        card.slot(engine).active_rids.discard(request_id)

    async def _tick_card_lease(
        self, card: CardState, now: float
    ) -> None:
        async with self._lock:
            lease = card.lease
            if lease is None or card.lease_state not in (
                "held",
                "stopping",
                "releasing",
            ):
                return
            expires_at = float(lease.expires_at)
        if now >= expires_at:
            await self._handle_lease_lost(card, "lease_expired")
            return

        async with self._lock:
            renew_at = card.renew_at
            renew_retry_at = card.renew_retry_at
        if renew_at is None or now < renew_at:
            return
        if renew_retry_at is not None and now < renew_retry_at:
            return

        try:
            renewed = await self._lease_client.renew(lease)
        except LeaseProtocolError:
            await self._handle_lease_lost(card, "renew_protocol_error")
            return
        except LeaseError as exc:
            status = getattr(exc, "status", None)
            if status in LOST_HTTP_STATUSES:
                await self._handle_lease_lost(
                    card, f"renew_failed_http_{status}"
                )
            else:
                async with self._lock:
                    if self._lease_identity_matches(
                        card, lease.lease_id, lease.epoch
                    ):
                        card.lease_error = _sanitize(
                            f"renew_error_http_{status}"
                            if status is not None
                            else str(exc)
                        )
                        card.renew_retry_at = (
                            now
                            + float(self.settings.stop_retry_base_s)
                        )
            return
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络错误保留租约重试
            async with self._lock:
                if self._lease_identity_matches(
                    card, lease.lease_id, lease.epoch
                ):
                    card.lease_error = _sanitize(
                        f"{type(exc).__name__}: {exc}"
                    )
                    card.renew_retry_at = (
                        now + float(self.settings.stop_retry_base_s)
                    )
            return

        if not isinstance(renewed, LeaseInfo) or (
            renewed.lease_id != lease.lease_id
            or renewed.epoch != lease.epoch
        ):
            await self._handle_lease_lost(card, "renew_identity_mismatch")
            return

        async with self._lock:
            if (
                card.lease_state in ("held", "stopping", "releasing")
                and self._lease_identity_matches(
                    card, lease.lease_id, lease.epoch
                )
            ):
                card.lease = renewed
                card.lease_error = None
                card.renew_at = self._compute_renew_at(renewed)
                card.renew_retry_at = None
                self._update_state_locked()

    def _finalize_cleaning_locked(self, card: CardState) -> None:
        if card.lease_state != "cleaning" or card.lease is not None:
            return
        if (
            card.acquire_task is not None
            and not card.acquire_task.done()
        ):
            return
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state != "stopped":
                return
            if slot.pending_stop:
                return
            if (
                slot.load_task is not None
                and not slot.load_task.done()
            ):
                return
        card.lease_state = "idle"

    async def _container_already_stopped(
        self, name: str, exc: BaseException
    ) -> bool:
        """容器已不存在/已停止时视为停止成功，避免 already stopped 抖动失败。"""

        list_states = getattr(self._backend, "list_states", None)
        if callable(list_states):
            try:
                states = await list_states()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 查询失败时保守按未停处理
                states = None
            if isinstance(states, dict):
                state = states.get(name)
                if state is None:
                    return True
                if isinstance(state, str):
                    normalized = state.strip().lower()
                    if normalized not in RUNNING_OR_PAUSED_STATES:
                        return True
        message = str(exc).lower()
        return any(
            marker in message
            for marker in (
                "no such container",
                "already stopped",
                "is not running",
                "not running",
                "container not found",
            )
        )

    async def _stop_container_names(
        self, names: tuple[str, ...]
    ) -> tuple[tuple[str, ...], str | None]:
        for index, name in enumerate(names):
            try:
                await self._backend.stop(name)
            except asyncio.CancelledError:
                raise _StopCancelled(names[index:]) from None
            except Exception as exc:  # noqa: BLE001
                try:
                    already = await self._container_already_stopped(
                        name, exc
                    )
                except asyncio.CancelledError:
                    raise _StopCancelled(names[index:]) from None
                if already:
                    continue
                return (
                    names[index:],
                    _sanitize(f"{type(exc).__name__}: {exc}"),
                )
        return (), None

    def _mark_stop_cancelled_locked(
        self, card: CardState, engine: str, remaining: tuple[str, ...]
    ) -> None:
        slot = card.slot(engine)
        base = float(self.settings.stop_retry_base_s)
        slot.state = "stop_failed"
        slot.healthy = False
        slot.pending_stop = remaining
        slot.last_error = "stopping_cancelled"
        slot.stop_backoff_s = base
        slot.retry_at = self._now() + base
        self._finalize_cleaning_locked(card)
        self._update_state_locked()

    def _mark_unstopped_engines_for_retry_locked(
        self, card: CardState, active_engines: list[str]
    ) -> None:
        """租约丢失清理被取消时，为所有未停止槽位安排可重试补停。"""

        for engine in active_engines:
            slot = card.slot(engine)
            if slot.state == "stopped":
                continue
            if (
                slot.state == "stop_failed"
                and slot.pending_stop
                and slot.retry_at is not None
            ):
                continue
            if slot.state == "waiting_lease":
                slot.state = "stopped"
                slot.healthy = False
                slot.pending_stop = ()
                slot.retry_at = None
                slot.stop_backoff_s = None
                continue
            spec = self._engine_spec(card.gpu, engine)
            names = (
                slot.pending_stop
                if slot.pending_stop
                else tuple(reversed(spec.containers))
            )
            self._mark_stop_cancelled_locked(card, engine, names)
        self._finalize_cleaning_locked(card)
        self._update_state_locked()

    async def _handle_lease_lost(
        self, card: CardState, reason: str
    ) -> None:
        async with self._lock:
            if card.lease is None:
                return
            card.generation += 1
            generation = card.generation
            lost_lease = card.lease
            if lost_lease is not None:
                self._residual_leases.pop(
                    self._residual_key(lost_lease), None
                )
            card.lease = None
            card.pending_ensure.clear()
            card.yield_preserved_waiters.clear()
            card.lease_error = _sanitize(reason)
            card.last_error = "lease_lost"
            # 清理期间保持 cleaning，禁止同卡重新 acquire/加载。
            card.lease_state = "cleaning"
            card.renew_at = None
            card.renew_retry_at = None
            card.release_retry_at = None
            card.release_backoff_s = None
            load_tasks: list[asyncio.Task] = []
            active_engines: list[str] = []
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if (
                    slot.load_task is not None
                    and not slot.load_task.done()
                ):
                    load_tasks.append(slot.load_task)
                self._clear_slot_requests_locked(engine, slot)
                slot.healthy = False
                if slot.state in (
                    "ready",
                    "loading",
                    "waiting_lease",
                    "stopping",
                    "stop_failed",
                    "failed",
                ):
                    active_engines.append(engine)
            acquire_task = card.acquire_task
            card.acquire_task = None
            self._update_state_locked()

        tasks = []
        if acquire_task is not None and not acquire_task.done():
            acquire_task.cancel()
            tasks.append(acquire_task)
        for task in load_tasks:
            if not task.done():
                task.cancel()
            tasks.append(task)
        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

            for engine in active_engines:
                async with self._lock:
                    if card.generation != generation:
                        return
                    slot = card.slot(engine)
                    if slot.state == "stopped":
                        continue
                    if slot.state == "waiting_lease":
                        slot.state = "stopped"
                        slot.healthy = False
                        slot.pending_stop = ()
                        slot.retry_at = None
                        slot.stop_backoff_s = None
                        self._finalize_cleaning_locked(card)
                        self._update_state_locked()
                        continue
                    spec = self._engine_spec(card.gpu, engine)
                    names = (
                        slot.pending_stop
                        if slot.pending_stop
                        else tuple(reversed(spec.containers))
                    )
                    slot.state = "stopping"
                    slot.pending_stop = names
                    slot.healthy = False
                    self._update_state_locked()
                try:
                    remaining, error = await self._stop_container_names(
                        names
                    )
                except _StopCancelled as interrupted:
                    async with self._lock:
                        if card.generation == generation:
                            self._mark_stop_cancelled_locked(
                                card, engine, interrupted.remaining
                            )
                    raise asyncio.CancelledError()
                async with self._lock:
                    if card.generation != generation:
                        return
                    slot = card.slot(engine)
                    if error is None:
                        slot.state = "stopped"
                        slot.healthy = False
                        slot.last_error = None
                        slot.retry_at = None
                        slot.stop_backoff_s = None
                        slot.pending_stop = ()
                        slot.load_done = None
                    else:
                        base = float(self.settings.stop_retry_base_s)
                        slot.state = "stop_failed"
                        slot.healthy = False
                        slot.pending_stop = remaining
                        slot.last_error = error
                        slot.stop_backoff_s = base
                        slot.retry_at = self._now() + base
                    self._finalize_cleaning_locked(card)
                    self._update_state_locked()

            async with self._lock:
                if card.generation == generation:
                    self._finalize_cleaning_locked(card)
                    self._update_state_locked()
        except asyncio.CancelledError:
            if tasks:
                try:
                    await asyncio.shield(
                        asyncio.gather(*tasks, return_exceptions=True)
                    )
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001
                    pass
            async with self._lock:
                if card.generation == generation:
                    self._mark_unstopped_engines_for_retry_locked(
                        card, active_engines
                    )
            raise

    # ----------------------------------------------------------- stop release
    async def _read_container_states_safe(
        self,
    ) -> dict[str, str] | None:
        try:
            states = await self._backend.list_states()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 查询失败回退为停止全部容器
            return None
        if not isinstance(states, dict):
            return None
        return states

    def _running_names_for_engine(
        self, gpu: int, engine: str, states: dict[str, str] | None
    ) -> tuple[str, ...] | None:
        ordered = tuple(
            reversed(self._engine_spec(gpu, engine).containers)
        )
        if states is None:
            return None
        return tuple(
            name
            for name in ordered
            if str(states.get(name, "")).strip().lower()
            in RUNNING_STATES
        )

    async def _run_stop_slot(
        self,
        card: CardState,
        engine: str,
        *,
        retrying: bool = False,
        require_idle: bool = False,
        names_override: tuple[str, ...] | None = None,
    ) -> bool:
        slot = card.slot(engine)
        spec = self._engine_spec(card.gpu, engine)
        async with self._lock:
            if retrying:
                if slot.state != "stop_failed":
                    return False
            else:
                if slot.state != "ready":
                    return False
                if require_idle and not self._card_idle_for_stop_locked(card):
                    return False
            names = (
                names_override
                if names_override is not None
                else (
                    slot.pending_stop
                    if slot.pending_stop
                    else tuple(reversed(spec.containers))
                )
            )
            slot.state = "stopping"
            slot.pending_stop = names
            self._update_state_locked()
        try:
            remaining, error = await self._stop_container_names(names)
        except _StopCancelled as interrupted:
            async with self._lock:
                self._mark_stop_cancelled_locked(
                    card, engine, interrupted.remaining
                )
            raise asyncio.CancelledError()
        async with self._lock:
            if error is None:
                slot.state = "stopped"
                slot.healthy = False
                slot.last_error = None
                slot.retry_at = None
                slot.stop_backoff_s = None
                slot.pending_stop = ()
                slot.load_done = None
            else:
                now = self._now()
                base = float(self.settings.stop_retry_base_s)
                backoff = (
                    slot.stop_backoff_s
                    if slot.stop_backoff_s is not None
                    else base
                )
                slot.state = "stop_failed"
                slot.healthy = False
                slot.pending_stop = remaining
                slot.last_error = error
                slot.retry_at = now + backoff
                slot.stop_backoff_s = min(backoff * 2, MAX_BACKOFF_S)
            self._finalize_cleaning_locked(card)
            self._update_state_locked()
        return error is None

    async def _force_stop_slot(
        self, card: CardState, engine: str
    ) -> bool:
        slot = card.slot(engine)
        spec = self._engine_spec(card.gpu, engine)
        async with self._lock:
            if slot.state == "stopped":
                self._finalize_cleaning_locked(card)
                self._update_state_locked()
                return True
            names = (
                slot.pending_stop
                if slot.pending_stop
                else tuple(reversed(spec.containers))
            )
            slot.state = "stopping"
            slot.pending_stop = names
            self._update_state_locked()
        try:
            remaining, error = await self._stop_container_names(names)
        except _StopCancelled as interrupted:
            async with self._lock:
                self._mark_stop_cancelled_locked(
                    card, engine, interrupted.remaining
                )
            raise asyncio.CancelledError()
        async with self._lock:
            if error is None:
                slot.state = "stopped"
                slot.healthy = False
                slot.last_error = None
                slot.retry_at = None
                slot.stop_backoff_s = None
                slot.pending_stop = ()
                slot.load_done = None
            else:
                now = self._now()
                base = float(self.settings.stop_retry_base_s)
                slot.state = "stop_failed"
                slot.healthy = False
                slot.pending_stop = remaining
                slot.last_error = error
                slot.stop_backoff_s = base
                slot.retry_at = now + base
            self._finalize_cleaning_locked(card)
            self._update_state_locked()
        return error is None

    async def _maybe_release_card(
        self, card: CardState, now: float
    ) -> bool:
        async with self._lock:
            lease = card.lease
            if lease is None or card.lease_state != "held":
                return False
            if (
                card.release_retry_at is not None
                and now < card.release_retry_at
            ):
                return False
            if not self._release_preconditions_locked(card):
                return False
            lease_id = lease.lease_id
            lease_epoch = lease.epoch
            # 预留 releasing，阻止并发 ensure/共卡/新卡选择该卡。
            card.lease_state = "releasing"
            card.lease_error = None
            self._update_state_locked()

        try:
            used = await self._agent.gpu_used_mb(card.gpu)
        except asyncio.CancelledError:
            await self._rollback_release(
                card, lease_id, lease_epoch, clear_error=True
            )
            raise
        except Exception as exc:  # noqa: BLE001 - GPU 查询失败不得退租
            await self._defer_release(
                card,
                lease_id,
                lease_epoch,
                now,
                f"{type(exc).__name__}: {exc}",
                gpu_free=None,
            )
            return False

        threshold = int(self.settings.gpu_free_mb_threshold)
        gpu_free = (
            isinstance(used, int)
            and not isinstance(used, bool)
            and used <= threshold
        )

        # 锁内重新校验租约身份、槽状态、加载任务、活动与 waiter，
        # 防止等待 GPU/release 期间被新请求使用后仍退租。
        async with self._lock:
            self._last_gpu_free = gpu_free
            valid = (
                card.lease_state == "releasing"
                and self._lease_identity_matches(
                    card, lease_id, lease_epoch
                )
                and self._release_preconditions_locked(card)
            )
            if not valid:
                self._rollback_release_locked(card, lease_id, lease_epoch)
                if (
                    card.lease is not None
                    and self._lease_identity_matches(
                        card, lease_id, lease_epoch
                    )
                ):
                    card.lease_error = "release_aborted_busy"
                self._update_state_locked()
                return False
            if not gpu_free:
                self._defer_release_locked(
                    card,
                    lease_id,
                    lease_epoch,
                    now,
                    "gpu_busy",
                    gpu_free=False,
                )
                return False

        try:
            await self._lease_client.release(lease)
        except LeaseConflict:
            # 租约已不存在/已释放，本地清理即可。
            await self._clear_card_lease(
                card, lease_id, lease_epoch, error=None
            )
            return True
        except LeaseError as exc:
            status = getattr(exc, "status", None)
            if status in (404, 409, 410):
                await self._clear_card_lease(
                    card, lease_id, lease_epoch, error=None
                )
                return True
            await self._defer_release(
                card,
                lease_id,
                lease_epoch,
                now,
                f"release_error_http_{status}"
                if status is not None
                else str(exc),
                gpu_free=True,
            )
            return False
        except asyncio.CancelledError:
            await self._rollback_release(
                card, lease_id, lease_epoch, clear_error=True
            )
            raise
        except Exception as exc:  # noqa: BLE001
            await self._defer_release(
                card,
                lease_id,
                lease_epoch,
                now,
                f"{type(exc).__name__}: {exc}",
                gpu_free=True,
            )
            return False

        await self._clear_card_lease(
            card, lease_id, lease_epoch, error=None
        )
        return True

    def _rollback_release_locked(
        self, card: CardState, lease_id: str, lease_epoch: int
    ) -> None:
        if card.lease_state != "releasing":
            return
        if card.lease is None:
            card.lease_state = "idle"
        else:
            card.lease_state = "held"

    async def _rollback_release(
        self,
        card: CardState,
        lease_id: str,
        lease_epoch: int,
        *,
        clear_error: bool,
    ) -> None:
        async with self._lock:
            if card.lease_state == "releasing":
                self._rollback_release_locked(card, lease_id, lease_epoch)
                if clear_error:
                    card.lease_error = None
                self._update_state_locked()

    def _defer_release_locked(
        self,
        card: CardState,
        lease_id: str,
        lease_epoch: int,
        now: float,
        message: str,
        *,
        gpu_free: bool | None,
    ) -> None:
        if not self._lease_identity_matches(card, lease_id, lease_epoch):
            if card.lease_state == "releasing":
                card.lease_state = (
                    "idle" if card.lease is None else "held"
                )
            if gpu_free is not None:
                self._last_gpu_free = gpu_free
            self._update_state_locked()
            return
        if card.lease_state == "releasing":
            card.lease_state = "held"
        base = float(self.settings.release_retry_base_s)
        backoff = (
            card.release_backoff_s
            if card.release_backoff_s is not None
            else base
        )
        card.lease_error = _sanitize(message)
        card.release_retry_at = now + backoff
        card.release_backoff_s = min(backoff * 2, MAX_BACKOFF_S)
        if gpu_free is not None:
            self._last_gpu_free = gpu_free
        self._update_state_locked()

    async def _defer_release(
        self,
        card: CardState,
        lease_id: str,
        lease_epoch: int,
        now: float,
        message: str,
        *,
        gpu_free: bool | None,
    ) -> None:
        async with self._lock:
            self._defer_release_locked(
                card,
                lease_id,
                lease_epoch,
                now,
                message,
                gpu_free=gpu_free,
            )

    async def _clear_card_lease(
        self,
        card: CardState,
        lease_id: str,
        lease_epoch: int,
        *,
        error: str | None,
    ) -> None:
        async with self._lock:
            if self._lease_identity_matches(card, lease_id, lease_epoch):
                card.lease = None
                card.lease_state = "idle"
                card.renew_at = None
                card.renew_retry_at = None
                card.release_retry_at = None
                card.release_backoff_s = None
                card.lease_error = error
                card.last_error = None
            elif card.lease_state == "releasing":
                card.lease_state = (
                    "idle" if card.lease is None else "held"
                )
            self._update_state_locked()

    # --------------------------------------------------------------- cleanup
    async def _shutdown_release_lease(
        self, lease: LeaseInfo, context: str
    ) -> bool:
        """关闭时对残余租约做有界重试释放；404/409/410/Conflict 视为已释放。"""

        for attempt in range(3):
            try:
                released = await self._attempt_release_lease(
                    lease, context=context
                )
            except asyncio.CancelledError:
                raise
            if released:
                return True
            if attempt < 2:
                delay = min(
                    max(
                        float(self.settings.release_retry_base_s),
                        0.001,
                    )
                    * (2 ** attempt),
                    0.5,
                )
                await self._sleep(delay)
        return False

    async def _clear_shutdown_lease(
        self,
        key: tuple[str, int],
        lease: LeaseInfo,
        gpus: list[int],
    ) -> None:
        async with self._lock:
            record = self._residual_leases.pop(key, None)
            for gpu in gpus:
                card = self._cards.get(gpu)
                if card is None or not self._lease_identity_matches(
                    card, lease.lease_id, lease.epoch
                ):
                    continue
                card.lease = None
                card.lease_state = "idle"
                card.renew_at = None
                card.renew_retry_at = None
                card.release_retry_at = None
                card.release_backoff_s = None
                card.lease_error = None
                card.last_error = None
                card.acquire_task = None
                card.acquire_backoff_s = None
                card.acquire_retry_at = None
                for engine in ENGINE_ORDER:
                    slot = card.slot(engine)
                    if slot.state == "waiting_lease":
                        slot.state = "stopped"
                    if slot.state == "stopped":
                        slot.healthy = False
                        slot.pending_stop = ()
                        slot.retry_at = None
                        slot.stop_backoff_s = None
                        slot.last_error = None
            if record is not None:
                for stale in (
                    _sanitize(record.reason),
                    _sanitize(f"{record.reason}; release_failed"),
                ):
                    if self._last_error == stale:
                        self._last_error = None
            self._update_state_locked()

    async def shutdown(self) -> dict:
        self._closed = True
        if not self.settings.enabled:
            async with self._lock:
                self._state = "disabled"
            return self.snapshot()
        if not self._write_allowed():
            async with self._lock:
                self._last_error = "shutdown_write_unavailable"
                self._update_state_locked()
            return self.snapshot()

        # 跟踪/等待 in-flight adopt（中心 RTT 内关闭避免 adopted 租约泄漏）；
        # 有界等待，超时后仍继续关闭并记录。
        async with self._lock:
            has_inflight_adopt = any(
                int(card.adopting_inflight) > 0
                for card in self._cards.values()
            )
        if has_inflight_adopt:
            try:
                await asyncio.wait_for(
                    self._adopts_idle.wait(), timeout=2.0
                )
            except asyncio.TimeoutError:
                LOGGER.warning(
                    "shutdown adopt wait timeout: inflight adopt not finished"
                )
                async with self._lock:
                    self._last_error = "shutdown_adopt_timeout"
                    self._update_state_locked()

        tasks: list[asyncio.Task] = []
        for card in self._cards.values():
            if (
                card.acquire_task is not None
                and not card.acquire_task.done()
            ):
                card.acquire_task.cancel()
                tasks.append(card.acquire_task)
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if (
                    slot.load_task is not None
                    and not slot.load_task.done()
                ):
                    slot.load_task.cancel()
                    tasks.append(slot.load_task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        async with self._tick_lock:
            # 覆盖 held/stopping/releasing/error 等所有状态：先强制停容器。
            for card in sorted(
                self._cards.values(), key=lambda item: item.gpu
            ):
                for engine in ENGINE_ORDER:
                    slot = card.slot(engine)
                    async with self._lock:
                        state = slot.state
                    if state in (
                        "ready",
                        "loading",
                        "stopping",
                        "stop_failed",
                        "failed",
                    ):
                        await self._force_stop_slot(card, engine)
                    elif state == "waiting_lease":
                        async with self._lock:
                            slot.state = "stopped"
                            slot.healthy = False
                            slot.retry_at = None
                            self._update_state_locked()

            now = self._now()
            leases: dict[
                tuple[str, int], tuple[LeaseInfo, str, list[int]]
            ] = {}
            async with self._lock:
                for card in self._cards.values():
                    card.pending_ensure.clear()
                    card.yield_preserved_waiters.clear()
                    card.adopting_inflight = 0
                    card.warm = False
                    card.warm_evicting = False
                    card.warm_memory_pending = False
                    card.warm_health_next_at = None
                    for engine in ENGINE_ORDER:
                        self._clear_slot_requests_locked(
                            engine, card.slot(engine)
                        )
                self._sync_error_cards_residual_locked(now)
                for card in sorted(
                    self._cards.values(), key=lambda item: item.gpu
                ):
                    if card.lease is None:
                        continue
                    key = self._residual_key(card.lease)
                    context = card.lease_error or card.lease_state or "shutdown"
                    if key in leases:
                        leases[key][2].append(card.gpu)
                    else:
                        leases[key] = (card.lease, context, [card.gpu])
                for key, record in self._residual_leases.items():
                    if key in leases:
                        lease, context, gpus = leases[key]
                        if record.card_gpu is not None and record.card_gpu not in gpus:
                            gpus.append(record.card_gpu)
                        leases[key] = (lease, context, gpus)
                    else:
                        gpus = (
                            [record.card_gpu]
                            if record.card_gpu is not None
                            else []
                        )
                        leases[key] = (record.lease, record.reason, gpus)
                self._update_state_locked()

            for key, (lease, context, gpus) in leases.items():
                released = await self._shutdown_release_lease(
                    lease, context
                )
                if released:
                    await self._clear_shutdown_lease(key, lease, gpus)
                    continue
                message = _sanitize(f"{context}; release_failed")
                async with self._lock:
                    record = self._residual_leases.get(key)
                    if record is None:
                        record = self._schedule_residual_lease_locked(
                            lease,
                            message,
                            card_gpu=gpus[0] if gpus else None,
                        )
                    for gpu in gpus:
                        card = self._cards.get(gpu)
                        if card is None or not self._lease_identity_matches(
                            card, lease.lease_id, lease.epoch
                        ):
                            continue
                        card.lease = lease
                        card.lease_state = "error"
                        card.lease_error = message
                        card.release_retry_at = record.retry_at
                        card.release_backoff_s = record.backoff_s
                    self._last_error = message
                    self._update_state_locked()

            async with self._lock:
                self._update_state_locked()
        return self.snapshot()

    async def aclose(self) -> None:
        if not self._closed:
            try:
                await self.shutdown()
            except Exception:  # noqa: BLE001 - 关闭清理尽力而为
                pass
        tasks: list[asyncio.Task] = []
        for card in self._cards.values():
            if card.acquire_task is not None and not card.acquire_task.done():
                tasks.append(card.acquire_task)
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if (
                    slot.load_task is not None
                    and not slot.load_task.done()
                ):
                    tasks.append(slot.load_task)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._http_client is not None and self._owns_http:
            await self._http_client.aclose()
            self._http_client = None

    # ------------------------------------------------------------ heartbeat
    def _card_model_available_locked(self, card: CardState) -> bool:
        if (
            not self.settings.enabled
            or self._closed
            or not self._write_allowed()
        ):
            return False
        if card.yielded or card.warm_evicting or card.warm_memory_pending:
            return False
        if int(card.adopting_inflight) > 0:
            return False
        if card.warm and card.lease_state in ("acquiring", "adopting"):
            return False
        if card.lease_state in (
            "releasing",
            "cleaning",
            "error",
            "stopping",
            "stop_failed",
        ):
            return False
        if card.release_retry_at is not None:
            return False
        for engine in ENGINE_ORDER:
            if card.slot(engine).state in (
                "stopping",
                "stop_failed",
                "failed",
            ):
                return False
        return True

    def _slot_pending_waits_locked(
        self, card: CardState, engine: str
    ) -> list[float]:
        slot = card.slot(engine)
        values = [
            float(value)
            for value in slot.pending_placements.values()
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        ]
        for value in card.pending_ensure.get(engine, {}).values():
            if (
                isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            ):
                values.append(float(value))
        return values

    def _oldest_wait_s(self, starts: list[float], now: float) -> float:
        if not starts:
            return 0.0
        value = max(0.0, now - min(starts))
        if not math.isfinite(value):
            return 0.0
        return round(float(value), 3)

    def heartbeat_payload(self) -> dict:
        """构造中心模型级心跳负载（严格类型；配置未拉取时 models=[]）。"""

        now = self._now()
        cards = [
            self._cards[gpu] for gpu in sorted(self._cards)
        ]
        # 多单卡租约场景：顶层 lease_id/epoch 固定空串/0（中心明确允许且推荐，
        # 每个卡的租约身份在 models 之外不冒充域级租约）。
        lease_id = ""
        lease_epoch = 0

        active_jobs = 0
        placement_pending = 0
        all_starts: list[float] = []
        for card in cards:
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                active_jobs += int(slot.active)
                placement_pending += len(slot.pending_placements)
                all_starts.extend(
                    float(value)
                    for value in slot.pending_placements.values()
                    if isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                )
                all_starts.extend(
                    float(value)
                    for value in card.pending_ensure.get(
                        engine, {}
                    ).values()
                    if isinstance(value, (int, float))
                    and not isinstance(value, bool)
                    and math.isfinite(float(value))
                )
        for engine in ENGINE_ORDER:
            all_starts.extend(
                float(value)
                for value in self._waiter_since.get(engine, [])
                if isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            )
        queue_depth = int(
            placement_pending
            + sum(max(0, int(v)) for v in self._waiters.values())
        )
        oldest_wait_s = self._oldest_wait_s(all_starts, now)

        loaded_models = [
            engine
            for engine in ENGINE_ORDER
            if any(
                card.slot(engine).state == "ready" for card in cards
            )
        ]

        models: list[dict] = []
        for engine in ENGINE_ORDER:
            for gpu in self._allowed_gpus(engine):
                card = self._cards.get(gpu)
                if card is None:
                    continue
                slot = card.slot(engine)
                loaded = slot.state == "ready"
                starts = self._slot_pending_waits_locked(card, engine)
                models.append(
                    {
                        "model": engine,
                        "group_id": card.group_id,
                        "active": int(slot.active),
                        "queue": int(
                            len(slot.pending_placements)
                            + len(card.pending_ensure.get(engine, {}))
                        ),
                        "oldest_wait_s": self._oldest_wait_s(starts, now),
                        "workers": 1,
                        "available": bool(
                            self._card_model_available_locked(card)
                        ),
                        "loaded": bool(loaded),
                        "actual_gpus": [int(gpu)] if loaded else [],
                        "placement_adopt": 1,
                        "center_placement": 1,
                    }
                )
        return {
            "domain": "PADDLEOCR",
            "lease_id": lease_id,
            "epoch": int(lease_epoch),
            "active_jobs": int(max(0, active_jobs)),
            "queue_depth": int(max(0, queue_depth)),
            "oldest_wait_s": float(oldest_wait_s),
            "loaded_models": loaded_models,
            "gpu_usage": {},
            "models": models,
        }

    build_heartbeat_payload = heartbeat_payload

    @staticmethod
    def _normalize_yield_entry(entry) -> dict | None:
        if not isinstance(entry, dict):
            return None

        def require_str(
            name: str, *, nonempty: bool = True, max_len: int = 256
        ):
            value = entry.get(name)
            if not isinstance(value, str):
                return None
            if nonempty and not value:
                return None
            if len(value) > max_len:
                return None
            if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
                return None
            return value

        server_id = require_str("server_id", max_len=256)
        lease_id = require_str("lease_id", max_len=256)
        domain = require_str("domain", max_len=64)
        group_id = require_str("group_id", max_len=128)
        yield_to = require_str("yield_to", nonempty=False, max_len=256)
        reason = require_str("reason", nonempty=False, max_len=256)
        if None in (
            server_id,
            lease_id,
            domain,
            group_id,
            yield_to,
            reason,
        ):
            return None
        gpu = entry.get("gpu")
        if isinstance(gpu, bool) or not isinstance(gpu, int) or gpu < 0:
            return None
        epoch = entry.get("epoch")
        if (
            isinstance(epoch, bool)
            or not isinstance(epoch, int)
            or epoch < 0
        ):
            return None
        raw_gpus = entry.get("gpus")
        if (
            not isinstance(raw_gpus, list)
            or not raw_gpus
            or len(raw_gpus) > 64
        ):
            return None
        gpus: list[int] = []
        for item in raw_gpus:
            if (
                isinstance(item, bool)
                or not isinstance(item, int)
                or item < 0
                or item in gpus
            ):
                return None
            gpus.append(item)
        return {
            "server_id": server_id,
            "gpu": gpu,
            "lease_id": lease_id,
            "epoch": epoch,
            "domain": domain.strip().upper(),
            "group_id": group_id,
            "gpus": gpus,
            "yield_to": yield_to,
            "reason": reason,
        }

    def _record_yield_error(self, code: str) -> None:
        self._yield_error = _sanitize(code)
        LOGGER.warning("yield_leases rejected: %s", self._yield_error)

    @staticmethod
    def _clear_card_yield(card: CardState) -> None:
        card.yielded = False
        card.yield_info = None
        card.yield_lease_id = None
        card.yield_epoch = None
        card.yield_to = None
        card.yield_reason = None
        card.yield_preserved_waiters.clear()

    def _clear_engine_pending_ensure_locked(
        self, card: CardState, engine: str
    ) -> None:
        mapping = card.pending_ensure.pop(engine, None)
        if not mapping:
            return
        other_keys: set[object] = set()
        for other_engine, other in card.pending_ensure.items():
            if other_engine != engine:
                other_keys.update(other.keys())
        for key in mapping:
            if key not in other_keys:
                card.yield_preserved_waiters.discard(key)

    def _mark_card_waiters_preserved_locked(
        self, card: CardState
    ) -> None:
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state in ("ready", "loading", "waiting_lease"):
                for key in card.pending_ensure.get(engine, {}):
                    card.yield_preserved_waiters.add(key)
            else:
                # yielded 卡不再新加载/重试；不可服务槽位上的 waiter 清理，
                # 避免其永久阻塞退租/让路清除。
                self._clear_engine_pending_ensure_locked(card, engine)

    def _card_locally_idle_for_yield_clear_locked(
        self, card: CardState
    ) -> bool:
        """本地卡已释放/空闲/停止且无任何引用，才允许清除 yielded。"""

        if card.lease is not None or card.lease_state != "idle":
            return False
        if self._card_pending_work_locked(card):
            return False
        for engine in ENGINE_ORDER:
            slot = card.slot(engine)
            if slot.state != "stopped":
                return False
            if (
                slot.active != 0
                or slot.active_rids
                or slot.proxy_active != 0
                or slot.placement_active
                or slot.pending_placements
            ):
                return False
            if (
                slot.load_task is not None
                and not slot.load_task.done()
            ):
                return False
        return True

    def apply_yield_leases(self, response) -> bool:
        """消费心跳响应中的 yield_leases 并更新每卡让路状态。

        - 缺失字段或 None：保持当前让路状态；
        - list：按全量集合更新（未命中/不匹配的旧让路仅在本地空闲后清除）；
        - 非 list / 非法元素 / 超长：保守保持当前状态并记录脱敏错误，不抛异常。
        """

        if not isinstance(response, dict):
            self._record_yield_error("yield_response_not_object")
            return False
        if "yield_leases" not in response or response.get(
            "yield_leases"
        ) is None:
            self._yield_error = None
            return True
        raw_entries = response.get("yield_leases")
        if not isinstance(raw_entries, list):
            self._record_yield_error("yield_leases_not_list")
            return False
        if len(raw_entries) > 256:
            self._record_yield_error("yield_leases_too_many")
            return False
        entries: list[dict] = []
        for item in raw_entries:
            normalized = self._normalize_yield_entry(item)
            if normalized is None:
                self._record_yield_error("yield_leases_invalid_entry")
                return False
            entries.append(normalized)
        allowed_server = (self._allowed.server_id or "").strip()
        matched: dict[int, dict] = {}
        preserve_cards: set[int] = set()
        server_error: str | None = None
        for entry in entries:
            if entry["domain"] != "PADDLEOCR":
                continue
            gpu = entry["gpu"]
            card = self._cards.get(gpu)
            if card is None:
                continue
            if entry["gpus"] != [gpu]:
                continue
            if entry["group_id"] != card.group_id:
                continue
            lease = card.lease
            if lease is not None:
                lease_server = (lease.server_id or "").strip()
                if not lease_server:
                    preserve_cards.add(gpu)
                    server_error = (
                        server_error or "yield_server_unverifiable"
                    )
                    continue
                if allowed_server and allowed_server != lease_server:
                    preserve_cards.add(gpu)
                    server_error = server_error or "yield_server_mismatch"
                    continue
                if entry["server_id"] != lease_server:
                    preserve_cards.add(gpu)
                    server_error = server_error or "yield_server_mismatch"
                    continue
                if (
                    entry["lease_id"] != lease.lease_id
                    or entry["epoch"] != lease.epoch
                ):
                    continue
                matched[gpu] = entry
            else:
                if not allowed_server:
                    preserve_cards.add(gpu)
                    server_error = (
                        server_error or "yield_server_unverifiable"
                    )
                    continue
                if entry["server_id"] != allowed_server:
                    preserve_cards.add(gpu)
                    server_error = server_error or "yield_server_mismatch"
                    continue
                matched[gpu] = entry
        for card in self._cards.values():
            entry = matched.get(card.gpu)
            if entry is not None and card.gpu not in preserve_cards:
                card.yielded = True
                card.yield_info = dict(entry)
                card.yield_lease_id = entry["lease_id"]
                card.yield_epoch = entry["epoch"]
                card.yield_to = entry["yield_to"]
                card.yield_reason = entry["reason"]
                self._mark_card_waiters_preserved_locked(card)
                continue
            if card.yielded:
                if card.gpu in preserve_cards:
                    self._mark_card_waiters_preserved_locked(card)
                    continue
                if self._card_locally_idle_for_yield_clear_locked(card):
                    self._clear_card_yield(card)
                else:
                    self._mark_card_waiters_preserved_locked(card)
        if server_error is not None:
            self._record_yield_error(server_error)
            return False
        self._yield_error = None
        return True

    def record_yield_error(self, error: str | None = None) -> None:
        if error is None:
            self._yield_error = None
        else:
            self._record_yield_error(error)

    @property
    def yield_error(self) -> str | None:
        return self._yield_error

    def record_heartbeat(self, error: str | None = None) -> None:
        """记录脱敏心跳结果；错误只保留稳定类型/码，不影响主流程。"""

        if error is None:
            self._heartbeat_error = None
            self._heartbeat_ok_at = self._now()
        else:
            self._heartbeat_error = _sanitize(error)

    @property
    def heartbeat_error(self) -> str | None:
        return self._heartbeat_error

    def pa_health_snapshot(self) -> dict:
        """本机 5562 入口 /health：满足中心 BFF 观测，不泄漏租约/令牌/错误。"""

        hb = self.heartbeat_payload()
        snap = self.health_snapshot()
        engines_snapshot = snap.get("engines") or {}
        engines: dict[str, dict] = {}
        for engine in ENGINE_ORDER:
            slot_summaries = [
                card.slot(engine) for card in self._cards.values()
            ]
            ready = any(slot.state == "ready" for slot in slot_summaries)
            source = engines_snapshot.get(engine) or {}
            engines[engine] = {
                "ready": bool(ready),
                "state": str(source.get("state") or "idle"),
            }
        serving = int(max(0, hb["active_jobs"]))
        waiting = int(max(0, hb["queue_depth"]))
        oldest = float(hb["oldest_wait_s"]) if waiting > 0 else 0.0
        if not math.isfinite(oldest) or oldest < 0:
            oldest = 0.0
        return {
            "ok": True,
            "gateway": CONTROLLER_VERSION,
            "domain": "PADDLEOCR",
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
            "controller": {
                "ok": True,
                "state": str(snap.get("state") or "idle"),
            },
            "engines": engines,
            "engines_state": "known",
            "serving": serving,
            "waiting": waiting,
            "oldest_wait_s": oldest,
        }

    # -------------------------------------------------------------- snapshot
    def _engine_summary(self, engine: str, *, detailed: bool) -> dict:
        slots = [
            card.slot(engine) for card in self._cards.values()
        ]
        loaded = any(slot.state == "ready" for slot in slots)
        pending = any(
            slot.state in ("waiting_lease", "loading") for slot in slots
        ) or any(
            card.lease_state == "acquiring"
            for card in self._cards.values()
        )
        if loaded:
            state = "ready"
        elif pending:
            state = "loading"
        else:
            state = "idle"
        summary = {
            "state": state,
            "loaded": loaded,
            "waiters": self._waiters[engine],
            "inflight": self._engine_inflight_locked(engine),
            "idle_deadline": None,
            "stop_pending": any(
                slot.state in ("stopping", "stop_failed")
                for slot in slots
            ),
            "warmup_until": None,
        }
        if detailed:
            errors = [
                slot.last_error
                for slot in slots
                if slot.last_error
            ]
            summary["last_error"] = errors[0] if errors else None
        return summary

    def _card_summary(self, card: CardState) -> dict:
        lease = card.lease
        return {
            "gpu": card.gpu,
            "group_id": card.group_id,
            "lease_state": card.lease_state,
            "lease_id": lease.lease_id if lease is not None else None,
            "epoch": lease.epoch if lease is not None else None,
            "expires_at": (
                lease.expires_at if lease is not None else None
            ),
            "yielded": bool(card.yielded),
            "warm": bool(card.warm),
            "warm_memory_pending": bool(card.warm_memory_pending),
            "yield_info": (
                dict(card.yield_info)
                if isinstance(card.yield_info, dict)
                else None
            ),
            "yield_lease_id": card.yield_lease_id,
            "yield_epoch": card.yield_epoch,
            "yield_to": card.yield_to,
            "yield_reason": card.yield_reason,
            "vl": card.vl.summary(),
            "v6": card.v6.summary(),
            "last_error": card.last_error,
            "lease_error": card.lease_error,
        }

    def _leases_summary(self) -> list[dict]:
        leases: list[dict] = []
        for card in sorted(
            self._cards.values(), key=lambda item: item.gpu
        ):
            lease = card.lease
            if lease is None:
                continue
            leases.append(
                {
                    "gpu": card.gpu,
                    "group_id": lease.group_id,
                    "lease_id": lease.lease_id,
                    "epoch": lease.epoch,
                    "server_id": lease.server_id,
                    "gpus": list(lease.gpus),
                    "workers": lease.workers,
                    "expires_at": lease.expires_at,
                }
            )
        return leases

    def _config_summary(self) -> dict:
        return {
            "server_id": self._allowed.server_id,
            "epoch": self._allowed.epoch,
            "revision": self._allowed.revision,
            "allowed": {
                "vl": list(self._allowed_gpus("vl")),
                "v6": list(self._allowed_gpus("v6")),
            },
            "last_error": self._config_error,
            "updated_at": self._allowed.updated_at,
        }

    def _earliest_release_retry(self) -> str | None:
        values = [
            card.release_retry_at
            for card in self._cards.values()
            if card.release_retry_at is not None
        ]
        values.extend(
            record.retry_at
            for record in self._residual_leases.values()
            if record.retry_at is not None
        )
        if not values:
            return None
        return _iso_from_epoch(min(values))

    def _snapshot_locked(self) -> dict:
        return self._build_snapshot(detailed=True)

    def snapshot(self) -> dict:
        return self._build_snapshot(detailed=True)

    def _aggregate_last_error(self) -> str | None:
        if self._last_error:
            return self._last_error
        if self._config_error:
            return self._config_error
        for card in sorted(
            self._cards.values(), key=lambda item: item.gpu
        ):
            if card.last_error:
                return card.last_error
            if card.lease_error:
                return card.lease_error
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if slot.last_error:
                    return slot.last_error
        return None

    def _build_snapshot(self, *, detailed: bool) -> dict:
        engines = {
            engine: self._engine_summary(engine, detailed=detailed)
            for engine in ENGINE_ORDER
        }
        vl_inflight = self._engine_inflight_locked("vl")
        v6_inflight = self._engine_inflight_locked("v6")
        payload = {
            "state": self._state,
            "enabled": self.settings.enabled,
            "dry_run": self.settings.dry_run,
            "takeover": self.settings.takeover,
            "write_operations_available": self._write_allowed(),
            "lease": None,
            "engines": engines,
            "inflight": {
                "total": vl_inflight + v6_inflight,
                "vl": vl_inflight,
                "v6": v6_inflight,
            },
            "ensure_waiters": sum(self._waiters.values()),
            "operation": None,
            "recovery_until": None,
            "last_error": self._aggregate_last_error(),
            "yield_error": self._yield_error,
            "gpu_free": self._last_gpu_free,
            "release_retry_at": self._earliest_release_retry(),
            "startup_retry_at": None,
            "startup_pending": False,
            "owner_verified": False,
        }
        if detailed:
            payload.update(
                {
                    "cards": [
                        self._card_summary(card)
                        for card in sorted(
                            self._cards.values(),
                            key=lambda item: item.gpu,
                        )
                    ],
                    "leases": self._leases_summary(),
                    "config": self._config_summary(),
                }
            )
        return payload

    def health_snapshot(self) -> dict:
        """免鉴权健康快照：聚合引擎状态，不含卡/租约标识与配置详情。"""

        engines = {
            engine: self._engine_summary(engine, detailed=False)
            for engine in ENGINE_ORDER
        }
        vl_inflight = self._engine_inflight_locked("vl")
        v6_inflight = self._engine_inflight_locked("v6")
        return {
            "state": self._state,
            "enabled": self.settings.enabled,
            "dry_run": self.settings.dry_run,
            "takeover": self.settings.takeover,
            "write_operations_available": self._write_allowed(),
            "lease_held": any(
                card.lease is not None
                for card in self._cards.values()
            ),
            "engines": engines,
            "inflight": {
                "total": vl_inflight + v6_inflight,
                "vl": vl_inflight,
                "v6": v6_inflight,
            },
            "gpu_free": self._last_gpu_free,
            "startup_pending": False,
            "owner_verified": False,
        }
