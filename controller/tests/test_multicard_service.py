"""多卡控制器核心测试（Task 2）。

覆盖：
- 容器后端适配（Agent / Docker CLI）；
- VL only / v6 only / 共卡；
- 并发容量与多卡租约；
- 空闲回收与单卡退租（停止失败、GPU 未达标不退）；
- 中心配置失败保留旧值；
- 租约丢失只清理对应卡；
- touch 活动与状态字段。
"""

from __future__ import annotations

import asyncio
import json
import unittest
from dataclasses import replace
from unittest import mock

import httpx

from controller.card_cleanup import CardCleaner, CardCleanupError
from controller.center_config import AllowedConfig, make_group_id
from controller.config import ControllerSettings
from controller.lease import (
    LeaseConflict,
    LeaseError,
    LeaseInfo,
    LeaseProtocolError,
)
from controller.multicard import (
    AgentContainerBackend,
    CapacityWaitTimeoutError,
    ContainerBackendError,
    DockerCliBackend,
    MultiCardService,
    NoAllowedGpuError,
)
from controller.multicard_config import CardEngineSpec, CardSpec, CardSpecs
from controller.service import (
    ActivityLimitError,
    EngineNotLoadedError,
    ServiceDisabledError,
    WriteUnavailableError,
)


class FakeClock:
    def __init__(self, now: float = 1000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_settings(**overrides) -> ControllerSettings:
    values = {
        "enabled": True,
        "dry_run": False,
        "takeover": True,
        "lease_ttl_s": 3600,
        "idle_grace_s": 5,
        "stop_retry_base_s": 2,
        "release_retry_base_s": 2,
        "gpu_free_mb_threshold": 1024,
        "instance_capacity": 1,
        "config_ttl_s": 60,
        "controller_token_file": "/etc/paddleocr/controller.token",
    }
    values.update(overrides)
    return ControllerSettings(**values)


def make_engine_spec(gpu: int, engine: str, port: int) -> CardEngineSpec:
    if engine == "vl":
        containers = (f"c{gpu}-vl-a", f"c{gpu}-vl-b")
    else:
        containers = (f"c{gpu}-v6",)
    return CardEngineSpec(
        containers=containers,
        health_urls=(f"http://127.0.0.1:{port}/health",),
        upstream=f"http://127.0.0.1:{port}",
    )


def make_card_specs(gpus=(0, 1)) -> CardSpecs:
    cards = {}
    for gpu in gpus:
        cards[gpu] = CardSpec(
            gpu=gpu,
            vl=make_engine_spec(gpu, "vl", 17000 + gpu * 10),
            v6=make_engine_spec(gpu, "v6", 18000 + gpu * 10),
        )
    return CardSpecs(
        front={
            "vl": {"listen": "127.0.0.1:7862"},
            "v6": {"listen": "127.0.0.1:5561"},
        },
        cards=cards,
    )


class FakeLeaseClient:
    def __init__(self, clock: FakeClock, ttl_s: int = 3600) -> None:
        self.clock = clock
        self.ttl_s = ttl_s
        self.acquire_calls: list[dict] = []
        self.renew_calls: list[LeaseInfo] = []
        self.release_calls: list[LeaseInfo] = []
        self.fail_renew: dict[str, Exception] = {}
        self.fail_acquire: dict[int, Exception] = {}
        self.fail_release: dict[str, Exception] = {}
        self._next = 0

    def _make_lease(self, gpu: int, group_id: str) -> LeaseInfo:
        self._next += 1
        return LeaseInfo(
            lease_id=f"lease-{gpu}-{self._next}",
            epoch=3,
            server_id="server-70",
            gpus=[gpu],
            workers=1,
            expires_at=self.clock.now + self.ttl_s,
            group_id=group_id,
        )

    async def acquire(self, wait_s, *, gpus=None, group_id=None):
        gpu = list(gpus)[0]
        self.acquire_calls.append(
            {"wait_s": wait_s, "gpus": list(gpus), "group_id": group_id}
        )
        if gpu in self.fail_acquire:
            raise self.fail_acquire[gpu]
        return self._make_lease(gpu, group_id or "default")

    async def renew(self, lease: LeaseInfo) -> LeaseInfo:
        self.renew_calls.append(lease)
        exc = self.fail_renew.get(lease.lease_id)
        if exc is not None:
            raise exc
        return replace(lease, expires_at=self.clock.now + self.ttl_s)

    async def release(self, lease: LeaseInfo) -> None:
        self.release_calls.append(lease)
        exc = self.fail_release.get(lease.lease_id)
        if exc is not None:
            raise exc


class FakeAgent:
    def __init__(self) -> None:
        self.used = {0: 0, 1: 0, 2: 0}
        self.calls: list[int | None] = []
        self.error: Exception | None = None

    async def gpu_used_mb(self, gpu_index=None) -> int:
        self.calls.append(gpu_index)
        if self.error is not None:
            raise self.error
        return self.used.get(gpu_index, 0)


class BlockingGpuAgent(FakeAgent):
    """可在后续 gpu_used_mb 调用上阻塞，用于构造退租/清卡并发窗口。"""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()
        self.allow = asyncio.Event()
        self.block = False

    async def gpu_used_mb(self, gpu_index=None) -> int:
        self.calls.append(gpu_index)
        if self.block:
            self.started.set()
            await self.allow.wait()
        return self.used.get(gpu_index, 0)


class FakeCleaner:
    def __init__(self, error=None) -> None:
        self.error = error
        self.calls: list[tuple[int, int]] = []
        self.waits: list[float | None] = []

    async def prepare(
        self, gpu, agent, threshold, *, wait_s=None
    ) -> None:
        self.calls.append((gpu, threshold))
        self.waits.append(wait_s)
        if self.error is not None:
            raise self.error


class FakeBackend:
    def __init__(self) -> None:
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.states: dict[str, str] = {}
        self.fail_start: set[str] = set()
        self.fail_stop: set[str] = set()

    async def start(self, name: str) -> None:
        if name in self.fail_start:
            raise ContainerBackendError(f"start failed: {name}")
        self.started.append(name)
        self.states[name] = "running"

    async def stop(self, name: str) -> None:
        if name in self.fail_stop:
            raise ContainerBackendError(f"stop failed: {name}")
        self.stopped.append(name)
        self.states[name] = "exited"

    async def list_states(self) -> dict[str, str]:
        return dict(self.states)


class BlockingStopBackend(FakeBackend):
    """stop 指定容器时阻塞在事件上，用于构造租约丢失清理窗口。"""

    def __init__(self) -> None:
        super().__init__()
        self.block_names: set[str] = set()
        self.stop_started = asyncio.Event()
        self.allow_stop = asyncio.Event()

    async def stop(self, name: str) -> None:
        if name in self.block_names:
            self.stop_started.set()
            await self.allow_stop.wait()
        await super().stop(name)


class FakeCenterConfig:
    def __init__(self, result: AllowedConfig) -> None:
        self.result = result
        self.calls = 0

    async def fetch(self) -> AllowedConfig:
        self.calls += 1
        if callable(self.result):
            return self.result()
        return self.result


async def healthy_getter(url: str) -> int:
    return 200


class ServiceHarness:
    def __init__(
        self,
        *,
        gpus=(0, 1),
        allowed: AllowedConfig | None = None,
        settings_kwargs=None,
        http_get=None,
        agent=None,
        backend=None,
        center_config=None,
        max_activity_entries: int | None = None,
        card_cleaner=None,
    ) -> None:
        self.clock = FakeClock()
        self.settings = make_settings(**(settings_kwargs or {}))
        self.card_specs = make_card_specs(gpus)
        self.lease = FakeLeaseClient(self.clock, self.settings.lease_ttl_s)
        self.agent = agent or FakeAgent()
        self.backend = backend or FakeBackend()
        self.center_config = center_config or FakeCenterConfig(
            allowed
            or AllowedConfig(
                server_id="server-70",
                epoch=1,
                revision=2,
                vl_gpus=(0, 1),
                v6_gpus=(0, 1),
            )
        )
        self.health_urls: list[str] = []

        async def getter(url: str) -> int:
            self.health_urls.append(url)
            if http_get is not None:
                result = http_get(url)
                if asyncio.iscoroutine(result):
                    result = await result
                return result
            return await healthy_getter(url)

        service_kwargs = {
            "clock": self.clock,
            "sleep": asyncio.sleep,
            "http_get": getter,
        }
        if max_activity_entries is not None:
            service_kwargs["max_activity_entries"] = max_activity_entries
        if card_cleaner is not None:
            service_kwargs["card_cleaner"] = card_cleaner
        self.service = MultiCardService(
            self.settings,
            self.card_specs,
            self.lease,
            self.agent,
            self.backend,
            self.center_config,
            **service_kwargs,
        )

    async def start(self) -> MultiCardService:
        await self.service.startup()
        return self.service


class EnsureRoutingTest(unittest.IsolatedAsyncioTestCase):
    async def test_vl_only_acquires_card0_and_starts_only_vl(self):
        h = ServiceHarness()
        service = await h.start()

        await service.ensure("vl", "req-vl", 5)

        self.assertEqual(
            h.lease.acquire_calls,
            [
                {
                    "wait_s": 5,
                    "gpus": [0],
                    "group_id": make_group_id("PADDLEOCR", [0]),
                }
            ],
        )
        # VL 两个容器按配置顺序启动；v6 不启动。
        self.assertEqual(h.backend.started, ["c0-vl-a", "c0-vl-b"])
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertTrue(card0["vl"]["loaded"])
        self.assertTrue(card0["vl"]["healthy"])
        self.assertEqual(card0["vl"]["active"], 1)
        self.assertEqual(card0["v6"]["state"], "stopped")
        self.assertFalse(card0["v6"]["loaded"])
        # 健康检查覆盖全部 health_urls。
        self.assertIn("http://127.0.0.1:17000/health", h.health_urls)
        self.assertIsNotNone(card0["lease_id"])
        self.assertEqual(len(snap["leases"]), 1)

    async def test_v6_only_acquires_card0_and_starts_only_v6(self):
        h = ServiceHarness()
        service = await h.start()

        await service.ensure("v6", "req-v6", 5)

        self.assertEqual(
            [call["gpus"] for call in h.lease.acquire_calls], [[0]]
        )
        self.assertEqual(h.backend.started, ["c0-v6"])
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["v6"]["state"], "ready")
        self.assertEqual(card0["v6"]["active"], 1)
        self.assertEqual(card0["vl"]["state"], "stopped")

    async def test_vl_and_v6_co_locate_on_same_card_single_lease(self):
        h = ServiceHarness()
        service = await h.start()

        await asyncio.gather(
            service.ensure("vl", "req-vl", 5),
            service.ensure("v6", "req-v6", 5),
        )

        self.assertEqual(len(h.lease.acquire_calls), 1)
        self.assertEqual(h.lease.acquire_calls[0]["gpus"], [0])
        self.assertEqual(
            h.lease.acquire_calls[0]["group_id"],
            make_group_id("PADDLEOCR", [0]),
        )
        self.assertEqual(
            h.backend.started, ["c0-vl-a", "c0-vl-b", "c0-v6"]
        )
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertEqual(card0["v6"]["state"], "ready")
        self.assertEqual(len(snap["leases"]), 1)

    async def test_sequential_v6_joins_existing_vl_lease(self):
        h = ServiceHarness()
        service = await h.start()

        await service.ensure("vl", "req-vl", 5)
        await service.ensure("v6", "req-v6", 5)

        self.assertEqual(len(h.lease.acquire_calls), 1)
        self.assertEqual(h.backend.started, ["c0-vl-a", "c0-vl-b", "c0-v6"])

    async def test_no_allowed_gpu_raises_immediately(self):
        h = ServiceHarness(
            allowed=AllowedConfig(
                server_id="s", epoch=1, revision=1, vl_gpus=(), v6_gpus=()
            )
        )
        service = await h.start()

        with self.assertRaises(NoAllowedGpuError):
            await service.ensure("vl", "req-1", 5)
        self.assertEqual(h.lease.acquire_calls, [])

    async def test_unsorted_allowed_gpus_acquire_ascending(self):
        h = ServiceHarness(
            allowed=AllowedConfig(
                server_id="s", epoch=1, revision=1, vl_gpus=(1, 0), v6_gpus=(1, 0)
            )
        )
        service = await h.start()

        await service.ensure("vl", "req-1", 5)

        self.assertEqual(h.lease.acquire_calls[0]["gpus"], [0])

    async def test_disabled_settings_rejects_writes(self):
        h = ServiceHarness(settings_kwargs={"enabled": False})
        await h.start()

        with self.assertRaises(ServiceDisabledError):
            await h.service.ensure("vl", "req-1", 5)

    async def test_write_unavailable_when_dry_run(self):
        h = ServiceHarness(settings_kwargs={"dry_run": True})
        with self.assertRaises(WriteUnavailableError):
            await h.service.ensure("vl", "req-1", 5)


