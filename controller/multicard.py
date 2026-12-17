"""多卡按需控制器核心。

每张物理卡一个独立单卡租约（``group_id = "paddleocr-gpu-<gpu>"``），
每卡最多 1 个 VL + 1 个 v6 实例，可共卡；按需加载、空闲回收，
只有实例全部停止且 GPU 显存达标后才释放该卡租约。
"""

from __future__ import annotations

import asyncio
import inspect
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Protocol, runtime_checkable
from urllib.parse import urlsplit

import httpx

from controller.card_cleanup import CardCleaner, CardCleanupError
from controller.center_config import AllowedConfig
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

ENGINE_ORDER = ("vl", "v6")
ALLOWED_TOUCH_PHASES = frozenset({"start", "heartbeat", "end"})
REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
LOST_HTTP_STATUSES = frozenset({401, 403, 404, 409, 410})
RUNNING_STATES = frozenset({"running", "restarting"})
CONTAINER_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
POLL_INTERVAL_S = 0.02
HEALTH_POLL_INTERVAL_S = 1.0
HEALTH_HTTP_TIMEOUT_S = 5.0
DOCKER_CMD_TIMEOUT_S = 60.0
MAX_ERROR_LEN = 200
MAX_BACKOFF_S = 60.0


class NoAllowedGpuError(ServiceError):
    code = "no_allowed_gpu"


class CapacityWaitTimeoutError(ServiceError):
    code = "capacity_timeout"


class ContainerBackendError(ServiceError):
    code = "container_backend_error"


class StartupFailedError(ServiceError):
    code = "startup_failed"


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
        # 请求的预约/转发阶段，容量按两者较大值计算，避免同一请求重复计数。
        return max(len(self.active_rids), self.proxy_active)

    def summary(self) -> dict:
        return {
            "state": self.state,
            "loaded": self.loaded,
            "healthy": bool(self.healthy),
            "active": self.active,
            "active_requests": len(self.active_rids),
            "proxy_active": self.proxy_active,
            "last_error": self.last_error,
        }


