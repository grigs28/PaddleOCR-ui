"""ControllerService 状态机测试。

全部使用 FakeLease / FakeEngine / FakeAgent 与注入时钟；不执行真实 sleep、
网络请求或容器动作。时间统一使用 aware UTC。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from controller.agent import GpuStatusUnavailable
from controller.config import ControllerSettings
from controller.engines import EngineStartTimeout, EngineStopError
from controller.lease import (
    LeaseError,
    LeaseInfo,
    LeaseProtocolError,
    LeaseWaitTimeout,
)
from controller.service import (
    ActivityLimitError,
    ControllerService,
    EngineLoadTimeoutError,
    LeaseLostError,
    LeaseWaitTimeoutError,
    OperationNotFoundError,
    OwnerMismatchError,
    ReleaseConflictError,
    ReleaseInProgressError,
    ServiceDisabledError,
    ServiceError,
    StartupIncompleteError,
    WriteUnavailableError,
)
from controller.state import StateStore

UTC = timezone.utc
START = datetime(2026, 12, 12, 8, 0, 0, tzinfo=UTC)
ENGINE_ORDER = ("vl", "v6")
CONTAINERS = {"vl": ("vl-a", "vl-b"), "v6": ("v6-a",)}


def make_settings(**overrides) -> ControllerSettings:
    values = {
        "enabled": True,
        "dry_run": False,
        "takeover": True,
        "controller_token_file": "/etc/paddleocr/controller.token",
        "domain": "PADDLEOCR",
        "gpu": 0,
        "lease_ttl_s": 3600,
        "lease_wait_total_s": 9000,
        "lease_wait_chunk_s": 600,
        "renew_at_ratio": 0.33,
        "idle_grace_s": 5,
        "activity_stale_s": 14400,
        "recovery_grace_s": 1,
        "vl_start_timeout_s": 900,
        "v6_start_timeout_s": 300,
        "gpu_free_mb_threshold": 1024,
        "warmup_hold_s": 300,
        "shutdown_drain_timeout_s": 60,
    }
    values.update(overrides)
    return ControllerSettings(_env_file=None, **values)


class FakeRecoveryGuard:
    """可注入的恢复互斥守卫；测试不需要真实 flock。"""

    def __init__(self) -> None:
        self.acquire_calls = 0
        self.release_calls = 0
        self.busy = False

    def acquire(self) -> None:
        if self.busy:
            raise RuntimeError("recovery lock busy")
        self.acquire_calls += 1

    def release(self) -> None:
        self.release_calls += 1


class ManualTimerSleeper:
    """引擎空闲 timer 专用的可控 sleep；与 ensure 轮询的自动 sleep 分离。"""

    def __init__(self) -> None:
        self.pending: list[tuple[float, asyncio.Future]] = []

    async def __call__(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        self.pending.append((seconds, future))
        try:
            await future
        except asyncio.CancelledError:
            raise

    def fire(self) -> None:
        pending, self.pending = self.pending, []
        for _seconds, future in pending:
            if not future.done():
                future.set_result(None)


class FakeClock:
    def __init__(self, now: datetime = START) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def set(self, value: datetime) -> None:
        self.now = value

    def advance(self, seconds: float) -> None:
        self.now = self.now + timedelta(seconds=seconds)

    def timestamp(self) -> int:
        return int(self.now.timestamp())


def make_lease(clock: FakeClock, *, lease_id="lease-1", epoch=1, expires_in=3600):
    return LeaseInfo(
        lease_id=lease_id,
        epoch=epoch,
        server_id="srv-71",
        gpus=[0],
        workers=1,
        expires_at=clock.timestamp() + expires_in,
    )


class FakeLeaseClient:
    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.acquire_calls: list[int] = []
        self.renew_calls: list[LeaseInfo] = []
        self.release_calls: list[LeaseInfo] = []
        self.acquire_queue: list[object] = []
        self.renew_queue: list[object] = []
        self.release_queue: list[object] = []
        self.acquire_gate: asyncio.Event | None = None
        self.events: list[tuple] = []
        self.last_acquired: LeaseInfo | None = None

    def default_lease(self) -> LeaseInfo:
        return make_lease(self.clock)

    def extension(self, seconds: int = 3600) -> LeaseInfo:
        assert self.last_acquired is not None
        return replace(
            self.last_acquired,
            expires_at=self.clock.timestamp() + seconds,
        )

    async def acquire(self, wait_s: int) -> LeaseInfo:
        self.acquire_calls.append(wait_s)
        self.events.append(("acquire", wait_s))
        if self.acquire_gate is not None:
            await self.acquire_gate.wait()
        if self.acquire_queue:
            item = self.acquire_queue.pop(0)
            if isinstance(item, Exception):
                raise item
            lease = item
        else:
            lease = self.default_lease()
        assert isinstance(lease, LeaseInfo)
        self.last_acquired = lease
        return lease

    async def renew(self, lease: LeaseInfo) -> LeaseInfo:
        self.renew_calls.append(lease)
        self.events.append(("renew", lease.lease_id))
        if self.renew_queue:
            item = self.renew_queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        return replace(lease, expires_at=self.clock.timestamp() + 3600)

    async def release(self, lease: LeaseInfo) -> None:
        self.release_calls.append(lease)
        self.events.append(("release", lease.lease_id))
        if self.release_queue:
            item = self.release_queue.pop(0)
            if isinstance(item, Exception):
                raise item


class FakeAgent:
    def __init__(
        self,
        states: dict[str, str] | None = None,
        clock: FakeClock | None = None,
    ) -> None:
        self.states = dict(states or {})
        self.clock = clock
        self.state_advance_s = 0
        self.state_calls = 0
        self.error: Exception | None = None

    async def container_states(self) -> dict[str, str]:
        self.state_calls += 1
        if self.state_advance_s and self.clock is not None:
            self.clock.advance(self.state_advance_s)
        if self.error is not None:
            raise self.error
        return dict(self.states)


class FakeEngineManager:
    def __init__(
        self,
        clock: FakeClock,
        agent: FakeAgent,
        containers: dict[str, tuple[str, ...]] = CONTAINERS,
    ) -> None:
        self.clock = clock
        self.agent = agent
        self.containers = containers
        self.start_calls: list[str] = []
        self.stop_calls: list[str] = []
        self.health_calls: list[str] = []
        self.gpu_calls = 0
        self.events: list[tuple] = []
        self.start_queue: list[object] = []
        self.stop_queue: list[object] = []
        self.start_gate: asyncio.Event | None = None
        self.stop_gate: asyncio.Event | None = None
        self.start_gate_before_state = True
        self.start_advance_s = 0
        self.health_value = True
        self.gpu_result: object = True

    async def start(self, engine: str) -> bool:
        self.start_calls.append(engine)
        if self.start_gate is not None and self.start_gate_before_state:
            await self.start_gate.wait()
        if self.start_queue:
            item = self.start_queue.pop(0)
            if isinstance(item, Exception):
                raise item
        if self.start_advance_s:
            self.clock.advance(self.start_advance_s)
        for container in self.containers[engine]:
            self.agent.states[container] = "running"
        if self.start_gate is not None and not self.start_gate_before_state:
            # 模拟容器已启动但 start 仍等待 health：release 必须取消/等待。
            await self.start_gate.wait()
        self.events.append(("start", engine))
        return True

    async def stop(self, engine: str) -> None:
        self.stop_calls.append(engine)
        if self.stop_gate is not None:
            await self.stop_gate.wait()
        if self.stop_queue:
            item = self.stop_queue.pop(0)
            if isinstance(item, Exception):
                raise item
        for container in self.containers[engine]:
            self.agent.states[container] = "exited"
        self.events.append(("stop", engine))

    async def health(self, engine: str) -> bool:
        self.health_calls.append(engine)
        return self.health_value

    async def gpu_free_ok(self) -> bool:
        self.gpu_calls += 1
        self.events.append(("gpu",))
        if isinstance(self.gpu_result, Exception):
            raise self.gpu_result
        return bool(self.gpu_result)

    async def stop_all(self) -> None:
        for engine in reversed(ENGINE_ORDER):
            await self.stop(engine)


async def probe_ok() -> dict:
    return {
        "lifecycle_owner": "paddleocr-controller",
        "lease_management": False,
        "container_management": False,
    }


class ServiceTestBase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmp.name)
        self.ok_path = self.tmp_path / "takeover.ok"
        self.ok_path.write_text("ok", encoding="utf-8")
        self.clock = FakeClock()
        self.sleeps: list[float] = []
        self.timer_sleep = ManualTimerSleeper()
        self.settings = make_settings()
        self.lease = FakeLeaseClient(self.clock)
        self.agent = FakeAgent(clock=self.clock)
        self.engines = FakeEngineManager(self.clock, self.agent)
        self.service: ControllerService | None = None
        self.probe = probe_ok
        self._services: list[ControllerService] = []

    async def asyncTearDown(self) -> None:
        for service in self._services:
            await service.aclose()
        self._tmp.cleanup()

    async def fake_sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.clock.advance(seconds)
        await asyncio.sleep(0)

    def make_service(
        self,
        *,
        settings: ControllerSettings | None = None,
        lease: FakeLeaseClient | None = None,
        engines: FakeEngineManager | None = None,
        agent: FakeAgent | None = None,
        state_store: StateStore | None = None,
        probe=None,
        ok_path: Path | None = None,
        **kwargs,
    ) -> ControllerService:
        service = ControllerService(
            settings or self.settings,
            lease=lease or self.lease,
            engines=engines or self.engines,
            agent=agent or self.agent,
            state_store=state_store,
            clock=self.clock,
            sleep=self.fake_sleep,
            timer_sleep=self.timer_sleep,
            takeover_probe=self.probe if probe is None else probe,
            takeover_ok_path=str(self.ok_path if ok_path is None else ok_path),
            containers_by_engine=CONTAINERS,
            poll_interval_s=1.0,
            drain_poll_interval_s=1.0,
            **kwargs,
        )
        self.service = service
        self._services.append(service)
        return service

    async def tick_at(self, when: datetime) -> dict:
        self.clock.set(when)
        assert self.service is not None
        return await self.service.tick(when)

    def last_operation_id(self) -> str:
        assert self.service is not None
        operation = self.service.snapshot()["operation"]
        self.assertIsNotNone(operation)
        return operation["operation_id"]

    async def yield_loop(self, rounds: int = 8) -> None:
        for _ in range(rounds):
            await asyncio.sleep(0)


class EnsureTest(ServiceTestBase):
    async def test_shared_acquire_recovers_after_two_transport_errors(self):
        service = self.make_service()
        self.lease.acquire_queue = [
            LeaseError("temporary transport 1"),
            RuntimeError("temporary transport 2"),
        ]

        result = await service.ensure("vl", "r1", 30)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(len(self.lease.acquire_calls), 3)
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertIsNone(service.snapshot()["last_error"])

        await service.ensure("v6", "r2", 30)
        self.assertIn("v6", self.engines.start_calls)

    async def test_completed_acquire_task_does_not_poison_next_ensure(self):
        service = self.make_service()
        await service.startup_reconcile()

        async def already_finished():
            return None

        service._acquire_task = asyncio.create_task(already_finished())
        await service._acquire_task

        result = await service.ensure("vl", "r1", 30)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertEqual(len(self.lease.acquire_calls), 1)

    async def test_disabled_service_rejects_ensure_without_actions(self):
        service = self.make_service(settings=make_settings(enabled=False))
        self.assertEqual(service.snapshot()["state"], "disabled")
        with self.assertRaises(ServiceDisabledError):
            await service.ensure("vl", "r1", 10)
        self.assertEqual(self.lease.acquire_calls, [])
        self.assertEqual(self.engines.start_calls, [])

    async def test_dry_run_write_path_rejected_without_actions(self):
        settings = make_settings(dry_run=True, takeover=False)
        service = self.make_service(settings=settings)
        self.assertFalse(service.snapshot()["write_operations_available"])
        with self.assertRaises(WriteUnavailableError):
            await service.ensure("vl", "r1", 10)
        self.assertEqual(self.lease.acquire_calls, [])
        self.assertEqual(self.engines.start_calls, [])

    async def test_ensure_unknown_engine_is_rejected(self):
        service = self.make_service()
        with self.assertRaises(ValueError):
            await service.ensure("bogus", "r1", 10)
        self.assertEqual(self.lease.acquire_calls, [])

    async def test_ensure_without_acquire_never_starts_engines(self):
        self.lease.acquire_gate = asyncio.Event()
        service = self.make_service()
        with self.assertRaises(LeaseWaitTimeoutError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "lease_wait_timeout")
        self.assertGreaterEqual(len(self.lease.acquire_calls), 1)
        self.assertEqual(self.engines.start_calls, [])

    async def test_concurrent_ensure_shares_single_acquire_and_start(self):
        service = self.make_service()
        first, second = await asyncio.gather(
            service.ensure("vl", "r1", 30),
            service.ensure("vl", "r2", 30),
        )
        self.assertEqual(len(self.lease.acquire_calls), 1)
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertEqual(first["state"], "ready")
        self.assertEqual(second["state"], "ready")
        self.assertEqual(service.snapshot()["ensure_waiters"], 0)
        self.assertEqual(first["inflight"]["total"], 0)

    async def test_ensure_does_not_register_inflight(self):
        service = self.make_service()
        snapshot = await service.ensure("vl", "r1", 30)
        self.assertEqual(snapshot["inflight"]["total"], 0)
        self.assertEqual(snapshot["engines"]["vl"]["inflight"], 0)
        self.assertEqual(service.activity.active_count(), 0)

    async def test_late_acquire_without_waiter_is_released_not_adopted(self):
        self.lease.acquire_gate = asyncio.Event()
        service = self.make_service()
        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 180)
        self.assertEqual(self.engines.start_calls, [])
        self.lease.acquire_gate.set()
        await self.yield_loop()
        self.assertIsNone(service.snapshot()["lease"])
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(len(self.lease.acquire_calls), 1)

        snapshot = await service.ensure("vl", "r2", 5)
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertEqual(len(self.lease.acquire_calls), 2)

    async def test_engine_load_timeout_is_distinct(self):
        self.engines.start_queue = [EngineStartTimeout("vl", 900)]
        service = self.make_service()
        with self.assertRaises(EngineLoadTimeoutError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "engine_load_timeout")
        snapshot = service.snapshot()
        # 引擎级加载失败不写域 error、不阻断其它引擎。
        self.assertNotEqual(snapshot["state"], "error")
        self.assertEqual(snapshot["engines"]["vl"]["state"], "error")
        self.assertEqual(
            snapshot["engines"]["vl"]["last_error"], "engine_load_timeout"
        )
        self.assertIsNotNone(snapshot["lease"])
        self.assertEqual(self.lease.release_calls, [])

    async def test_running_engine_is_reused_without_restart(self):
        service = self.make_service()
        await service.startup_reconcile()
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        snapshot = await service.ensure("vl", "r1", 30)
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(self.engines.health_calls, ["vl"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])

    async def test_both_engine_order_starts_vl_then_v6(self):
        service = self.make_service()
        snapshot = await service.ensure("both", "r1", 30)
        self.assertEqual(self.engines.start_calls, ["vl", "v6"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertTrue(snapshot["engines"]["v6"]["loaded"])

    async def test_engine_start_rechecks_lease_before_start(self):
        self.agent.state_advance_s = 4000
        service = self.make_service()
        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "lease_unavailable")
        self.assertEqual(self.engines.start_calls, [])

    async def test_start_finished_without_lease_stops_engine_and_not_loaded(self):
        service = self.make_service()
        self.engines.start_advance_s = 4000
        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "lease_unavailable")
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertEqual(self.engines.stop_calls, ["vl"])
        snapshot = service.snapshot()
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertNotEqual(snapshot["state"], "ready")

    async def test_cancelled_awaiter_keeps_shared_load_task_running(self):
        service = self.make_service()
        self.engines.start_gate = asyncio.Event()
        first = asyncio.create_task(service.ensure("v6", "r1", 30))
        second = asyncio.create_task(service.ensure("v6", "r2", 30))
        await self.yield_loop()

        runtime = service._engine("v6")
        self.assertIsNotNone(runtime.load_task)
        shared = runtime.load_task
        first.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await first
        await self.yield_loop()

        self.assertIs(runtime.load_task, shared)
        self.assertFalse(shared.done())
        self.assertEqual(service.snapshot()["ensure_waiters"], 1)

        self.engines.start_gate.set()
        snapshot = await second
        self.assertTrue(snapshot["engines"]["v6"]["loaded"])
        self.assertIsNone(runtime.load_task)


class TouchActivityTest(ServiceTestBase):
    async def test_touch_start_heartbeat_end_uses_activity_registry(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)

        service.touch("vl", "req-1", "start")
        self.assertEqual(service.activity.active_count("vl"), 1)
        self.assertEqual(service.snapshot()["state"], "serving")

        service.touch("vl", "req-1", "heartbeat")
        self.assertEqual(service.activity.active_count("vl"), 1)

        service.touch("vl", "req-1", "end")
        self.assertEqual(service.activity.active_count("vl"), 0)
        service.touch("vl", "req-1", "end")
        self.assertEqual(service.activity.active_count("vl"), 0)
        self.assertEqual(service.snapshot()["state"], "ready")

    async def test_heartbeat_unknown_id_upserts_only_when_loaded(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "unknown", "heartbeat")
        self.assertEqual(service.activity.active_count("vl"), 1)
        self.assertEqual(service.snapshot()["inflight"]["total"], 1)
        service.touch("vl", "unknown", "end")
        self.assertEqual(service.activity.active_count("vl"), 0)

    async def test_touch_rejects_bad_engine_or_phase(self):
        service = self.make_service()
        with self.assertRaises(ValueError):
            service.touch("both", "r1", "start")
        with self.assertRaises(ValueError):
            service.touch("vl", "r1", "bogus")

    async def test_warmup_sets_300_second_pin_without_inflight(self):
        service = self.make_service()
        snapshot = await service.warmup("vl")
        self.assertEqual(snapshot["inflight"]["total"], 0)
        pin = snapshot["engines"]["vl"]["warmup_until"]
        self.assertIsNotNone(pin)
        pin_dt = datetime.fromisoformat(pin)
        self.assertEqual(pin_dt, self.clock.now + timedelta(seconds=300))

        await self.tick_at(pin_dt - timedelta(seconds=1))
        self.assertIsNone(service.snapshot()["operation"])

        await self.tick_at(pin_dt + timedelta(seconds=0.5))
        self.assertIsNone(service.snapshot()["operation"])

        await self.tick_at(pin_dt + timedelta(seconds=5.6))
        self.assertIsNotNone(service.snapshot()["operation"])
        await service.wait_operation(self.last_operation_id())

    async def test_waiting_ensure_blocks_idle_release(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)

        self.engines.start_gate = asyncio.Event()
        waiter = asyncio.create_task(service.ensure("v6", "r2", 60))
        await self.yield_loop()
        self.assertEqual(service.snapshot()["ensure_waiters"], 1)
        self.assertEqual(self.engines.start_calls, ["vl", "v6"])
        self.engines.start_calls.clear()

        await self.tick_at(self.clock.now + timedelta(seconds=100))
        self.assertIsNone(service.snapshot()["operation"])

        self.engines.start_gate.set()
        await waiter
        self.engines.start_gate = None

        base = self.clock.now
        await self.tick_at(base + timedelta(seconds=4))
        self.assertIsNone(service.snapshot()["operation"])
        await self.tick_at(base + timedelta(seconds=5.1))
        self.assertIsNotNone(service.snapshot()["operation"])
        await service.wait_operation(self.last_operation_id())

    async def test_inflight_blocks_idle_release(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")

        await self.tick_at(self.clock.now + timedelta(seconds=100))
        self.assertIsNone(service.snapshot()["operation"])
        self.assertEqual(self.engines.stop_calls, [])

        service.touch("vl", "req-1", "end")
        base = self.clock.now
        await self.tick_at(base + timedelta(seconds=4))
        self.assertIsNone(service.snapshot()["operation"])
        await self.tick_at(base + timedelta(seconds=5.1))
        self.assertIsNotNone(service.snapshot()["operation"])
        await service.wait_operation(self.last_operation_id())
        self.assertEqual(self.engines.stop_calls, ["vl"])

    async def test_idle_engine_stops_while_other_engine_is_active(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        self.engines.start_calls.clear()
        service.touch("v6", "req-v6", "start")

        await self.tick_at(self.clock.now + timedelta(seconds=500))
        self.assertIsNone(service.snapshot()["operation"])
        # v6 活跃不影响 vl 按自己的 5 秒空闲 deadline 回收。
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertTrue(service.snapshot()["engines"]["v6"]["loaded"])
        self.assertIsNotNone(service.snapshot()["lease"])

    async def test_short_activity_restarts_five_second_grace(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        base = self.clock.now
        service.touch("vl", "a", "start")
        service.touch("vl", "a", "end")

        await self.tick_at(base + timedelta(seconds=4))
        self.assertIsNone(service.snapshot()["operation"])

        service.touch("vl", "b", "start")
        service.touch("vl", "b", "end")
        await self.tick_at(base + timedelta(seconds=5.1))
        self.assertIsNone(service.snapshot()["operation"])
        await self.tick_at(base + timedelta(seconds=8.9))
        self.assertIsNone(service.snapshot()["operation"])
        await self.tick_at(base + timedelta(seconds=9.1))
        self.assertIsNotNone(service.snapshot()["operation"])
        await service.wait_operation(self.last_operation_id())

    async def test_short_ensure_restarts_five_second_grace(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        base = self.clock.now
        await self.tick_at(base + timedelta(seconds=4))
        self.assertIsNone(service.snapshot()["operation"])

        await service.ensure("vl", "short", 30)
        await self.tick_at(base + timedelta(seconds=5.1))
        self.assertIsNone(service.snapshot()["operation"])
        await self.tick_at(base + timedelta(seconds=8.9))
        self.assertIsNone(service.snapshot()["operation"])
        await self.tick_at(base + timedelta(seconds=9.1))
        self.assertIsNotNone(service.snapshot()["operation"])
        await service.wait_operation(self.last_operation_id())

    async def test_stale_activity_is_pruned_from_tracking(self):
        service = self.make_service(
            settings=make_settings(activity_stale_s=10)
        )
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "stale", "start")
        await self.tick_at(self.clock.now + timedelta(seconds=11))
        self.assertEqual(service.activity.active_count(), 0)
        self.assertEqual(len(service._tracked_activity), 0)

    async def test_touch_requires_write_gate(self):
        settings = make_settings(dry_run=True, takeover=False)
        service = self.make_service(settings=settings)
        with self.assertRaises(WriteUnavailableError):
            service.touch("vl", "r1", "start")
        self.assertEqual(service.activity.active_count(), 0)

    async def test_touch_validates_request_id_format(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        for bad in ("", "a" * 129, "bad id!", "line\nbreak", "x/y"):
            with self.subTest(request_id=bad):
                with self.assertRaises(ValueError):
                    service.touch("vl", bad, "start")
        service.touch("vl", "req-1._:ok", "start")
        self.assertEqual(service.activity.active_count("vl"), 1)
        service.touch("vl", "req-1._:ok", "end")

    async def test_touch_activity_limit_rejects_new_entries(self):
        service = self.make_service(max_activity_entries=2)
        await service.ensure("vl", "ensure-request", 30)
        service.touch("vl", "r1", "start")
        service.touch("vl", "r2", "start")
        with self.assertRaises(ActivityLimitError):
            service.touch("vl", "r3", "start")
        service.touch("vl", "r2", "heartbeat")
        service.touch("vl", "r1", "end")
        service.touch("vl", "r3", "start")
        self.assertEqual(service.activity.active_count("vl"), 2)

    async def test_touch_rejects_new_start_while_draining(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        operation_id = service.request_release(force=True)
        self.assertEqual(service.snapshot()["state"], "draining")
        with self.assertRaises(ReleaseInProgressError):
            service.touch("vl", "new-request", "start")
        service.touch("vl", "unknown", "heartbeat")
        service.touch("vl", "unknown", "end")
        await service.wait_operation(operation_id)

    async def test_touch_rejects_new_start_after_engine_stopped(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.gpu_result = False
        operation_id = service.request_release()
        await service.wait_operation(operation_id)
        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["lease"])
        with self.assertRaises(ServiceError):
            service.touch("vl", "new-request", "start")
        # end 始终幂等；heartbeat 不得在已停止引擎上静默登记。
        with self.assertRaises(ServiceError):
            service.touch("vl", "late", "heartbeat")
        service.touch("vl", "late", "end")


class ReleaseTest(ServiceTestBase):
    async def test_release_order_is_drain_reverse_stop_gpu_then_release(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        self.engines.events.clear()
        self.lease.events.clear()

        operation_id = service.request_release()
        self.assertEqual(service.snapshot()["state"], "draining")
        await service.wait_operation(operation_id)

        self.assertEqual(self.engines.stop_calls, ["v6", "vl"])
        self.assertEqual(service.snapshot()["state"], "idle")
        self.assertIsNone(service.snapshot()["lease"])
        self.assertEqual(service.operation_status(operation_id)["status"], "succeeded")
        self.assertEqual(len(self.lease.release_calls), 1)

        engine_events = self.engines.events
        gpu_index = engine_events.index(("gpu",))
        self.assertEqual(
            engine_events[:gpu_index], [("stop", "v6"), ("stop", "vl")]
        )
        self.assertIn(("release", "lease-1"), self.lease.events)

    async def test_release_force_clears_activity_but_still_stops_and_checks_gpu(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")

        operation_id = service.request_release(force=True)
        self.assertEqual(service.activity.active_count(), 0)
        await service.wait_operation(operation_id)

        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertGreaterEqual(self.engines.gpu_calls, 2)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_duplicate_release_conflicts(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        operation_id = service.request_release()
        with self.assertRaises(ReleaseConflictError):
            service.request_release()
        await service.wait_operation(operation_id)
        with self.assertRaises(ReleaseConflictError):
            service.request_release()

    async def test_release_holds_recovery_guard_until_operation_finishes(self):
        guard = FakeRecoveryGuard()
        service = self.make_service(recovery_guard=guard)
        await service.ensure("vl", "r1", 30)
        startup_acquires = guard.acquire_calls
        startup_releases = guard.release_calls

        operation_id = service.request_release()
        self.assertEqual(guard.acquire_calls, startup_acquires + 1)
        self.assertEqual(guard.release_calls, startup_releases)

        await service.wait_operation(operation_id)
        self.assertEqual(guard.release_calls, startup_releases + 1)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_release_refused_when_recovery_guard_is_busy(self):
        guard = FakeRecoveryGuard()
        service = self.make_service(recovery_guard=guard)
        await service.ensure("vl", "r1", 30)
        guard.busy = True

        with self.assertRaises(ReleaseConflictError):
            service.request_release()
        self.assertIsNone(service.snapshot()["operation"])
        self.assertEqual(service.snapshot()["state"], "ready")

        guard.busy = False
        operation_id = service.request_release()
        await service.wait_operation(operation_id)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_release_with_inflight_conflicts_unless_forced(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        with self.assertRaises(ReleaseConflictError):
            service.request_release()
        operation_id = service.request_release(force=True)
        await service.wait_operation(operation_id)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_release_force_cancels_waiting_ensure(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.start_gate = asyncio.Event()
        waiter = asyncio.create_task(service.ensure("v6", "r2", 60))
        await self.yield_loop()
        self.assertEqual(service.snapshot()["ensure_waiters"], 1)

        operation_id = service.request_release(force=True)
        with self.assertRaises(ReleaseInProgressError):
            await waiter
        await service.wait_operation(operation_id)
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_stop_failure_degrades_engine_without_release(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.stop_queue = [
            EngineStopError({"vl": RuntimeError("stop failed")})
        ]
        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        # 引擎级 stop 失败不写域 error；保留租约并退避重试。
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["lease"])
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(snapshot["engines"]["vl"]["state"], "degraded")
        self.assertEqual(
            snapshot["engines"]["vl"]["last_error"], "stop_failed"
        )
        self.assertEqual(self.lease.release_calls, [])
        self.assertEqual(service.operation_status(operation_id)["status"], "failed")

    async def test_gpu_busy_keeps_lease_and_schedules_retry(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.gpu_result = False
        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["lease"])
        self.assertIsNotNone(snapshot["release_retry_at"])
        self.assertEqual(self.lease.release_calls, [])
        self.assertEqual(
            service.operation_status(operation_id)["error"], "gpu_busy"
        )

    async def test_gpu_unavailable_keeps_lease_and_schedules_retry(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.gpu_result = GpuStatusUnavailable("gpu.list failed")
        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["lease"])
        self.assertIsNotNone(snapshot["release_retry_at"])
        self.assertEqual(self.lease.release_calls, [])

    async def test_drain_timeout_stops_engines_but_still_checks_gpu(self):
        service = self.make_service(
            settings=make_settings(shutdown_drain_timeout_s=10)
        )
        await service.ensure("both", "r1", 30)
        operation_id = service.request_release()
        service.touch("vl", "late", "heartbeat")
        await service.wait_operation(operation_id)

        operation = service.operation_status(operation_id)
        self.assertTrue(operation["drain_timed_out"])
        self.assertEqual(operation["status"], "succeeded")
        self.assertEqual(self.engines.stop_calls, ["v6", "vl"])
        self.assertGreaterEqual(self.engines.gpu_calls, 2)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_release_failure_retains_lease_and_can_retry(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.lease.release_queue = [LeaseError("center down", status=500)]
        first = service.request_release()
        await service.wait_operation(first)

        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["lease"])
        self.assertEqual(snapshot["last_error"], "release_failed")
        self.assertEqual(service.operation_status(first)["status"], "failed")

        second = service.request_release()
        self.assertNotEqual(first, second)
        await service.wait_operation(second)
        self.assertEqual(service.operation_status(second)["status"], "succeeded")
        self.assertIsNone(service.snapshot()["lease"])
        self.assertEqual(len(self.lease.release_calls), 2)

    async def test_operation_lookup(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        operation_id = service.request_release()
        await service.wait_operation(operation_id)
        self.assertEqual(
            service.operation_status(operation_id)["operation_id"], operation_id
        )
        self.assertIsNone(service.operation_status("missing"))
        with self.assertRaises(OperationNotFoundError):
            await service.wait_operation("missing")

    async def test_shutdown_drains_then_release(self):
        service = self.make_service(
            settings=make_settings(shutdown_drain_timeout_s=10)
        )
        await service.ensure("both", "r1", 30)
        service.touch("vl", "late", "start")

        snapshot = await service.shutdown()
        self.assertEqual(snapshot["state"], "idle")
        self.assertEqual(self.engines.stop_calls, ["v6", "vl"])
        self.assertGreaterEqual(self.engines.gpu_calls, 2)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(snapshot["operation"]["status"], "succeeded")
        self.assertTrue(snapshot["operation"]["drain_timed_out"])

    async def test_release_stop_failure_still_stops_other_engines(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        self.engines.events.clear()
        self.engines.stop_queue = [
            EngineStopError({"v6": RuntimeError("stop failed")})
        ]

        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        self.assertEqual(self.engines.stop_calls, ["v6", "vl"])
        self.assertEqual(
            service.operation_status(operation_id)["status"], "failed"
        )
        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["lease"])
        self.assertEqual(self.lease.release_calls, [])
        self.assertEqual(snapshot["engines"]["v6"]["state"], "degraded")
        self.assertEqual(self.agent.states["vl-a"], "exited")
        self.assertEqual(self.agent.states["v6-a"], "running")

    async def test_direct_cancel_after_force_release_is_cancelled_error(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        operation_id = service.request_release(force=True)
        await service.wait_operation(operation_id)

        self.engines.start_gate = asyncio.Event()
        waiter = asyncio.create_task(service.ensure("v6", "r2", 30))
        await self.yield_loop()
        self.assertIn("v6", self.engines.start_calls)

        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        await self.yield_loop()

    async def test_release_stop_retry_backs_off_then_recovers_without_domain_error(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.stop_queue = [
            EngineStopError({"vl": RuntimeError("stop failed once")}),
            EngineStopError({"vl": RuntimeError("stop failed twice")}),
        ]
        operation_id = service.request_release()
        await service.wait_operation(operation_id)
        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertEqual(snapshot["engines"]["vl"]["state"], "degraded")
        self.assertEqual(snapshot["engines"]["vl"]["last_error"], "stop_failed")

        await self.tick_at(self.clock.now + timedelta(seconds=1))
        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertEqual(snapshot["engines"]["vl"]["state"], "degraded")
        self.assertIsNotNone(snapshot["lease"])

        # stop 退避为指数（第二次失败后 2 秒），到期后重试成功。
        await self.tick_at(self.clock.now + timedelta(seconds=3))
        snapshot = service.snapshot()
        self.assertEqual(self.engines.stop_calls, ["vl", "vl", "vl"])
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        # 退避重试成功后，空闲域回收才 release 租约。
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(snapshot["state"], "idle")

    async def test_release_error_text_is_not_exposed(self):
        store = StateStore(self.tmp_path / "state.json")
        service = self.make_service(state_store=store)
        await service.ensure("vl", "r1", 30)
        self.lease.release_queue = [
            LeaseError("upstream body token=SECRET-XYZ", status=500)
        ]
        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        payload = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn("SECRET-XYZ", payload)
        self.assertEqual(snapshot["last_error"], "release_failed")
        self.assertEqual(
            service.operation_status(operation_id)["error"], "release_failed"
        )
        self.assertNotIn("SECRET-XYZ", store.path.read_text(encoding="utf-8"))


class RenewAndLossTest(ServiceTestBase):
    async def test_transient_renew_failure_recovers_and_allows_loading(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "hold", "start")
        extended = self.lease.extension(7200)
        self.lease.renew_queue = [
            LeaseError("temporary", status=500),
            extended,
        ]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))
        self.assertEqual(service.snapshot()["state"], "serving")
        self.assertEqual(service.snapshot()["last_error"], "renew_failed")
        self.assertEqual(self.engines.stop_calls, [])

        # 续租退避后成功：last_error 清除，新引擎可以加载，健康引擎不受影响。
        await self.tick_at(self.clock.now + timedelta(seconds=2))
        snapshot = service.snapshot()
        self.assertIsNone(snapshot["last_error"])
        self.assertEqual(snapshot["state"], "serving")
        self.assertEqual(snapshot["lease"]["expires_at"], extended.expires_at)
        self.assertEqual(self.engines.stop_calls, [])

        await service.ensure("v6", "r2", 30)
        self.assertIn("v6", self.engines.start_calls)

    async def test_renew_success_extends_expires_at(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "hold", "start")
        original = service.snapshot()["lease"]
        extended = self.lease.extension(7200)
        self.lease.renew_queue = [extended]

        await self.tick_at(
            self.clock.now + timedelta(seconds=2000)
        )
        self.assertEqual(len(self.lease.renew_calls), 1)
        renewed = service.snapshot()["lease"]
        self.assertNotEqual(renewed["expires_at"], original["expires_at"])
        self.assertEqual(renewed["expires_at"], extended.expires_at)
        self.assertEqual(service.snapshot()["state"], "serving")

    async def test_renew_failure_does_not_extend_and_blocks_new_loading(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "hold", "start")
        original = service.snapshot()["lease"]
        self.lease.renew_queue = [LeaseError("temporary", status=500)]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))
        self.assertEqual(len(self.lease.renew_calls), 1)
        snapshot = service.snapshot()
        self.assertEqual(snapshot["lease"]["expires_at"], original["expires_at"])
        self.assertEqual(snapshot["state"], "serving")
        self.assertIn("renew", snapshot["last_error"])

        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("v6", "r2", 30)
        self.assertEqual(ctx.exception.code, "renew_failed")
        self.assertNotIn("v6", self.engines.start_calls)

        ready = await service.ensure("vl", "r3", 30)
        self.assertEqual(ready["state"], "serving")

    async def test_renew_error_text_is_not_exposed(self):
        store = StateStore(self.tmp_path / "state.json")
        service = self.make_service(state_store=store)
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "hold", "start")
        self.lease.renew_queue = [
            LeaseError("upstream renew SECRET-RENEW body", status=500)
        ]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))
        snapshot = service.snapshot()
        self.assertEqual(snapshot["last_error"], "renew_failed")
        self.assertNotIn(
            "SECRET-RENEW", json.dumps(snapshot, ensure_ascii=False)
        )
        self.assertNotIn(
            "SECRET-RENEW", store.path.read_text(encoding="utf-8")
        )

    async def test_explicit_lease_lost_cleanup_then_reacquires(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.lease.renew_queue = [LeaseError("lease lost", status=404)]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))
        snapshot = service.snapshot()
        # 清理完成且 GPU 达标后回到 idle，允许受控重新 acquire。
        self.assertEqual(snapshot["state"], "idle")
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(self.lease.release_calls, [])

        snapshot = await service.ensure("vl", "r2", 30)
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(len(self.lease.acquire_calls), 2)

    async def test_ttl_expiry_stops_engines_then_reacquires(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        lease_expiry = datetime.fromtimestamp(
            service.snapshot()["lease"]["expires_at"], tz=UTC
        )

        await self.tick_at(lease_expiry + timedelta(seconds=1))
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "idle")
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(self.lease.release_calls, [])

        snapshot = await service.ensure("vl", "r2", 30)
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])

    async def test_renew_protocol_mismatch_is_treated_as_lost(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.lease.renew_queue = [
            LeaseProtocolError("续租返回了不同的 lease_id/epoch")
        ]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "idle")
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(self.lease.release_calls, [])

    async def test_lease_lost_stop_failure_stays_fail_closed(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        self.engines.stop_queue = [
            EngineStopError({"v6": RuntimeError("stop failed")})
        ]
        self.lease.renew_queue = [LeaseError("lease lost", status=404)]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))
        self.assertEqual(self.engines.stop_calls, ["v6", "vl"])
        snapshot = service.snapshot()
        # 清理未完成时 fail-closed：不是会触发全域 stop 的 error。
        self.assertEqual(snapshot["state"], "lease_lost")
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(self.lease.release_calls, [])
        self.assertFalse(snapshot["engines"]["v6"]["loaded"])
        self.assertEqual(self.agent.states["vl-a"], "exited")
        self.assertEqual(self.agent.states["v6-a"], "running")

    async def test_lease_lost_cleanup_retry_then_reacquires(self):
        store = StateStore(self.tmp_path / "state.json")
        service = self.make_service(state_store=store)
        await service.ensure("vl", "r1", 30)
        self.engines.stop_queue = [
            EngineStopError({"vl": RuntimeError("stop failed")})
        ]
        operation_id = service.request_release()
        await service.wait_operation(operation_id)
        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["lease"])
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(snapshot["engines"]["vl"]["state"], "degraded")

        lease_expiry = datetime.fromtimestamp(
            snapshot["lease"]["expires_at"], tz=UTC
        )
        self.engines.stop_queue = [
            EngineStopError({"vl": RuntimeError("stop failed once")}),
            EngineStopError({"vl": RuntimeError("stop failed twice")}),
        ]
        await self.tick_at(lease_expiry + timedelta(seconds=1))

        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "lease_lost")
        self.assertIsNone(snapshot["lease"])
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(self.lease.release_calls, [])
        saved = store.load()
        self.assertNotIn("lease_id", saved)
        self.assertEqual(saved["state"], "lease_lost")

        # 清理失败后续 tick 继续重试；成功后回到 idle 允许重新 acquire。
        await self.tick_at(lease_expiry + timedelta(seconds=2))
        self.assertEqual(service.snapshot()["state"], "lease_lost")
        await self.tick_at(lease_expiry + timedelta(seconds=3))
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "idle")
        self.assertEqual(snapshot["last_error"], "lease_lost")
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertGreaterEqual(self.engines.stop_calls.count("vl"), 4)
        # 重新 ensure 必须重新 acquire。
        await service.ensure("vl", "r2", 30)
        self.assertEqual(len(self.lease.acquire_calls), 2)


class StartupReconcileTest(ServiceTestBase):
    async def test_startup_acquires_and_releases_recovery_guard(self):
        guard = FakeRecoveryGuard()
        service = self.make_service(recovery_guard=guard)

        await service.startup_reconcile()

        self.assertEqual(guard.acquire_calls, 1)
        self.assertEqual(guard.release_calls, 1)
        self.assertNotEqual(service.snapshot()["state"], "error")

    async def test_start_startup_returns_single_shared_task(self):
        service = self.make_service()

        first = service.start_startup()
        second = service.start_startup()
        self.assertIs(first, second)
        await first
        self.assertNotEqual(service.snapshot()["state"], "error")

    async def test_concurrent_ensure_shares_single_startup_task(self):
        probe_calls = 0
        gate = asyncio.Event()
        health = {
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
        }

        async def slow_probe():
            nonlocal probe_calls
            probe_calls += 1
            await gate.wait()
            return health

        service = self.make_service(probe=slow_probe)
        startup = service.start_startup()
        await self.yield_loop()

        waiter = asyncio.create_task(service.ensure("vl", "r1", 30))
        await self.yield_loop()
        gate.set()
        await startup
        await waiter

        self.assertEqual(probe_calls, 1)
        self.assertEqual(self.lease.acquire_calls, [600])
        self.assertEqual(self.engines.start_calls, ["vl"])

    async def test_cancelling_ensure_waiter_does_not_cancel_shared_startup(
        self,
    ):
        probe_calls = 0
        gate = asyncio.Event()
        health = {
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
        }

        async def slow_probe():
            nonlocal probe_calls
            probe_calls += 1
            await gate.wait()
            return health

        service = self.make_service(probe=slow_probe)
        startup = service.start_startup()
        await self.yield_loop()
        waiter = asyncio.create_task(service.ensure("vl", "r1", 30))
        await self.yield_loop()

        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertFalse(startup.cancelled())
        self.assertFalse(startup.done())

        gate.set()
        await startup
        self.assertEqual(probe_calls, 1)
        self.assertNotEqual(service.snapshot()["state"], "error")

    async def test_cancelled_startup_does_not_set_done_and_can_retry(self):
        probe_calls = 0
        gate = asyncio.Event()
        health = {
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
        }

        async def slow_probe():
            nonlocal probe_calls
            probe_calls += 1
            await gate.wait()
            return health

        service = self.make_service(probe=slow_probe)
        startup = service.start_startup()
        await self.yield_loop()
        startup.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await startup
        self.assertFalse(service._startup_done)

        gate.set()
        second = service.start_startup()
        await second
        self.assertEqual(probe_calls, 2)
        self.assertNotEqual(service.snapshot()["state"], "error")

    async def test_startup_refused_when_recovery_guard_busy_then_retries(self):
        guard = FakeRecoveryGuard()
        guard.busy = True
        service = self.make_service(recovery_guard=guard)

        with self.assertRaises(ServiceError) as ctx:
            await service.startup_reconcile()
        self.assertEqual(ctx.exception.code, "recovery_locked")
        self.assertEqual(guard.acquire_calls, 0)
        self.assertEqual(guard.release_calls, 0)

        guard.busy = False
        await service.startup_reconcile()
        self.assertEqual(guard.acquire_calls, 1)
        self.assertEqual(guard.release_calls, 1)
        self.assertNotEqual(service.snapshot()["state"], "error")

    async def test_recovery_grace_blocks_idle_release_for_60_seconds(self):
        settings = make_settings(recovery_grace_s=60)
        service = self.make_service(settings=settings)
        await service.startup_reconcile()
        recovery_until = datetime.fromisoformat(
            service.snapshot()["recovery_until"]
        )
        await service.ensure("vl", "r1", 30)

        await self.tick_at(recovery_until - timedelta(seconds=1))
        self.assertIsNone(service.snapshot()["operation"])

        await self.tick_at(recovery_until + timedelta(seconds=0.5))
        self.assertIsNone(service.snapshot()["operation"])

        await self.tick_at(recovery_until + timedelta(seconds=5.6))
        self.assertIsNotNone(service.snapshot()["operation"])
        await service.wait_operation(self.last_operation_id())

    async def test_takeover_requires_all_5562_signals_and_ok_file(self):
        base = {
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
        }
        missing_owner = dict(base)
        missing_owner.pop("lifecycle_owner")
        missing_lease_management = dict(base)
        missing_lease_management.pop("lease_management")
        missing_container_management = dict(base)
        missing_container_management.pop("container_management")

        scenarios = {
            "missing_owner": missing_owner,
            "wrong_owner": dict(base, lifecycle_owner="aster"),
            "lease_management_missing": missing_lease_management,
            "lease_management_true": dict(base, lease_management=True),
            "container_management_missing": missing_container_management,
            "container_management_true": dict(base, container_management=True),
        }
        for name, probe_result in scenarios.items():
            with self.subTest(scenario=name):
                self.lease.acquire_calls.clear()
                self.engines.start_calls.clear()
                self.engines.stop_calls.clear()

                async def probe(result=probe_result):
                    return result

                service = self.make_service(probe=probe)
                with self.assertRaises(OwnerMismatchError):
                    await service.startup_reconcile()
                self.assertEqual(service.snapshot()["state"], "owner_mismatch")
                self.assertFalse(service._startup_done)
                self.assertEqual(self.lease.acquire_calls, [])
                self.assertEqual(self.engines.start_calls, [])
                self.assertEqual(self.engines.stop_calls, [])
                await service.aclose()

    async def test_takeover_requires_ok_file(self):
        service = self.make_service(ok_path=self.tmp_path / "missing.ok")
        with self.assertRaises(StartupIncompleteError):
            await service.startup_reconcile()
        # 缺失 takeover.ok 属于可重试门禁，不永久锁死。
        self.assertFalse(service._startup_done)
        self.assertNotEqual(service.snapshot()["state"], "error")
        self.assertIsNotNone(service.snapshot()["startup_retry_at"])
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(self.engines.stop_calls, [])

    async def test_startup_reconcile_stops_only_running_managed_engines(self):
        self.agent.states = {
            "vl-a": "running",
            "vl-b": "exited",
            "v6-a": "exited",
        }
        service = self.make_service()
        snapshot = await service.startup_reconcile()

        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(snapshot["state"], "idle")
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertFalse(snapshot["engines"]["v6"]["loaded"])
        self.assertGreaterEqual(self.engines.gpu_calls, 1)

    async def test_startup_reconcile_stops_running_v6_in_reverse_order(self):
        self.agent.states = {
            "vl-a": "running",
            "vl-b": "running",
            "v6-a": "running",
        }
        service = self.make_service()
        await service.startup_reconcile()
        self.assertEqual(self.engines.stop_calls, ["v6", "vl"])

    async def test_startup_reconcile_renews_stored_lease_and_tracks_loaded(self):
        store = StateStore(self.tmp_path / "state.json")
        store.save(
            {
                "lease_id": "lease-stored",
                "epoch": 7,
                "expires_at": self.clock.timestamp() + 1800,
                "domain": "PADDLEOCR",
                "server_id": "srv-71",
                "engines": ["vl"],
                "state": "ready",
                "updated_at": self.clock.now.isoformat(),
            }
        )
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [
            LeaseInfo(
                lease_id="lease-stored",
                epoch=7,
                server_id="srv-71",
                gpus=[0],
                workers=1,
                expires_at=self.clock.timestamp() + 3600,
            )
        ]

        service = self.make_service(state_store=store)
        snapshot = await service.startup_reconcile()

        self.assertEqual(len(self.lease.renew_calls), 1)
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["lease"]["lease_id"], "lease-stored")
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(self.engines.start_calls, [])
        self.assertIsNotNone(snapshot["recovery_until"])

    async def test_startup_reconcile_accepts_float_stored_and_renewed_expiry(
        self,
    ):
        store = StateStore(self.tmp_path / "state.json")
        store.save(
            {
                "lease_id": "lease-stored-float",
                "epoch": 7,
                "expires_at": self.clock.timestamp() + 1800.75,
                "domain": "PADDLEOCR",
                "server_id": "srv-71",
                "engines": ["vl"],
                "state": "ready",
                "updated_at": self.clock.now.isoformat(),
            }
        )
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [
            LeaseInfo(
                lease_id="lease-stored-float",
                epoch=7,
                server_id="srv-71",
                gpus=[0],
                workers=1,
                expires_at=self.clock.timestamp() + 3600.5,
            )
        ]

        service = self.make_service(state_store=store)
        snapshot = await service.startup_reconcile()

        self.assertEqual(len(self.lease.renew_calls), 1)
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(
            snapshot["lease"]["expires_at"],
            self.clock.timestamp() + 3600.5,
        )
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])

    async def test_startup_reconcile_rejects_out_of_range_stored_expiry(
        self,
    ):
        store = StateStore(self.tmp_path / "state.json")
        store.save(
            {
                "lease_id": "lease-overflow",
                "epoch": 7,
                "expires_at": 1e300,
                "domain": "PADDLEOCR",
                "server_id": "srv-71",
                "engines": ["vl"],
                "state": "ready",
                "updated_at": self.clock.now.isoformat(),
            }
        )

        service = self.make_service(state_store=store)
        snapshot = await service.startup_reconcile()

        self.assertEqual(self.lease.renew_calls, [])
        self.assertIsNone(snapshot["lease"])
        self.assertNotEqual(snapshot["state"], "error")

    async def test_startup_adopted_lease_requires_health_for_loaded(self):
        store = StateStore(self.tmp_path / "state.json")
        store.save(
            {
                "lease_id": "lease-stored",
                "epoch": 7,
                "expires_at": self.clock.timestamp() + 1800,
                "domain": "PADDLEOCR",
                "server_id": "srv-71",
                "engines": ["vl"],
                "state": "ready",
                "updated_at": self.clock.now.isoformat(),
            }
        )
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [
            LeaseInfo(
                lease_id="lease-stored",
                epoch=7,
                server_id="srv-71",
                gpus=[0],
                workers=1,
                expires_at=self.clock.timestamp() + 3600,
            )
        ]
        self.engines.health_value = False

        service = self.make_service(state_store=store)
        snapshot = await service.startup_reconcile()
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertNotEqual(snapshot["state"], "ready")
        self.assertEqual(self.engines.health_calls, ["vl"])

        snapshot = await service.ensure("vl", "r1", 30)
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(snapshot["state"], "ready")

    async def test_startup_stop_failure_still_stops_other_engines(self):
        self.agent.states = {
            "vl-a": "running",
            "vl-b": "running",
            "v6-a": "running",
        }
        self.engines.stop_queue = [
            EngineStopError({"v6": RuntimeError("stop failed")})
        ]
        service = self.make_service()
        snapshot = await service.startup_reconcile()
        self.assertEqual(self.engines.stop_calls, ["v6", "vl"])
        # stop 瞬时失败不是永久 error，也不置 startup_done/watchdog 全域停。
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertTrue(snapshot["startup_pending"])
        self.assertFalse(service._startup_done)
        self.assertEqual(snapshot["last_error"], "startup_stop_failed")
        self.assertIsNotNone(snapshot["startup_retry_at"])
        self.assertEqual(self.agent.states["vl-a"], "exited")
        self.assertEqual(self.agent.states["v6-a"], "running")

    async def test_startup_stop_retry_recovers_without_domain_error(self):
        self.agent.states = {
            "vl-a": "running",
            "vl-b": "running",
            "v6-a": "running",
        }
        self.engines.stop_queue = [
            EngineStopError({"v6": RuntimeError("stop failed")})
        ]
        service = self.make_service()
        snapshot = await service.startup_reconcile()
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertNotEqual(snapshot["state"], "error")
        self.assertEqual(snapshot["last_error"], "startup_stop_failed")
        self.assertFalse(service._startup_done)

        await self.tick_at(self.clock.now + timedelta(seconds=1))
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertEqual(snapshot["state"], "idle")
        self.assertIsNone(snapshot["last_error"])
        self.assertEqual(self.engines.stop_calls, ["v6", "vl", "v6"])
        self.assertEqual(self.agent.states["v6-a"], "exited")

    async def test_startup_reconcile_rejects_unverified_stored_lease(self):
        store = StateStore(self.tmp_path / "state.json")
        store.save(
            {
                "lease_id": "lease-stored",
                "epoch": 7,
                "expires_at": self.clock.timestamp() + 1800,
                "domain": "PADDLEOCR",
                "server_id": "srv-71",
                "engines": ["vl"],
                "state": "ready",
                "updated_at": self.clock.now.isoformat(),
            }
        )
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [LeaseError("lost", status=404)]

        service = self.make_service(state_store=store)
        snapshot = await service.startup_reconcile()
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(self.engines.stop_calls, ["vl"])
        # 显式 lost 先受控清理，不能直接当作健康 unleased 完成。
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertTrue(snapshot["startup_pending"])
        self.assertFalse(service._startup_done)

        await self.tick_at(self.clock.now + timedelta(seconds=1))
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertEqual(snapshot["state"], "idle")

    async def test_startup_reconcile_dry_run_only_reads(self):
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        settings = make_settings(dry_run=True, takeover=False)
        service = self.make_service(settings=settings)
        snapshot = await service.startup_reconcile()
        self.assertEqual(self.engines.stop_calls, [])
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(self.engines.gpu_calls, 0)
        self.assertTrue(snapshot["dry_run"])
        self.assertFalse(snapshot["write_operations_available"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])

    async def test_release_before_startup_is_refused(self):
        service = self.make_service()
        with self.assertRaises(ServiceError) as ctx:
            service.request_release()
        self.assertEqual(ctx.exception.code, "startup_required")


class SnapshotTest(ServiceTestBase):
    async def test_snapshot_has_no_request_ids_or_secrets(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-secret-id", "start")
        snapshot = service.snapshot()
        payload = json.dumps(snapshot, ensure_ascii=False)
        self.assertNotIn("req-secret-id", payload)
        self.assertNotIn("controller.token", payload)
        self.assertIn("state", snapshot)
        self.assertIn("lease", snapshot)
        self.assertIn("engines", snapshot)
        self.assertIn("inflight", snapshot)
        self.assertIn("ensure_waiters", snapshot)
        self.assertEqual(
            set(snapshot["engines"]),
            {"vl", "v6"},
        )

    async def test_tick_on_disabled_service_is_noop(self):
        service = self.make_service(settings=make_settings(enabled=False))
        snapshot = await service.tick(self.clock.now)
        self.assertEqual(snapshot["state"], "disabled")
        self.assertEqual(self.engines.gpu_calls, 0)


if __name__ == "__main__":
    unittest.main()