class MultiCardConcurrencyTest(unittest.IsolatedAsyncioTestCase):
    async def test_capacity_timeout_when_single_card_full(self):
        h = ServiceHarness(
            gpus=(0,),
            allowed=AllowedConfig(
                server_id="s", epoch=1, revision=1, vl_gpus=(0,), v6_gpus=(0,)
            ),
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 50)

        async def fast_sleep(_seconds):
            h.clock.advance(0.5)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-2", 2)
        self.assertEqual(len(h.lease.acquire_calls), 1)
        self.assertEqual(h.backend.started, ["c0-vl-a", "c0-vl-b"])

    async def test_two_concurrent_vl_lease_two_cards(self):
        h = ServiceHarness()
        service = await h.start()

        await asyncio.gather(
            service.ensure("vl", "req-1", 5),
            service.ensure("vl", "req-2", 5),
        )

        self.assertEqual(
            [call["gpus"] for call in h.lease.acquire_calls],
            [[0], [1]],
        )
        self.assertEqual(
            [call["group_id"] for call in h.lease.acquire_calls],
            [
                make_group_id("PADDLEOCR", [0]),
                make_group_id("PADDLEOCR", [1]),
            ],
        )
        self.assertEqual(
            h.backend.started,
            ["c0-vl-a", "c0-vl-b", "c1-vl-a", "c1-vl-b"],
        )
        snap = service.snapshot()
        self.assertEqual(snap["cards"][0]["vl"]["active"], 1)
        self.assertEqual(snap["cards"][1]["vl"]["active"], 1)
        self.assertEqual(len(snap["leases"]), 2)

        # 两个并发请求 touch start 后分别代理到各自卡，第三代理被容量拒绝。
        await service.touch("vl", "req-1", "start")
        await service.touch("vl", "req-2", "start")
        first = await service.select_proxy_instance("vl", wait_s=0)
        second = await service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        self.assertEqual({first.gpu, second.gpu}, {0, 1})
        self.assertIsNone(
            await service.select_proxy_instance("vl", wait_s=0)
        )
        self.assertTrue(service.release_proxy_selection(first))
        self.assertTrue(service.release_proxy_selection(second))
        await service.touch("vl", "req-1", "end")
        await service.touch("vl", "req-2", "end")