@dataclass(frozen=True)
class ProxySelection:
    """代理选中实例：``epoch`` 绑定槽位代次，供释放时校验匹配。"""

    engine: str
    gpu: int
    epoch: int
    slot: "EngineSlot" = field(repr=False, compare=False)

    def __getattr__(self, name: str):
        if name.startswith("__"):
            raise AttributeError(name)
        return getattr(self.slot, name)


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
                group_id=f"paddleocr-gpu-{gpu}",
                vl=EngineSlot("vl", gpu),
                v6=EngineSlot("v6", gpu),
            )
            for gpu in sorted(card_specs.cards)
        }
        self._waiters = {engine: 0 for engine in ENGINE_ORDER}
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

    def _release_preconditions_locked(self, card: CardState) -> bool:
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
            ):
                return False
        if any(self._waiters[engine] > 0 for engine in ENGINE_ORDER):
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
            card.lease_state == "acquiring"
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
            len(card.slot(engine).active_rids)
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
        self, engine: str, request_id: str
    ) -> EngineSlot | None:
        key = (engine, request_id)
        existing_gpu = self._request_slots.get(key)
        if existing_gpu is not None:
            card = self._cards.get(existing_gpu)
            if card is not None:
                slot = card.slot(engine)
                if (
                    slot.state == "ready"
                    and card.lease is not None
                    and card.lease_state == "held"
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
            if card.lease is None or card.lease_state != "held":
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
        self, engine: str, request_id: str, slot: EngineSlot
    ) -> None:
        """统一登记/刷新 active request_id，校验卡 lease、实例状态与容量。"""

        card = self._cards.get(slot.gpu)
        if (
            card is None
            or card.slot(engine) is not slot
            or slot.state != "ready"
            or card.lease is None
            or card.lease_state != "held"
        ):
            raise EngineNotLoadedError(
                "引擎未加载或正在停止，请重新 ensure"
            )
        key = (engine, request_id)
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

        async with self._lock:
            self._waiters[engine] += 1
        deadline = self._now() + wait_s
        try:
            while True:
                async with self._lock:
                    if self._closed:
                        raise ServiceDisabledError("控制器已关闭")
                    slot = self._find_ready_capacity_slot_locked(
                        engine, request_id
                    )
                    if slot is not None:
                        self._register_request_locked(
                            engine, request_id, slot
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

                    if self._now() >= deadline:
                        if self._has_pending_engine_locked(engine):
                            raise EngineLoadTimeoutError("等待引擎加载超时")
                        if not allowed:
                            raise NoAllowedGpuError("没有允许的 GPU")
                        raise CapacityWaitTimeoutError("等待引擎容量超时")
                await self._sleep(POLL_INTERVAL_S)
        finally:
            async with self._lock:
                self._waiters[engine] = max(
                    0, self._waiters[engine] - 1
                )
                self._update_state_locked()

    def _ensure_instances_locked(self, engine: str, wait_s: int) -> None:
        allowed = self._allowed_gpus(engine)
        if not allowed:
            return
        allowed_set = set(allowed)
        demand = (
            self._engine_active_allowed_locked(engine, allowed)
            + self._waiters[engine]
        )
        needed = min(len(allowed), max(1, demand))
        provided = 0
        for card in self._cards.values():
            if card.gpu not in allowed_set:
                continue
            slot = card.slot(engine)
            if slot.state not in ("waiting_lease", "loading", "ready"):
                continue
            if card.lease_state in ("held", "acquiring"):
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
            if card is None:
                continue
            if card.lease_state not in ("held", "acquiring"):
                continue
            if card.lease is None and card.lease_state != "acquiring":
                continue
            if card.lease_state == "held" and card.lease is None:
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

    def _card_clean_for_new_lease_locked(self, card: CardState) -> bool:
        """新领租约前两引擎槽必须都已停止且无残留/加载中任务。"""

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
            ):
                return False
        return True

    def _pick_new_card_locked(
        self, engine: str, allowed: tuple[int, ...], wait_s: int
    ) -> EngineSlot | None:
        now = self._now()
        for gpu in allowed:
            card = self._cards.get(gpu)
            if card is None:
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
            if not self._card_clean_for_new_lease_locked(card):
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
                self._run_card_acquire(card, wait_s)
            )
            self._spawn_slot_load_locked(
                card, engine, card.acquire_task
            )
            return slot
        return None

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
        """清卡失败/取消后尝试释放刚拿到的租约；释放失败则卡进入 error 不可复用。"""

        release_failed = False
        try:
            await self._lease_client.release(lease)
        except asyncio.CancelledError:
            release_failed = True
        except LeaseConflict:
            # 中心侧租约已不存在/已释放，按成功丢弃处理。
            await self._fail_card_acquire(card, message)
            return
        except LeaseError as exc:
            status = getattr(exc, "status", None)
            if status in (404, 409):
                await self._fail_card_acquire(card, message)
                return
            release_failed = True
        except Exception:  # noqa: BLE001 - 脱敏处理
            release_failed = True
        if not release_failed:
            await self._fail_card_acquire(card, message)
            return
        now = self._now()
        async with self._lock:
            backoff = self._next_acquire_backoff_locked(card)
            retry_at = now + backoff
            card.lease = lease
            card.lease_state = "error"
            card.lease_error = _sanitize(f"{message}; release_failed")
            card.last_error = _sanitize(message)
            card.acquire_task = None
            card.acquire_retry_at = retry_at
            for engine in ENGINE_ORDER:
                slot = card.slot(engine)
                if slot.state == "waiting_lease":
                    slot.state = "stopped"
                if slot.state == "stopped":
                    slot.healthy = False
                    slot.last_error = card.lease_error
                    slot.retry_at = retry_at
            self._update_state_locked()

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
        self, card: CardState, wait_s: int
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
                try:
                    await self._lease_client.release(lease)
                except Exception:  # noqa: BLE001
                    pass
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

        # 拿到租约后、启动容器前必须先确认/清空目标 GPU。
        # 共卡加载第二个引擎复用已 held 的卡，不会再走此路径。
        async with self._lock:
            still_acquiring = card.lease_state == "acquiring"
        if still_acquiring:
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
                    card.lease = lease
                    card.lease_state = "held"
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
                    self._update_state_locked()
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
            try:
                await self._lease_client.release(orphan_lease)
            except Exception:  # noqa: BLE001
                pass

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
        self, engine: str, *, wait_s: float = 0.0
    ) -> ProxySelection | None:
        """前端代理选择最少 active 且未满的实例，并登记代理转发占用。

        返回值携带 ``epoch``（槽位实例代次）与槽位快照；释放时必须带同一
        ``epoch``，避免租约丢失/重载后旧请求误减新实例的同槽计数。
        """

        if engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {engine}")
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
                    if card.lease is None or card.lease_state != "held":
                        continue
                    slot = card.slot(engine)
                    if slot.state != "ready":
                        continue
                    # 5562 网关契约：先 ensure 预约再代理转发；每个 ensure
                    # 预约最多对应一个 proxy_active，未预约的直连代理不分配。
                    if len(slot.active_rids) <= slot.proxy_active:
                        continue
                    projected = max(
                        len(slot.active_rids), slot.proxy_active + 1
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
                    slot.last_activity = self._now()
                    epoch = slot.proxy_epoch
                    self._update_state_locked()
                    return ProxySelection(
                        engine=engine,
                        gpu=slot.gpu,
                        epoch=epoch,
                        slot=slot,
                    )
            if self._now() >= deadline:
                return None
            await self._sleep(POLL_INTERVAL_S)

    def _release_proxy_locked(
        self, engine: str, gpu: int, epoch: int | None
    ) -> bool:
        card = self._cards.get(gpu)
        if card is None:
            return False
        slot = card.slot(engine)
        if epoch is not None and epoch != slot.proxy_epoch:
            # 代次不匹配：槽位已换代/清理，旧请求不得影响新实例计数。
            return False
        if slot.proxy_active > 0:
            slot.proxy_active -= 1
        slot.last_activity = self._now()
        self._update_state_locked()
        return True

    async def release_proxy_instance(
        self, engine: str, gpu: int, *, epoch: int | None = None
    ) -> None:
        if engine not in ENGINE_ORDER:
            raise ValueError(f"未知引擎: {engine}")
        async with self._lock:
            self._release_proxy_locked(engine, gpu, epoch)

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
            selection.engine, selection.gpu, selection.epoch
        )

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

            # 重试停止失败的槽位。
            for card in list(self._cards.values()):
                for engine in ENGINE_ORDER:
                    slot = card.slot(engine)
                    if (
                        slot.state == "stop_failed"
                        and slot.retry_at is not None
                        and current >= slot.retry_at
                    ):
                        await self._run_stop_slot(
                            card, engine, retrying=True
                        )

            # 空闲槽位停止。
            grace = float(self.settings.idle_grace_s)
            for card in list(self._cards.values()):
                for engine in ENGINE_ORDER:
                    should_stop = False
                    async with self._lock:
                        slot = card.slot(engine)
                        if (
                            slot.state == "ready"
                            and slot.active == 0
                            and self._waiters[engine] == 0
                        ):
                            baseline_candidates = [
                                value
                                for value in (
                                    slot.last_activity,
                                    slot.load_done,
                                )
                                if value is not None
                            ]
                            baseline = (
                                max(baseline_candidates)
                                if baseline_candidates
                                else current
                            )
                            if current - baseline >= grace:
                                should_stop = True
                    if should_stop:
                        await self._run_stop_slot(
                            card, engine, require_idle=True
                        )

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
            if lease is None or card.lease_state != "held":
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
                card.lease_state == "held"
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

    async def _stop_container_names(
        self, names: tuple[str, ...]
    ) -> tuple[tuple[str, ...], str | None]:
        for index, name in enumerate(names):
            try:
                await self._backend.stop(name)
            except asyncio.CancelledError:
                raise _StopCancelled(names[index:]) from None
            except Exception as exc:  # noqa: BLE001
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
            card.lease = None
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
    async def _run_stop_slot(
        self,
        card: CardState,
        engine: str,
        *,
        retrying: bool = False,
        require_idle: bool = False,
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
                if require_idle and (
                    slot.active != 0
                    or slot.active_rids
                    or slot.proxy_active != 0
                    or self._waiters[engine] != 0
                ):
                    return False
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
            if status in (404, 409):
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

        async with self._lock:
            for card in self._cards.values():
                for engine in ENGINE_ORDER:
                    self._clear_slot_requests_locked(
                        engine, card.slot(engine)
                    )
            self._update_state_locked()

        now = self._now()
        for card in sorted(
            self._cards.values(), key=lambda item: item.gpu
        ):
            async with self._lock:
                if card.lease is None:
                    continue
            await self._maybe_release_card(card, now)

        # 关闭时对 error 卡上残留租约做一次 best-effort release。
        for card in sorted(
            self._cards.values(), key=lambda item: item.gpu
        ):
            async with self._lock:
                lease = (
                    card.lease
                    if card.lease_state == "error"
                    else None
                )
            if lease is None:
                continue
            cleared = False
            try:
                await self._lease_client.release(lease)
                cleared = True
            except asyncio.CancelledError:
                raise
            except LeaseConflict:
                cleared = True
            except LeaseError as exc:
                if getattr(exc, "status", None) in (404, 409):
                    cleared = True
            except Exception:  # noqa: BLE001
                cleared = False
            if not cleared:
                continue
            async with self._lock:
                if card.lease is lease:
                    card.lease = None
                    card.lease_state = "idle"
                    card.release_retry_at = None
                    card.release_backoff_s = None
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