class IdleReleaseTest(unittest.IsolatedAsyncioTestCase):
    async def test_idle_card1_released_alone_and_card0_kept(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.ensure("vl", "req-2", 5)
        # 需求 2（active 1 + waiter 1）→ 第二张卡；req-1 在卡0，req-2 在卡1。
        await service.touch("vl", "req-2", "end")
        h.clock.advance(6)
        await service.tick()

        # 仅卡1停止并按反向顺序 stop 其容器。
        self.assertEqual(
            h.backend.stopped, ["c1-vl-b", "c1-vl-a"]
        )
        released_gpus = [
            call.gpus[0] for call in h.lease.release_calls
        ]
        self.assertEqual(released_gpus, [1])
        snap = service.snapshot()
        cards_by_gpu = {card["gpu"]: card for card in snap["cards"]}
        self.assertEqual(cards_by_gpu[1]["vl"]["state"], "stopped")
        self.assertIsNone(cards_by_gpu[1]["lease_id"])
        self.assertEqual(cards_by_gpu[0]["vl"]["state"], "ready")
        self.assertEqual(cards_by_gpu[0]["vl"]["active"], 1)
        self.assertIsNotNone(cards_by_gpu[0]["lease_id"])
        self.assertEqual(len(snap["leases"]), 1)

    async def test_stop_failure_blocks_release_then_retries(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.touch("vl", "req-1", "end")
        h.backend.fail_stop.add("c0-vl-b")

        h.clock.advance(6)
        await service.tick()

        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["vl"]["state"], "stop_failed")
        self.assertEqual(h.lease.release_calls, [])
        self.assertIsNotNone(card0["lease_id"])
        self.assertEqual(len(snap["leases"]), 1)

        # 恢复后到达退避重试时间，停止成功并退租。
        h.backend.fail_stop.clear()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()

        self.assertEqual(h.lease.release_calls[0].gpus, [0])
        snap = service.snapshot()
        self.assertEqual(snap["cards"][0]["vl"]["state"], "stopped")
        self.assertIsNone(snap["cards"][0]["lease_id"])
        self.assertEqual(snap["leases"], [])

    async def test_gpu_busy_blocks_release_until_threshold(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.touch("vl", "req-1", "end")
        h.agent.used[0] = 2048

        h.clock.advance(6)
        await service.tick()

        snap = service.snapshot()
        self.assertEqual(snap["cards"][0]["vl"]["state"], "stopped")
        self.assertEqual(h.lease.release_calls, [])
        self.assertIsNotNone(snap["cards"][0]["lease_id"])

        h.agent.used[0] = 1024
        h.clock.advance(h.settings.release_retry_base_s + 1)
        await service.tick()

        self.assertEqual(h.lease.release_calls[0].gpus, [0])
        snap = service.snapshot()
        self.assertIsNone(snap["cards"][0]["lease_id"])

    async def test_gpu_query_error_blocks_release(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.touch("vl", "req-1", "end")
        h.agent.error = RuntimeError("gpu list down")

        h.clock.advance(6)
        await service.tick()

        self.assertEqual(h.lease.release_calls, [])
        self.assertIsNotNone(service.snapshot()["cards"][0]["lease_id"])

    async def test_release_reserves_card_and_aborts_when_ensure_arrives(self):
        agent = BlockingGpuAgent()
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        h = ServiceHarness(
            gpus=(0,), allowed=allowed, agent=agent
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        first_lease_id = service.snapshot()["cards"][0]["lease_id"]
        await service.touch("vl", "req-1", "end")
        agent.block = True
        h.clock.advance(6)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(agent.started.wait(), 2)
        self.assertEqual(
            service.snapshot()["cards"][0]["lease_state"], "releasing"
        )

        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-2", 5)
        )
        for _ in range(100):
            if service._waiters["vl"] > 0:
                break
            await asyncio.sleep(0.005)
        self.assertGreater(service._waiters["vl"], 0)

        agent.allow.set()
        await asyncio.wait_for(tick_task, 2)
        await asyncio.wait_for(ensure_task, 2)

        # 新契约：释放/停止期间不回退释放；等待者在卡释放后重新 acquire。
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(len(h.lease.acquire_calls), 2)
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "held")
        self.assertIsNotNone(card0["lease_id"])
        self.assertNotEqual(card0["lease_id"], first_lease_id)
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertEqual(card0["vl"]["active"], 1)

    async def test_require_idle_recheck_blocks_stop_when_request_active(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        card = service._cards[0]

        stopped = await service._run_stop_slot(
            card, "vl", require_idle=True
        )

        self.assertFalse(stopped)
        self.assertEqual(card.vl.state, "ready")
        self.assertEqual(h.backend.stopped, [])

        await service.touch("vl", "req-1", "end")
        stopped = await service._run_stop_slot(
            card, "vl", require_idle=True
        )
        self.assertTrue(stopped)
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )

    async def test_proxy_capacity_same_request_not_double_counted(self):
        # 容量 1：同一请求 ensure 预约 + 代理转发不重复计数，可正常代理。
        h1 = ServiceHarness(settings_kwargs={"instance_capacity": 1})
        service1 = await h1.start()
        await service1.ensure("vl", "req-1", 5)
        await service1.touch("vl", "req-1", "start")

        selection = await service1.select_proxy_instance(
            "vl", wait_s=0
        )
        self.assertIsNotNone(selection)
        self.assertEqual(selection.gpu, 0)
        state = service1.snapshot()["cards"][0]["vl"]
        self.assertEqual(state["active_requests"], 1)
        self.assertEqual(state["proxy_active"], 1)
        self.assertEqual(state["active"], 1)
        # 第二代理请求没有对应 ensure 预约，被拒绝。
        self.assertIsNone(
            await service1.select_proxy_instance("vl", wait_s=0)
        )
        self.assertTrue(service1.release_proxy_selection(selection))
        state = service1.snapshot()["cards"][0]["vl"]
        self.assertEqual(state["proxy_active"], 0)
        self.assertEqual(state["active"], 1)
        # 释放后同一 ensure 预约可再次被代理。
        again = await service1.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(again)
        self.assertTrue(service1.release_proxy_selection(again))
        result = await service1.touch("vl", "req-1", "end")
        self.assertEqual(result["active_count"], 0)
        state = service1.snapshot()["cards"][0]["vl"]
        self.assertEqual(state["active_requests"], 0)
        self.assertEqual(state["active"], 0)

        # 未经 ensure 预约的直连代理返回无实例。
        self.assertIsNone(
            await service1.select_proxy_instance("vl", wait_s=0)
        )

    async def test_proxy_requires_reservation_and_respects_capacity(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        h2 = ServiceHarness(
            gpus=(0,),
            allowed=allowed,
            settings_kwargs={"instance_capacity": 2},
        )
        service2 = await h2.start()
        await service2.ensure("vl", "req-1", 5)

        first = await service2.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(first)
        # capacity=2 但只有 1 个 ensure 预约，第二个代理请求仍被拒。
        self.assertIsNone(
            await service2.select_proxy_instance("vl", wait_s=0)
        )
        self.assertTrue(service2.release_proxy_selection(first))

        # 两个 ensure 预约后可各对应一个 proxy_active，总数不超 capacity。
        await service2.ensure("vl", "req-2", 5)
        first = await service2.select_proxy_instance("vl", wait_s=0)
        second = await service2.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(first)
        self.assertIsNotNone(second)
        state = service2.snapshot()["cards"][0]["vl"]
        self.assertEqual(state["active_requests"], 2)
        self.assertEqual(state["proxy_active"], 2)
        self.assertEqual(state["active"], 2)
        self.assertIsNone(
            await service2.select_proxy_instance("vl", wait_s=0)
        )
        self.assertTrue(service2.release_proxy_selection(first))
        self.assertTrue(service2.release_proxy_selection(second))
        await service2.touch("vl", "req-1", "end")
        await service2.touch("vl", "req-2", "end")
        self.assertEqual(
            service2.snapshot()["cards"][0]["vl"]["active"], 0
        )
        self.assertIsNone(
            await service2.select_proxy_instance("vl", wait_s=0)
        )

    async def test_partial_start_cleanup_failure_keeps_pending_stop(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        h = ServiceHarness(gpus=(0,), allowed=allowed)
        service = await h.start()
        h.backend.fail_start.add("c0-vl-b")
        h.backend.fail_stop.add("c0-vl-a")

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(h.backend.started, ["c0-vl-a"])
        self.assertEqual(h.lease.release_calls, [])
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["vl"]["state"], "stop_failed")
        self.assertIsNotNone(card0["lease_id"])

        h.backend.fail_stop.clear()
        h.backend.fail_start.clear()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()

        self.assertEqual(h.backend.stopped, ["c0-vl-a"])
        self.assertEqual(len(h.lease.release_calls), 1)
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertIsNone(card0["lease_id"])

    async def test_defer_release_identity_mismatch_restores_held(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        card = service._cards[0]
        original = card.lease
        self.assertIsNotNone(original)
        card.lease = LeaseInfo(
            lease_id="lease-other",
            epoch=original.epoch + 5,
            server_id=original.server_id,
            gpus=[0],
            workers=1,
            expires_at=original.expires_at,
            group_id=original.group_id,
        )
        card.lease_state = "releasing"

        service._defer_release_locked(
            card,
            original.lease_id,
            original.epoch,
            h.clock.now,
            "release_error",
            gpu_free=True,
        )

        snap = service.snapshot()["cards"][0]
        self.assertEqual(snap["lease_state"], "held")
        self.assertEqual(snap["lease_id"], "lease-other")

    async def test_release_identity_mismatch_keeps_current_lease(self):
        from controller.lease import LeaseInfo

        agent = BlockingGpuAgent()
        h = ServiceHarness(agent=agent)
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.touch("vl", "req-1", "end")
        agent.block = True
        h.clock.advance(6)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(agent.started.wait(), 2)
        card = service._cards[0]
        original = card.lease
        self.assertIsNotNone(original)
        card.lease = LeaseInfo(
            lease_id="lease-new",
            epoch=original.epoch + 1,
            server_id=original.server_id,
            gpus=[0],
            workers=1,
            expires_at=original.expires_at + 100,
            group_id=original.group_id,
        )

        agent.allow.set()
        await asyncio.wait_for(tick_task, 2)

        self.assertEqual(h.lease.release_calls, [])
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_id"], "lease-new")
        self.assertEqual(card0["lease_state"], "held")


class StopCancellationTest(unittest.IsolatedAsyncioTestCase):
    async def test_run_stop_slot_cancel_marks_retryable_stop_failed(self):
        backend = BlockingStopBackend()
        h = ServiceHarness(backend=backend)
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.touch("vl", "req-1", "end")
        card = service._cards[0]
        backend.block_names.add("c0-vl-b")

        task = asyncio.create_task(service._run_stop_slot(card, "vl"))
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        slot = card.vl
        self.assertEqual(slot.state, "stop_failed")
        self.assertEqual(
            slot.pending_stop, ("c0-vl-b", "c0-vl-a")
        )
        self.assertIsNotNone(slot.retry_at)
        self.assertGreater(slot.stop_backoff_s, 0)
        self.assertEqual(slot.last_error, "stopping_cancelled")
        self.assertEqual(h.lease.release_calls, [])

        backend.allow_stop.set()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()
        self.assertEqual(
            backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        snap = service.snapshot()
        self.assertEqual(snap["cards"][0]["vl"]["state"], "stopped")
        self.assertIsNone(snap["cards"][0]["lease_id"])

    async def test_force_stop_slot_cancel_marks_retryable_stop_failed(self):
        backend = BlockingStopBackend()
        h = ServiceHarness(backend=backend)
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.touch("vl", "req-1", "end")
        card = service._cards[0]
        backend.block_names.add("c0-vl-b")

        task = asyncio.create_task(
            service._force_stop_slot(card, "vl")
        )
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        slot = card.vl
        self.assertEqual(slot.state, "stop_failed")
        self.assertEqual(
            slot.pending_stop, ("c0-vl-b", "c0-vl-a")
        )
        self.assertIsNotNone(slot.retry_at)
        self.assertIsNotNone(slot.stop_backoff_s)
        self.assertEqual(h.lease.release_calls, [])

        backend.allow_stop.set()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()
        self.assertEqual(
            backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        snap = service.snapshot()
        self.assertEqual(snap["cards"][0]["vl"]["state"], "stopped")
        self.assertIsNone(snap["cards"][0]["lease_id"])

    async def test_lease_lost_cancel_keeps_cleaning_retryable(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        backend = BlockingStopBackend()
        h = ServiceHarness(
            gpus=(0,), allowed=allowed, backend=backend
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        old_lease = service.snapshot()["cards"][0]["lease_id"]
        h.lease.fail_renew[old_lease] = LeaseError(
            "lease lost", status=404, detail="lease lost"
        )
        backend.block_names.add("c0-vl-b")
        h.clock.advance(1300)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        tick_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await tick_task

        card = service._cards[0]
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["lease_state"], "cleaning")
        self.assertEqual(card0["vl"]["state"], "stop_failed")
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(
            card.vl.pending_stop, ("c0-vl-b", "c0-vl-a")
        )
        self.assertIsNotNone(card.vl.retry_at)
        self.assertIsNotNone(card.vl.stop_backoff_s)
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(len(h.lease.acquire_calls), 1)

        backend.allow_stop.set()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(
            backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )

    async def test_lease_lost_gather_cancel_marks_all_active_engines(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        backend = BlockingStopBackend()
        v6_health_started = asyncio.Event()

        async def http_get(url: str) -> int:
            if ":18000/" in url:
                v6_health_started.set()
                await asyncio.Event().wait()
            return 200

        h = ServiceHarness(
            gpus=(0,),
            allowed=allowed,
            backend=backend,
            http_get=http_get,
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        v6_task = asyncio.create_task(
            service.ensure("v6", "req-2", 5)
        )
        await asyncio.wait_for(v6_health_started.wait(), 2)

        old_lease = service.snapshot()["cards"][0]["lease_id"]
        h.lease.fail_renew[old_lease] = LeaseError(
            "lease lost", status=404, detail="lease lost"
        )
        backend.block_names.add("c0-v6")
        h.clock.advance(1300)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        tick_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await tick_task
        v6_task.cancel()
        await asyncio.gather(v6_task, return_exceptions=True)

        card = service._cards[0]
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["lease_state"], "cleaning")
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["vl"]["state"], "stop_failed")
        self.assertEqual(card0["v6"]["state"], "stop_failed")
        self.assertFalse(card0["vl"]["loaded"])
        self.assertFalse(card0["v6"]["loaded"])
        self.assertEqual(
            card.vl.pending_stop, ("c0-vl-b", "c0-vl-a")
        )
        self.assertEqual(card.v6.pending_stop, ("c0-v6",))
        self.assertIsNotNone(card.vl.retry_at)
        self.assertIsNotNone(card.v6.retry_at)
        self.assertGreater(card.vl.stop_backoff_s, 0)
        self.assertGreater(card.v6.stop_backoff_s, 0)
        self.assertEqual(h.lease.release_calls, [])

        backend.allow_stop.set()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()

        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(card0["v6"]["state"], "stopped")
        self.assertIn("c0-vl-b", backend.stopped)
        self.assertIn("c0-vl-a", backend.stopped)
        self.assertIn("c0-v6", backend.stopped)
        self.assertEqual(h.lease.release_calls, [])

    async def test_lease_lost_mid_loop_cancel_marks_remaining_engine(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        backend = BlockingStopBackend()
        h = ServiceHarness(
            gpus=(0,), allowed=allowed, backend=backend
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.ensure("v6", "req-2", 5)
        old_lease = service.snapshot()["cards"][0]["lease_id"]
        h.lease.fail_renew[old_lease] = LeaseError(
            "lease lost", status=404, detail="lease lost"
        )
        backend.block_names.add("c0-v6")
        h.clock.advance(1300)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        tick_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await tick_task

        card = service._cards[0]
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "cleaning")
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(card0["v6"]["state"], "stop_failed")
        self.assertFalse(card0["v6"]["loaded"])
        self.assertEqual(card.v6.pending_stop, ("c0-v6",))
        self.assertIsNotNone(card.v6.retry_at)
        self.assertIsNotNone(card.v6.stop_backoff_s)
        self.assertEqual(h.lease.release_calls, [])

        backend.allow_stop.set()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()

        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(card0["v6"]["state"], "stopped")
        self.assertEqual(
            backend.stopped,
            ["c0-vl-b", "c0-vl-a", "c0-v6"],
        )
        self.assertEqual(h.lease.release_calls, [])

    async def test_cleanup_partial_start_cancel_sets_retry_fields(self):
        backend = BlockingStopBackend()
        h = ServiceHarness(backend=backend)
        service = await h.start()
        card = service._cards[0]
        card.vl.state = "loading"
        backend.block_names.add("c0-vl-b")

        task = asyncio.create_task(
            service._cleanup_partial_start(
                card, "vl", ["c0-vl-a", "c0-vl-b"]
            )
        )
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task

        slot = card.vl
        self.assertEqual(slot.state, "stop_failed")
        self.assertEqual(
            slot.pending_stop, ("c0-vl-b", "c0-vl-a")
        )
        self.assertIsNotNone(slot.retry_at)
        self.assertIsNotNone(slot.stop_backoff_s)
        self.assertEqual(slot.last_error, "stopping_cancelled")

        backend.allow_stop.set()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()
        self.assertEqual(
            backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(slot.state, "stopped")


class ConfigAndLeaseLossTest(unittest.IsolatedAsyncioTestCase):
    async def test_center_config_failure_keeps_last_known_good(self):
        good = AllowedConfig(
            server_id="server-70",
            epoch=5,
            revision=7,
            vl_gpus=(1, 0),
            v6_gpus=(0,),
            updated_at=1000.0,
        )
        h = ServiceHarness(allowed=good)
        service = await h.start()
        self.assertEqual(h.center_config.calls, 1)
        snap = service.snapshot()
        self.assertEqual(snap["config"]["allowed"]["vl"], [0, 1])
        self.assertEqual(snap["config"]["allowed"]["v6"], [0])
        self.assertIsNone(snap["config"]["last_error"])

        h.center_config.result = AllowedConfig(
            server_id="server-70",
            epoch=5,
            revision=7,
            vl_gpus=(1, 0),
            v6_gpus=(0,),
            last_error="中心配置请求失败: HTTP 401",
        )
        await service.refresh_config(force=True)

        snap = service.snapshot()
        self.assertEqual(snap["config"]["allowed"]["vl"], [0, 1])
        self.assertEqual(snap["config"]["allowed"]["v6"], [0])
        self.assertEqual(
            snap["config"]["last_error"], "中心配置请求失败: HTTP 401"
        )
        self.assertEqual(
            snap["last_error"], "中心配置请求失败: HTTP 401"
        )
        # 新请求仍按旧配置升序租卡。
        await service.ensure("vl", "req-1", 5)
        self.assertEqual(h.lease.acquire_calls[0]["gpus"], [0])

    async def test_config_refresh_respects_ttl(self):
        h = ServiceHarness()
        service = await h.start()
        self.assertEqual(h.center_config.calls, 1)

        await service.refresh_config()
        self.assertEqual(h.center_config.calls, 1)

        h.clock.advance(h.settings.config_ttl_s + 1)
        await service.refresh_config()
        self.assertEqual(h.center_config.calls, 2)

    async def test_lease_lost_cleans_only_that_card(self):
        h = ServiceHarness()
        service = await h.start()
        await asyncio.gather(
            service.ensure("vl", "req-1", 5),
            service.ensure("vl", "req-2", 5),
        )
        snap = service.snapshot()
        lease_cards = [
            card for card in snap["cards"] if card["lease_id"] is not None
        ]
        self.assertEqual(len(lease_cards), 2)
        gpu_lost = lease_cards[0]["gpu"]
        lost_lease_id = lease_cards[0]["lease_id"]
        other_gpu = lease_cards[1]["gpu"]
        other_lease_id = lease_cards[1]["lease_id"]
        h.lease.fail_renew[lost_lease_id] = LeaseError(
            "lease lost", status=404, detail="lease lost"
        )

        # 进入续租窗口并触发 tick。
        h.clock.advance(1300)
        await service.tick()

        self.assertEqual(
            h.backend.stopped,
            [f"c{gpu_lost}-vl-b", f"c{gpu_lost}-vl-a"],
        )
        # 丢失的租约不调用 release；另一卡不受影响。
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls], []
        )
        snap = service.snapshot()
        cards_by_gpu = {card["gpu"]: card for card in snap["cards"]}
        self.assertIsNone(cards_by_gpu[gpu_lost]["lease_id"])
        self.assertEqual(cards_by_gpu[gpu_lost]["vl"]["state"], "stopped")
        self.assertEqual(cards_by_gpu[gpu_lost]["vl"]["active"], 0)
        self.assertEqual(cards_by_gpu[other_gpu]["lease_id"], other_lease_id)
        self.assertEqual(cards_by_gpu[other_gpu]["vl"]["state"], "ready")
        self.assertEqual(cards_by_gpu[other_gpu]["vl"]["active"], 1)
        self.assertEqual(
            [lease["lease_id"] for lease in snap["leases"]],
            [other_lease_id],
        )

    async def test_renew_success_updates_card_lease(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        original = service.snapshot()["cards"][0]["lease_id"]
        h.clock.advance(1300)
        await service.tick()

        self.assertEqual(len(h.lease.renew_calls), 1)
        self.assertEqual(h.lease.renew_calls[0].lease_id, original)
        self.assertEqual(h.lease.release_calls, [])
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_id"], original)
        self.assertEqual(card0["vl"]["state"], "ready")

    async def test_renew_protocol_error_treated_as_lease_lost(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        original = service.snapshot()["cards"][0]["lease_id"]
        h.lease.fail_renew[original] = LeaseProtocolError(
            "bad renew payload", status=200
        )
        h.clock.advance(1300)
        await service.tick()

        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(h.lease.release_calls, [])
        card0 = service.snapshot()["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")

    async def test_config_shrink_new_requests_use_only_allowed_cards(self):
        h = ServiceHarness(
            allowed=AllowedConfig(
                server_id="server-70",
                epoch=1,
                revision=2,
                vl_gpus=(0, 1),
                v6_gpus=(0, 1),
            ),
            settings_kwargs={"instance_capacity": 2},
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        self.assertEqual(h.lease.acquire_calls[0]["gpus"], [0])

        # 允许列表收缩为仅卡1；卡0 已有实例不打断，但新请求不得落卡0。
        h.center_config.result = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=3,
            vl_gpus=(1,),
            v6_gpus=(1,),
        )
        await service.refresh_config(force=True)
        await service.ensure("vl", "req-2", 5)

        self.assertEqual(
            [call["gpus"] for call in h.lease.acquire_calls],
            [[0], [1]],
        )
        snap = service.snapshot()
        cards_by_gpu = {card["gpu"]: card for card in snap["cards"]}
        self.assertEqual(cards_by_gpu[0]["vl"]["state"], "ready")
        self.assertEqual(cards_by_gpu[0]["vl"]["active"], 1)
        self.assertEqual(cards_by_gpu[1]["vl"]["state"], "ready")
        self.assertEqual(cards_by_gpu[1]["vl"]["active"], 1)
        # 代理新请求也只选当前允许的卡1。
        proxy_slot = await service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(proxy_slot)
        self.assertEqual(proxy_slot.gpu, 1)
        await service.release_proxy_instance("vl", 1)
        # 旧卡上的既有请求仍可 heartbeat/end。
        result = await service.touch("vl", "req-1", "heartbeat")
        self.assertEqual(result["active_count"], 2)

    async def test_lease_lost_cleaning_blocks_reacquire_until_stopped(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        backend = BlockingStopBackend()
        h = ServiceHarness(
            gpus=(0,), allowed=allowed, backend=backend
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        old_lease = service.snapshot()["cards"][0]["lease_id"]
        backend.block_names.add("c0-vl-b")
        h.lease.fail_renew[old_lease] = LeaseError(
            "lease lost", status=404, detail="lease lost"
        )
        h.clock.advance(1300)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "cleaning")
        self.assertIsNone(card0["lease_id"])

        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-2", 5)
        )
        for _ in range(100):
            if service._waiters["vl"] > 0:
                break
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        # 清理期间不得重新 acquire/启动同卡容器。
        self.assertEqual(len(h.lease.acquire_calls), 1)
        self.assertEqual(
            backend.started, ["c0-vl-a", "c0-vl-b"]
        )

        backend.allow_stop.set()
        await asyncio.wait_for(tick_task, 2)
        await asyncio.wait_for(ensure_task, 2)

        self.assertEqual(len(h.lease.acquire_calls), 2)
        self.assertEqual(h.lease.release_calls, [])
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "held")
        self.assertNotEqual(card0["lease_id"], old_lease)
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertEqual(card0["vl"]["active"], 1)
        self.assertEqual(
            backend.started,
            ["c0-vl-a", "c0-vl-b", "c0-vl-a", "c0-vl-b"],
        )

    async def test_lease_lost_stop_failure_stays_cleaning_until_retry(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        h = ServiceHarness(gpus=(0,), allowed=allowed)
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        old_lease = service.snapshot()["cards"][0]["lease_id"]
        h.lease.fail_renew[old_lease] = LeaseError(
            "lease lost", status=404, detail="lease lost"
        )
        h.backend.fail_stop.add("c0-vl-b")
        h.clock.advance(1300)

        await service.tick()
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["lease_state"], "cleaning")
        self.assertEqual(card0["vl"]["state"], "stop_failed")
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(len(h.lease.acquire_calls), 1)

        h.backend.fail_stop.clear()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertIsNone(card0["lease_id"])

        await service.ensure("vl", "req-2", 5)
        self.assertEqual(len(h.lease.acquire_calls), 2)
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "held")
        self.assertEqual(card0["vl"]["state"], "ready")


class SnapshotAndTouchTest(unittest.IsolatedAsyncioTestCase):
    async def test_snapshot_and_health_fields_complete(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)

        snap = service.snapshot()
        self.assertEqual(snap["state"], "ready")
        for key in (
            "state",
            "enabled",
            "dry_run",
            "takeover",
            "write_operations_available",
            "lease",
            "engines",
            "inflight",
            "ensure_waiters",
            "operation",
            "recovery_until",
            "last_error",
            "gpu_free",
            "release_retry_at",
            "startup_retry_at",
            "startup_pending",
            "owner_verified",
            "cards",
            "leases",
            "config",
        ):
            self.assertIn(key, snap)
        self.assertEqual(snap["inflight"]["vl"], 1)

        card0 = snap["cards"][0]
        for key in (
            "gpu",
            "group_id",
            "lease_id",
            "epoch",
            "expires_at",
            "vl",
            "v6",
        ):
            self.assertIn(key, card0)
        self.assertEqual(
            card0["group_id"], make_group_id("PADDLEOCR", [0])
        )
        self.assertEqual(card0["epoch"], 3)
        self.assertIsNotNone(card0["expires_at"])
        for engine in ("vl", "v6"):
            slot = card0[engine]
            for key in ("state", "loaded", "healthy", "active"):
                self.assertIn(key, slot)

        config = snap["config"]
        for key in (
            "server_id",
            "epoch",
            "revision",
            "allowed",
            "last_error",
        ):
            self.assertIn(key, config)
        self.assertEqual(config["server_id"], "server-70")
        self.assertEqual(config["allowed"], {"vl": [0, 1], "v6": [0, 1]})

        lease = snap["leases"][0]
        for key in (
            "gpu",
            "group_id",
            "lease_id",
            "epoch",
            "server_id",
            "gpus",
            "workers",
            "expires_at",
        ):
            self.assertIn(key, lease)

        # 状态 JSON 可序列化，不出现 token 字段。
        text = json.dumps(snap)
        self.assertNotIn("token", text.lower())

        health = service.health_snapshot()
        for key in (
            "state",
            "enabled",
            "dry_run",
            "takeover",
            "write_operations_available",
            "lease_held",
            "engines",
            "inflight",
            "gpu_free",
            "startup_pending",
            "owner_verified",
        ):
            self.assertIn(key, health)
        self.assertNotIn("cards", health)
        self.assertNotIn("config", health)
        self.assertNotIn("leases", health)
        self.assertTrue(health["lease_held"])
        self.assertEqual(health["engines"]["vl"]["state"], "ready")
        self.assertTrue(health["engines"]["vl"]["loaded"])
        self.assertEqual(health["engines"]["v6"]["state"], "idle")
        text = json.dumps(health)
        self.assertNotIn("lease-", text)

    async def test_startup_with_stopped_cards_is_idle(self):
        h = ServiceHarness()
        service = await h.start()
        snap = service.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["leases"], [])
        self.assertEqual(len(snap["cards"]), 2)

    async def test_touch_lifecycle_updates_active(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)

        result = await service.touch("vl", "req-1", "start")
        self.assertEqual(result["active_count"], 1)
        h.clock.advance(2)
        await service.touch("vl", "req-1", "heartbeat")
        result = await service.touch("vl", "req-1", "end")
        self.assertEqual(result["active_count"], 0)
        # 未知 end 幂等。
        result = await service.touch("vl", "req-1", "end")
        self.assertEqual(result["active_count"], 0)
        snap = service.snapshot()
        self.assertEqual(snap["inflight"]["vl"], 0)
        self.assertEqual(snap["cards"][0]["vl"]["active"], 0)

    async def test_unknown_start_rejected_even_with_free_capacity(self):
        h = ServiceHarness(settings_kwargs={"instance_capacity": 2})
        service = await h.start()
        await service.ensure("vl", "req-1", 5)

        with self.assertRaises(EngineNotLoadedError):
            await service.touch("vl", "req-9", "start")
        self.assertEqual(service.snapshot()["inflight"]["vl"], 1)

    async def test_unknown_heartbeat_requires_free_capacity(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)

        with self.assertRaises(EngineNotLoadedError):
            await service.touch("vl", "req-9", "heartbeat")
        self.assertEqual(service.snapshot()["inflight"]["vl"], 1)

        h2 = ServiceHarness(settings_kwargs={"instance_capacity": 2})
        service2 = await h2.start()
        await service2.ensure("vl", "req-1", 5)
        result = await service2.touch("vl", "req-9", "heartbeat")
        self.assertEqual(result["active_count"], 2)
        await service2.touch("vl", "req-9", "end")
        self.assertEqual(service2.snapshot()["inflight"]["vl"], 1)

    async def test_activity_limit_rejects_new_entries(self):
        h = ServiceHarness(
            settings_kwargs={"instance_capacity": 2},
            max_activity_entries=1,
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)

        with self.assertRaises(ActivityLimitError):
            await service.ensure("vl", "req-2", 5)
        with self.assertRaises(ActivityLimitError):
            await service.touch("vl", "req-3", "heartbeat")
        self.assertEqual(service.snapshot()["inflight"]["vl"], 1)
        self.assertEqual(service.snapshot()["ensure_waiters"], 0)

    async def test_tick_cleans_stale_activity_entries(self):
        allowed = AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )
        h = ServiceHarness(
            gpus=(0,),
            allowed=allowed,
            settings_kwargs={
                "instance_capacity": 2,
                "activity_stale_s": 10,
                "idle_grace_s": 5,
            },
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.ensure("vl", "req-2", 5)
        self.assertEqual(service.snapshot()["inflight"]["vl"], 2)

        h.clock.advance(8)
        await service.touch("vl", "req-1", "heartbeat")
        h.clock.advance(5)
        await service.tick()

        snap = service.snapshot()
        self.assertEqual(snap["inflight"]["vl"], 1)
        self.assertEqual(snap["cards"][0]["vl"]["active"], 1)
        # req-2 已被清理，end 幂等；req-1 仍在。
        await service.touch("vl", "req-2", "end")
        self.assertEqual(
            service.snapshot()["inflight"]["vl"], 1
        )
        await service.touch("vl", "req-1", "end")
        self.assertEqual(
            service.snapshot()["inflight"]["vl"], 0
        )

    async def test_touch_rejected_when_engine_not_loaded(self):
        h = ServiceHarness()
        service = await h.start()
        with self.assertRaises(EngineNotLoadedError):
            await service.touch("vl", "req-1", "start")

    async def test_touch_rejects_mapped_slot_without_valid_lease(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        card = service._cards[0]
        card.lease = None
        card.lease_state = "idle"

        with self.assertRaises(EngineNotLoadedError):
            await service.touch("vl", "req-1", "heartbeat")

    async def test_write_gate_blocks_ensure_tick_and_shutdown_actions(self):
        h = ServiceHarness(
            settings_kwargs={"controller_token_file": None}
        )
        service = await h.start()

        with self.assertRaises(WriteUnavailableError):
            await service.ensure("vl", "req-1", 5)
        h.clock.advance(1300)
        await service.tick()
        self.assertEqual(h.lease.acquire_calls, [])
        self.assertEqual(h.lease.renew_calls, [])
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(h.backend.started, [])
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.agent.calls, [])

        snap = await service.shutdown()
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(
            snap["last_error"], "shutdown_write_unavailable"
        )

    async def test_shutdown_stops_and_releases_leases(self):
        h = ServiceHarness()
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        await service.ensure("v6", "req-2", 5)

        await service.shutdown()

        self.assertEqual(
            h.backend.stopped,
            ["c0-vl-b", "c0-vl-a", "c0-v6"],
        )
        self.assertEqual(len(h.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["cards"][0]["lease_id"])
        self.assertEqual(snap["leases"], [])
        self.assertEqual(snap["state"], "idle")
        await service.aclose()


class StartupReconcileTest(unittest.IsolatedAsyncioTestCase):
    async def test_startup_stops_orphan_containers_when_write_allowed(self):
        backend = FakeBackend()
        backend.states = {
            "c0-vl-a": "running",
            "c0-vl-b": "running",
            "c0-v6": "running",
            "c1-vl-a": "exited",
        }
        h = ServiceHarness(backend=backend)
        service = await h.start()

        self.assertEqual(
            backend.stopped,
            ["c0-vl-b", "c0-vl-a", "c0-v6"],
        )
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertFalse(card0["vl"]["loaded"])
        self.assertFalse(card0["vl"]["healthy"])
        self.assertEqual(card0["v6"]["state"], "stopped")
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["leases"], [])

        health = service.health_snapshot()
        self.assertFalse(health["engines"]["vl"]["loaded"])
        self.assertEqual(health["engines"]["vl"]["state"], "idle")

        # 清理后可正常租卡加载。
        await service.ensure("vl", "req-1", 5)
        self.assertEqual(len(h.lease.acquire_calls), 1)
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertEqual(card0["vl"]["active"], 1)

    async def test_startup_without_write_gate_does_not_stop_or_mark_ready(self):
        backend = FakeBackend()
        backend.states = {
            "c0-vl-a": "running",
            "c0-vl-b": "running",
        }
        h = ServiceHarness(
            backend=backend,
            settings_kwargs={"controller_token_file": None},
        )
        service = await h.start()

        self.assertEqual(backend.stopped, [])
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["vl"]["state"], "stop_failed")
        self.assertFalse(card0["vl"]["loaded"])
        self.assertFalse(card0["vl"]["healthy"])
        self.assertIsNone(card0["lease_id"])
        health = service.health_snapshot()
        self.assertFalse(health["engines"]["vl"]["loaded"])

        h.clock.advance(10)
        await service.tick()
        self.assertEqual(backend.stopped, [])
        self.assertEqual(h.lease.acquire_calls, [])


class CardCleanupIntegrationTest(unittest.IsolatedAsyncioTestCase):
    def _single_card_allowed(self):
        return AllowedConfig(
            server_id="server-70",
            epoch=1,
            revision=1,
            vl_gpus=(0,),
            v6_gpus=(0,),
        )

    def _install_fast_sleep(self, h):
        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        h.service._sleep = fast_sleep

    async def test_cleanup_posts_once_before_load_and_not_on_colocate(self):
        agent = FakeAgent()
        agent.used[0] = 2048
        posts = []

        def handler(request):
            posts.append(request)
            agent.used[0] = 0
            return httpx.Response(200)

        client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.addAsyncCleanup(client.aclose)
        cleaner = CardCleaner(
            "https://127.0.0.1:5569/api/internal/image/release",
            "node-secret",
            http_client=client,
        )
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            agent=agent,
            card_cleaner=cleaner,
        )
        service = await h.start()

        await service.ensure("vl", "req-1", 5)
        await service.ensure("v6", "req-2", 5)

        self.assertEqual(len(posts), 1)
        self.assertEqual(
            posts[0].headers.get("X-Node-Token"), "node-secret"
        )
        self.assertEqual(
            h.backend.started,
            ["c0-vl-a", "c0-vl-b", "c0-v6"],
        )
        self.assertEqual(agent.calls.count(0), 2)
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertEqual(card0["v6"]["state"], "ready")

    async def test_cleanup_failure_releases_lease_and_starts_nothing(self):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            card_cleaner=cleaner,
        )
        service = await h.start()
        self._install_fast_sleep(h)

        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(cleaner.calls, [(0, 1024)])
        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.acquire_calls), 1)
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(h.lease.release_calls[0].gpus, [0])
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(card0["lease_error"], "card_cleanup_busy")
        self.assertEqual(snap["leases"], [])

    async def test_cleanup_exception_releases_lease_and_starts_nothing(self):
        cleaner = FakeCleaner(error=RuntimeError("boom"))
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            card_cleaner=cleaner,
        )
        service = await h.start()
        self._install_fast_sleep(h)

        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.release_calls), 1)
        card0 = service.snapshot()["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["lease_error"], "card_cleanup_failed")

    async def test_occupied_without_cleaner_rejected(self):
        agent = FakeAgent()
        agent.used[0] = 2048
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            agent=agent,
        )
        service = await h.start()
        self._install_fast_sleep(h)

        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.release_calls), 1)
        card0 = service.snapshot()["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(
            card0["lease_error"], "card_occupied_no_cleaner"
        )

    async def test_expired_lease_before_cleanup_is_discarded(self):
        cleaner = FakeCleaner()
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            card_cleaner=cleaner,
        )
        h.lease.ttl_s = 0
        service = await h.start()
        self._install_fast_sleep(h)

        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(cleaner.calls, [])
        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.release_calls), 1)
        card0 = service.snapshot()["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(card0["lease_error"], "lease_expired")

    async def test_lease_expiring_during_cleanup_not_held_or_loaded(self):
        class ExpiringCleaner:
            def __init__(self, clock, advance):
                self.clock = clock
                self.advance = advance
                self.calls = []
                self.waits = []

            async def prepare(self, gpu, agent, threshold, *, wait_s=None):
                self.calls.append((gpu, threshold))
                self.waits.append(wait_s)
                self.clock.advance(self.advance)

        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            settings_kwargs={"lease_ttl_s": 10},
        )
        cleaner = ExpiringCleaner(h.clock, 11)
        h.service._card_cleaner = cleaner
        service = await h.start()
        self._install_fast_sleep(h)

        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(cleaner.waits, [10.0])
        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.release_calls), 1)
        card0 = service.snapshot()["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(card0["lease_error"], "lease_expired")

    async def test_cleanup_wait_is_capped_by_remaining_ttl(self):
        cleaner = FakeCleaner()
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            settings_kwargs={"lease_ttl_s": 5},
            card_cleaner=cleaner,
        )
        service = await h.start()

        await service.ensure("vl", "req-1", 5)

        self.assertEqual(cleaner.calls, [(0, 1024)])
        self.assertEqual(cleaner.waits, [5.0])
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["lease_state"], "held")
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertEqual(h.backend.started, ["c0-vl-a", "c0-vl-b"])

    async def test_cleanup_release_failure_enters_error_state(self):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            card_cleaner=cleaner,
        )
        h.lease.fail_release["lease-0-1"] = LeaseError(
            "release failed", status=500
        )
        service = await h.start()
        self._install_fast_sleep(h)

        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.release_calls), 1)
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertEqual(card0["lease_state"], "error")
        self.assertEqual(card0["lease_id"], "lease-0-1")
        self.assertIn("card_cleanup_busy", card0["lease_error"])
        self.assertIn("release_failed", card0["lease_error"])
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(snap["state"], "degraded")

    async def test_discard_release_404_409_conflict_treats_released(self):
        errors = (
            LeaseConflict("already released", status=409, detail="gone"),
            LeaseError("not found", status=404, detail="gone"),
            LeaseError("conflict", status=409, detail="gone"),
        )
        for error in errors:
            with self.subTest(error=repr(error)):
                cleaner = FakeCleaner(
                    error=CardCleanupError("card_cleanup_busy")
                )
                h = ServiceHarness(
                    gpus=(0,),
                    allowed=self._single_card_allowed(),
                    card_cleaner=cleaner,
                )
                h.lease.fail_release["lease-0-1"] = error
                service = await h.start()
                self._install_fast_sleep(h)

                with self.assertRaises(CapacityWaitTimeoutError):
                    await service.ensure("vl", "req-1", 2)

                snap = service.snapshot()
                card0 = snap["cards"][0]
                self.assertEqual(h.backend.started, [])
                self.assertEqual(len(h.lease.release_calls), 1)
                self.assertIsNone(card0["lease_id"])
                self.assertEqual(card0["lease_state"], "idle")
                self.assertEqual(
                    card0["lease_error"], "card_cleanup_busy"
                )
                self.assertEqual(snap["state"], "idle")

    async def test_error_card_keeps_overall_state_degraded_with_other_ready(
        self,
    ):
        class SelectiveCleaner:
            async def prepare(
                self, gpu, agent, threshold, *, wait_s=None
            ):
                if gpu == 0:
                    raise CardCleanupError("card_cleanup_busy")

        h = ServiceHarness(
            gpus=(0, 1),
            card_cleaner=SelectiveCleaner(),
        )
        h.lease.fail_release["lease-0-1"] = LeaseError(
            "release failed", status=500
        )
        service = await h.start()
        self._install_fast_sleep(h)
        # 卡0 清卡失败且 release 真实失败进入 error；ensure 应改在卡1 成功加载。
        await service.ensure("vl", "req-1", 5)
        snap = service.snapshot()
        cards = {card["gpu"]: card for card in snap["cards"]}
        self.assertEqual(cards[0]["lease_state"], "error")
        self.assertEqual(cards[1]["vl"]["state"], "ready")
        self.assertEqual(snap["state"], "degraded")

        # shutdown 对 error 卡做一次 best-effort release。
        h.lease.fail_release.clear()
        await service.shutdown()
        snap = service.snapshot()
        cards = {card["gpu"]: card for card in snap["cards"]}
        self.assertIsNone(cards[0]["lease_id"])
        self.assertEqual(cards[0]["lease_state"], "idle")

    async def test_startup_residual_engine_blocks_new_card_lease(self):
        backend = FakeBackend()
        backend.states = {"c0-v6": "running"}
        backend.fail_stop.add("c0-v6")
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            backend=backend,
        )
        service = await h.start()
        card = service._cards[0]
        self.assertEqual(card.v6.state, "stop_failed")
        self.assertEqual(card.v6.pending_stop, ("c0-v6",))
        self._install_fast_sleep(h)

        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)

        self.assertEqual(h.lease.acquire_calls, [])
        self.assertEqual(h.backend.started, [])

    async def test_cleanup_failure_uses_exponential_backoff(self):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            settings_kwargs={"stop_retry_base_s": 2},
            card_cleaner=cleaner,
        )
        service = await h.start()
        self._install_fast_sleep(h)
        card = service._cards[0]

        expected_backoff = (4.0, 8.0, 16.0)
        for index, next_backoff in enumerate(expected_backoff, start=1):
            with self.assertRaises(CapacityWaitTimeoutError):
                await service.ensure("vl", f"req-{index}", 1)
            self.assertEqual(len(h.lease.acquire_calls), index)
            self.assertEqual(len(h.lease.release_calls), index)
            self.assertEqual(card.acquire_backoff_s, next_backoff)
            self.assertIsNotNone(card.acquire_retry_at)
            retry_at = card.acquire_retry_at
            h.clock.advance(
                max(0.0, retry_at - h.clock.now) + 0.1
            )

        # 清理恢复成功后重置退避。
        cleaner.error = None
        await service.ensure("vl", "req-ok", 5)
        card0 = service.snapshot()["cards"][0]
        self.assertEqual(card0["vl"]["state"], "ready")
        self.assertIsNone(card.acquire_backoff_s)
        self.assertIsNone(card.acquire_retry_at)

    async def test_cleanup_wait_for_remaining_ttl_fallback(self):
        class SlowCleaner:
            async def prepare(
                self, gpu, agent, threshold, *, wait_s=None
            ):
                await asyncio.sleep(0.3)

        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            card_cleaner=SlowCleaner(),
        )
        h.lease.ttl_s = 0.05
        service = await h.start()

        async def tick_sleep(_seconds):
            h.clock.advance(0.01)
            await asyncio.sleep(0.005)

        service._sleep = tick_sleep
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-1", 5)
        )
        for _ in range(200):
            if h.lease.release_calls:
                break
            await asyncio.sleep(0.005)
        ensure_task.cancel()
        await asyncio.gather(ensure_task, return_exceptions=True)

        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.release_calls), 1)
        card0 = service.snapshot()["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["lease_error"], "card_cleanup_timeout")

    async def test_slot_load_rechecks_lease_expiry_before_first_start(self):
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            settings_kwargs={"lease_ttl_s": 10},
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        card = service._cards[0]
        async with service._lock:
            card.v6.state = "waiting_lease"
        h.clock.advance(11)
        started_before = list(h.backend.started)

        await service._run_slot_load(
            card, "v6", None, card.generation
        )

        self.assertEqual(h.backend.started, started_before)
        snap = service.snapshot()
        card0 = snap["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(card0["v6"]["state"], "stopped")
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(h.lease.release_calls, [])

    async def test_cleanup_cancellation_releases_lease_and_starts_nothing(self):
        class WaitingCleaner:
            def __init__(self):
                self.started = asyncio.Event()

            async def prepare(self, gpu, agent, threshold):
                self.started.set()
                await asyncio.Event().wait()

        cleaner = WaitingCleaner()
        h = ServiceHarness(
            gpus=(0,),
            allowed=self._single_card_allowed(),
            card_cleaner=cleaner,
        )
        service = await h.start()
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-1", 5)
        )
        await asyncio.wait_for(cleaner.started.wait(), 2)
        acquire_task = service._cards[0].acquire_task
        self.assertIsNotNone(acquire_task)
        acquire_task.cancel()
        await asyncio.gather(acquire_task, return_exceptions=True)
        ensure_task.cancel()
        await asyncio.gather(ensure_task, return_exceptions=True)
        await asyncio.sleep(0.02)

        self.assertEqual(h.backend.started, [])
        self.assertEqual(len(h.lease.release_calls), 1)
        card0 = service.snapshot()["cards"][0]
        self.assertIsNone(card0["lease_id"])
        self.assertEqual(card0["lease_state"], "idle")
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertEqual(
            card0["lease_error"], "card_cleanup_cancelled"
        )


class ContainerBackendTest(unittest.IsolatedAsyncioTestCase):
    async def test_agent_backend_delegates_start_stop_states(self):
        agent = mock.Mock()
        agent.docker_action = mock.AsyncMock(return_value={"ok": True})
        agent.container_states = mock.AsyncMock(
            return_value={"c0-vl-a": "running"}
        )
        backend = AgentContainerBackend(agent)

        await backend.start("c0-vl-a")
        await backend.stop("c0-vl-a")
        states = await backend.list_states()

        self.assertEqual(
            agent.docker_action.await_args_list,
            [
                mock.call("start", "c0-vl-a"),
                mock.call("stop", "c0-vl-a"),
            ],
        )
        self.assertEqual(states, {"c0-vl-a": "running"})

    async def test_docker_cli_backend_commands_and_ps_parse(self):
        proc = mock.Mock()
        proc.returncode = 0
        proc.communicate = mock.AsyncMock(
            return_value=(
                b"c0-vl-a\trunning\nc0-v6\texited\n",
                b"",
            )
        )
        with mock.patch(
            "controller.multicard.asyncio.create_subprocess_exec",
            new=mock.AsyncMock(return_value=proc),
        ) as exec_mock:
            backend = DockerCliBackend(docker_bin="/usr/bin/docker")
            await backend.start("c0-vl-a")
            await backend.stop("c0-v6")
            states = await backend.list_states()

        self.assertEqual(
            exec_mock.await_args_list,
            [
                mock.call(
                    "/usr/bin/docker",
                    "start",
                    "c0-vl-a",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                mock.call(
                    "/usr/bin/docker",
                    "stop",
                    "c0-v6",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
                mock.call(
                    "/usr/bin/docker",
                    "ps",
                    "-a",
                    "--format",
                    "{{.Names}}\t{{.State}}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                ),
            ],
        )
        self.assertEqual(
            states, {"c0-vl-a": "running", "c0-v6": "exited"}
        )

    async def test_docker_cli_backend_nonzero_exit_raises(self):
        proc = mock.Mock()
        proc.returncode = 1
        proc.communicate = mock.AsyncMock(return_value=(b"", b"no such container"))
        with mock.patch(
            "controller.multicard.asyncio.create_subprocess_exec",
            new=mock.AsyncMock(return_value=proc),
        ):
            backend = DockerCliBackend()
            with self.assertRaises(ContainerBackendError):
                await backend.stop("missing")

    async def test_docker_cli_backend_rejects_option_like_name(self):
        backend = DockerCliBackend()
        with self.assertRaises(ContainerBackendError):
            await backend.start("--privileged")


if __name__ == "__main__":
    unittest.main()
