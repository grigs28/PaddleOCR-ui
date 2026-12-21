"""PA 控制器 0.4.2 热退租、warm 复用与 scoped /release 测试。"""

from __future__ import annotations

import asyncio
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from controller.api import create_app
from controller.center_config import AllowedConfig, placement_group_id
from controller.config import ControllerSettings
from controller.lease import LeaseError, LeaseInfo
from controller.multicard import (
    CapacityWaitTimeoutError,
    PlacementNotAdmittedError,
    ScopedReleaseBusyError,
    ScopedReleaseFailedError,
    ScopedReleaseInProgressError,
)
from controller.service import EngineLoadTimeoutError, WriteUnavailableError
from controller.tests.test_multicard_service import (
    BlockingGpuAgent,
    FakeAgent,
    FakeBackend,
    FakeCleaner,
    ServiceHarness,
)
from controller.tests.test_pa_multicard_lifecycle import (
    make_adopt_harness,
    placement_for,
)
from controller.tests.test_pa_yield_leases import yield_entry

TOKEN = "controller-test-token-0123456789"
TOKEN_HEADER = "X-Controller-Token"


def make_warm_harness(
    *,
    gpus=(0,),
    cleaner=None,
    settings_kwargs=None,
    backend=None,
    agent=None,
    allowed=None,
):
    values = {"warm_release": True, "idle_grace_s": 15}
    if settings_kwargs:
        values.update(settings_kwargs)
    return make_adopt_harness(
        gpus=gpus,
        settings_kwargs=values,
        cleaner=cleaner if cleaner is not None else FakeCleaner(),
        backend=backend,
        agent=agent,
        allowed=allowed,
    )


def card_snapshot(service, gpu):
    return next(
        card
        for card in service.snapshot()["cards"]
        if card["gpu"] == gpu
    )


def new_lease(h, gpu=0, *, lease_id="reuse-lease-1", epoch=9):
    return LeaseInfo(
        lease_id=lease_id,
        epoch=epoch,
        server_id="server-70",
        gpus=[gpu],
        workers=1,
        expires_at=h.clock.now + h.settings.lease_ttl_s,
        group_id=placement_group_id([gpu]),
    )


async def make_card_warm(
    h,
    *,
    gpu=0,
    engine="vl",
    placement="plc_1",
    request="r1",
    advance=True,
):
    service = h.service
    res = await service.adopt_placement(
        placement_for(
            gpu, engine, placement=placement, request=request
        )
    )
    service.release_placement_selection(res)
    if advance:
        h.clock.advance(h.settings.idle_grace_s + 1)
        await service.tick()
    return card_snapshot(service, gpu)


class WarmConfigTest(unittest.TestCase):
    def test_warm_release_defaults_false_and_reads_env(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            settings = ControllerSettings.from_env()
        self.assertFalse(settings.warm_release)

        with mock.patch.dict(
            os.environ,
            {"PADDLEOCR_CTRL_WARM_RELEASE": "true"},
            clear=True,
        ):
            settings = ControllerSettings.from_env()
        self.assertTrue(settings.warm_release)


class WarmReleaseTest(unittest.IsolatedAsyncioTestCase):
    async def test_warm_idle_release_only_releases_lease(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        self.assertEqual(len(cleaner.calls), 1)
        h.clock.advance(h.settings.idle_grace_s - 1)
        await service.tick()
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.agent.calls, [])

        h.clock.advance(1)
        await service.tick()
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            [res.lease_id],
        )
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.agent.calls, [])
        self.assertEqual(len(cleaner.calls), 1)
        card = card_snapshot(service, 0)
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertTrue(card["warm"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertTrue(card["vl"]["healthy"])
        self.assertEqual(card["v6"]["state"], "stopped")
        self.assertTrue(service._cards[0].warm)
        self.assertIsNotNone(service._cards[0].vl.load_done)

        payload = service.heartbeat_payload()
        self.assertEqual(payload["active_jobs"], 0)
        self.assertEqual(payload["queue_depth"], 0)
        self.assertEqual(payload["oldest_wait_s"], 0.0)
        self.assertEqual(payload["loaded_models"], ["vl"])
        vl0 = next(
            m
            for m in payload["models"]
            if m["model"] == "vl" and m["actual_gpus"] == [0]
        )
        self.assertTrue(vl0["loaded"])
        self.assertTrue(vl0["available"])
        self.assertEqual(vl0["active"], 0)
        self.assertEqual(vl0["queue"], 0)

    async def test_warm_release_failure_keeps_lease_and_backoff_without_stop(self):
        h = make_warm_harness(
            gpus=(0,), settings_kwargs={"release_retry_base_s": 2}
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        h.lease.fail_release[res.lease_id] = LeaseError(
            "release down", status=503, detail="release down"
        )
        h.clock.advance(h.settings.idle_grace_s + 1)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 1)
        card = card_snapshot(service, 0)
        self.assertEqual(card["lease_id"], res.lease_id)
        self.assertEqual(card["lease_state"], "held")
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.agent.calls, [])

        # 退避内重试不得停容器或触发旧卸载语义。
        h.clock.advance(1)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.agent.calls, [])

        h.lease.fail_release.clear()
        h.clock.advance(h.settings.release_retry_base_s + 1)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 2)
        card = card_snapshot(service, 0)
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertTrue(card["warm"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.agent.calls, [])

    async def test_working_card_never_warm_releases(self):
        async def scenario(mutate, expected_slot_state="ready"):
            h = make_warm_harness(gpus=(0,))
            service = await h.start()
            res = await service.adopt_placement(placement_for(0, "vl"))
            mutate(service, res)
            h.clock.advance(h.settings.idle_grace_s + 1)
            await service.tick()
            self.assertEqual(h.lease.release_calls, [])
            self.assertEqual(h.backend.stopped, [])
            self.assertEqual(h.agent.calls, [])
            card = card_snapshot(service, 0)
            self.assertEqual(card["lease_state"], "held")
            self.assertFalse(card["warm"])
            self.assertEqual(
                card["vl"]["state"], expected_slot_state
            )
            return h, service, res

        def keep_active(service, res):
            slot = service._cards[0].vl
            slot.placement_active.add(res.token)

        def pending_placement(service, res):
            service._cards[0].vl.pending_placements["plc:x:r:a"] = (
                service._now()
            )

        def pending_ensure(service, res):
            service._cards[0].pending_ensure["vl"] = {
                object(): service._now()
            }
            service._cards[0].vl.placement_active.discard(res.token)

        def proxy_active(service, res):
            slot = service._cards[0].vl
            slot.placement_active.discard(res.token)
            slot.proxy_active = 1
            slot.active_rids.add("req-proxy")
            service._request_slots[("vl", "req-proxy")] = 0
            service._request_seen[("vl", "req-proxy")] = service._now()

        def adopting(service, res):
            service._cards[0].vl.placement_active.discard(res.token)
            service._cards[0].adopting_inflight = 1

        def loading(service, res):
            service._cards[0].vl.placement_active.discard(res.token)
            service._cards[0].vl.state = "loading"

        for name, mutate, expected in (
            ("placement_active", keep_active, "ready"),
            ("pending_placement", pending_placement, "ready"),
            ("pending_ensure", pending_ensure, "ready"),
            ("proxy_active", proxy_active, "ready"),
            ("adopting", adopting, "ready"),
            ("loading", loading, "loading"),
        ):
            with self.subTest(name=name):
                await scenario(mutate, expected)

    async def test_warm_adopt_reuses_healthy_containers_without_cleaner_or_start(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        await make_card_warm(h)
        started = list(h.backend.started)
        stopped = list(h.backend.stopped)
        cleaner_calls = list(cleaner.calls)
        release_calls = list(h.lease.release_calls)
        lease = new_lease(h)
        h.lease.leases_by_gpu[0] = lease

        reservation = await service.adopt_placement(
            placement_for(
                0,
                "vl",
                placement="plc_reuse",
                request="r-reuse",
                attempt="att-reuse",
            )
        )
        self.assertEqual(len(h.lease.adopt_calls), 2)
        self.assertEqual(cleaner.calls, cleaner_calls)
        self.assertEqual(h.backend.started, started)
        self.assertEqual(h.backend.stopped, stopped)
        self.assertEqual(h.lease.release_calls, release_calls)
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["lease_state"], "held")
        self.assertEqual(card["lease_id"], lease.lease_id)
        self.assertEqual(card["epoch"], lease.epoch)
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertTrue(card["vl"]["healthy"])
        self.assertEqual(card["vl"]["placement_active"], 1)
        self.assertEqual(reservation.lease_id, lease.lease_id)
        service.release_placement_selection(reservation)

    async def test_warm_adopt_unhealthy_falls_back_to_cold_cleaner_and_reload(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        await make_card_warm(h)
        h.backend.states["c0-vl-b"] = "exited"
        started_before = len(h.backend.started)
        cleaner_before = len(cleaner.calls)
        lease = new_lease(h, lease_id="cold-after-bad-warm", epoch=11)
        h.lease.leases_by_gpu[0] = lease

        reservation = await service.adopt_placement(
            placement_for(
                0,
                "vl",
                placement="plc_reload",
                request="r-reload",
                attempt="att-reload",
            )
        )
        self.assertEqual(len(cleaner.calls), cleaner_before + 1)
        self.assertGreater(len(h.backend.started), started_before)
        self.assertIn("c0-vl-a", h.backend.stopped)
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["lease_state"], "held")
        self.assertEqual(card["lease_id"], lease.lease_id)
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertTrue(card["vl"]["healthy"])
        self.assertEqual(reservation.lease_id, lease.lease_id)
        service.release_placement_selection(reservation)

    async def test_warm_adopt_invalid_group_rejected_without_side_effects(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        stopped_before = list(h.backend.stopped)
        lease = new_lease(h, lease_id="after-invalid-group", epoch=12)
        h.lease.leases_by_gpu[0] = lease
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(
                    0,
                    "vl",
                    placement="plc_bad_group",
                    request="r-bad",
                    group_id="grp-wrong",
                )
            )
        self.assertEqual(raised.exception.code, "not_admitted")
        self.assertEqual(raised.exception.http_status, 400)
        self.assertIs(raised.exception.retryable, False)
        self.assertEqual(len(h.lease.adopt_calls), 1)
        self.assertEqual(h.backend.stopped, stopped_before)
        card = card_snapshot(service, 0)
        self.assertTrue(card["warm"])
        self.assertEqual(card["vl"]["state"], "ready")
        # 合法 placement 仍可健康复用 warm 卡。
        reservation = await service.adopt_placement(
            placement_for(
                0, "vl", placement="plc_after", request="r-after"
            )
        )
        self.assertEqual(reservation.lease_id, lease.lease_id)
        self.assertFalse(card_snapshot(service, 0)["warm"])
        self.assertEqual(card_snapshot(service, 0)["vl"]["state"], "ready")
        service.release_placement_selection(reservation)

    async def test_warm_release_in_progress_blocks_adopt_and_scoped_release(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        release_started = asyncio.Event()
        release_allow = asyncio.Event()

        async def slow_release(lease):
            h.lease.release_calls.append(lease)
            release_started.set()
            await release_allow.wait()

        h.lease.release = slow_release
        h.clock.advance(h.settings.idle_grace_s + 1)
        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(release_started.wait(), 2)
        self.assertEqual(service._cards[0].lease_state, "releasing")
        self.assertIsNotNone(service._cards[0].lease)

        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(
                    0, "vl", placement="plc_2", request="r2"
                )
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertIs(raised.exception.retryable, True)
        self.assertEqual(len(h.lease.adopt_calls), 1)

        with self.assertRaises(ScopedReleaseInProgressError) as conflict:
            await service.release_scoped(gpus=[0])
        self.assertEqual(conflict.exception.code, "release_in_progress")
        self.assertEqual(h.backend.stopped, [])

        release_allow.set()
        await asyncio.wait_for(tick_task, 2)
        card = card_snapshot(service, 0)
        self.assertTrue(card["warm"])
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.agent.calls, [])

    async def test_scoped_release_evict_blocks_adopt_and_is_unavailable(self):
        class BlockingBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.stop_started = asyncio.Event()
                self.allow_stop = asyncio.Event()

            async def stop(self, name):
                self.stop_started.set()
                await self.allow_stop.wait()
                await super().stop(name)

        backend = BlockingBackend()
        h = make_warm_harness(gpus=(0,), backend=backend)
        service = await h.start()
        await make_card_warm(h)
        release_task = asyncio.create_task(
            service.release_scoped(gpus=[0])
        )
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        self.assertTrue(service._cards[0].warm_evicting)
        models = service.heartbeat_payload()["models"]
        self.assertTrue(all(m["available"] is False for m in models))

        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(
                    0, "vl", placement="plc_blocked", request="r-blocked"
                )
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertIs(raised.exception.retryable, True)
        self.assertEqual(len(h.lease.adopt_calls), 1)

        backend.allow_stop.set()
        result = await asyncio.wait_for(release_task, 2)
        self.assertEqual(result["gpus"], [0])
        self.assertFalse(service._cards[0].warm_evicting)
        self.assertFalse(card_snapshot(service, 0)["warm"])

    async def test_direct_ensure_reuses_warm_card_without_restart_or_cleaner(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        await make_card_warm(h)
        started = list(h.backend.started)
        cleaner_calls = list(cleaner.calls)

        await service.ensure("vl", "req-direct", 5)
        self.assertEqual(h.backend.started, started)
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(len(cleaner.calls), len(cleaner_calls))
        self.assertEqual(len(h.lease.acquire_calls), 1)
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["lease_state"], "held")
        self.assertIsNotNone(card["lease_id"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["vl"]["active"], 1)
        await service.touch("vl", "req-direct", "end")


    async def test_yield_during_warm_release_clears_containers_immediately(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        release_started = asyncio.Event()
        release_allow = asyncio.Event()

        async def slow_release(lease):
            h.lease.release_calls.append(lease)
            release_started.set()
            await release_allow.wait()

        h.lease.release = slow_release
        h.clock.advance(h.settings.idle_grace_s + 1)
        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(release_started.wait(), 2)
        lease = service._cards[0].lease
        entry = yield_entry(0, lease.lease_id, lease.epoch)
        self.assertTrue(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": [entry]}
            )
        )
        release_allow.set()
        await asyncio.wait_for(tick_task, 2)
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertTrue(card["yielded"])
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertIn(0, h.agent.calls)

    async def test_cleanup_warm_card_atomic_guards_and_exception_finally(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        card = service._cards[0]
        stopped_before = list(h.backend.stopped)

        card.adopting_inflight = 1
        self.assertFalse(await service._cleanup_warm_card(card))
        self.assertFalse(card.warm_evicting)
        self.assertTrue(card.warm)
        card.adopting_inflight = 0

        fut = asyncio.get_running_loop().create_future()
        card.acquire_task = fut
        self.assertFalse(await service._cleanup_warm_card(card))
        card.acquire_task = None
        fut.cancel()

        card.pending_ensure["vl"] = {object(): h.clock.now}
        self.assertFalse(await service._cleanup_warm_card(card))
        card.pending_ensure.clear()

        card.lease_state = "acquiring"
        self.assertFalse(await service._cleanup_warm_card(card))
        card.lease_state = "idle"
        self.assertFalse(
            await service._cleanup_warm_card(
                card, rollback_condition="disabled"
            )
        )
        self.assertEqual(h.backend.stopped, stopped_before)
        self.assertFalse(card.warm_evicting)
        self.assertTrue(card.warm)

        async def boom(card_arg, engine, **kwargs):
            raise RuntimeError("boom")

        with mock.patch.object(service, "_run_stop_slot", side_effect=boom):
            with self.assertRaises(RuntimeError):
                await service._cleanup_warm_card(card)
        self.assertFalse(card.warm_evicting)
        self.assertTrue(card.warm)

    async def test_warm_acquire_registers_pending_ensure_and_unavailable(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        acquire_started = asyncio.Event()
        acquire_allow = asyncio.Event()

        async def slow_acquire(wait_s, *, gpus=None, group_id=None):
            acquire_started.set()
            await acquire_allow.wait()
            return new_lease(
                h, lease_id="warm-acquire-lease", epoch=4
            )

        h.lease.acquire = slow_acquire
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-warm-acquire", 5)
        )
        await asyncio.wait_for(acquire_started.wait(), 2)
        for _ in range(200):
            if service._cards[0].pending_ensure.get("vl"):
                break
            await asyncio.sleep(0.002)
        card = service._cards[0]
        self.assertEqual(card.lease_state, "acquiring")
        self.assertTrue(card.warm)
        self.assertTrue(card.pending_ensure.get("vl"))
        payload = service.heartbeat_payload()
        entry = next(
            m
            for m in payload["models"]
            if m["model"] == "vl"
            and m["group_id"] == placement_group_id([0])
        )
        self.assertEqual(entry["queue"], 1)
        self.assertFalse(entry["available"])
        self.assertTrue(entry["loaded"])

        acquire_allow.set()
        await asyncio.wait_for(ensure_task, 2)
        snap = card_snapshot(service, 0)
        self.assertEqual(snap["lease_state"], "held")
        self.assertFalse(snap["warm"])
        self.assertEqual(snap["lease_id"], "warm-acquire-lease")
        self.assertEqual(snap["vl"]["active"], 1)
        await service.touch("vl", "req-warm-acquire", "end")

    async def test_adopt_warm_health_check_marks_card_unavailable(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        health_started = asyncio.Event()
        health_allow = asyncio.Event()

        async def slow_get(url):
            health_started.set()
            await health_allow.wait()
            return 200

        service._http_get = slow_get
        lease = new_lease(h, lease_id="adopt-check", epoch=8)
        h.lease.leases_by_gpu[0] = lease
        with mock.patch(
            "controller.multicard.WARM_HEALTH_CHECK_TIMEOUT_S", 5.0
        ):
            task = asyncio.create_task(
                service.adopt_placement(
                    placement_for(
                        0,
                        "vl",
                        placement="plc_check",
                        request="r-check",
                    )
                )
            )
            await asyncio.wait_for(health_started.wait(), 2)
            entry = next(
                m
                for m in service.heartbeat_payload()["models"]
                if m["model"] == "vl"
                and m["group_id"] == placement_group_id([0])
            )
            self.assertFalse(entry["available"])
            health_allow.set()
            reservation = await asyncio.wait_for(task, 2)
        self.assertEqual(reservation.lease_id, lease.lease_id)
        service.release_placement_selection(reservation)

    async def test_ensure_unhealthy_warm_cold_fallback_spawns_load_task(self):
        class SlowCleaner(FakeCleaner):
            def __init__(self):
                super().__init__()
                self.block = False
                self.started = asyncio.Event()
                self.allow = asyncio.Event()

            async def prepare(
                self, gpu, agent, threshold, *, wait_s=None
            ):
                self.calls.append((gpu, threshold))
                self.waits.append(wait_s)
                if self.block:
                    self.started.set()
                    await self.allow.wait()

        class BlockingStartBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.block_start = False
                self.start_started = asyncio.Event()
                self.allow_start = asyncio.Event()

            async def start(self, name):
                if self.block_start:
                    self.start_started.set()
                    await self.allow_start.wait()
                await super().start(name)

        cleaner = SlowCleaner()
        backend = BlockingStartBackend()
        h = make_warm_harness(
            gpus=(0,), cleaner=cleaner, backend=backend
        )
        service = await h.start()
        await make_card_warm(h)
        backend.states["c0-vl-b"] = "exited"
        cleaner.block = True
        backend.block_start = True

        async def fast_sleep(seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-unhealthy-warm", 1)
        )
        await asyncio.wait_for(cleaner.started.wait(), 2)
        with self.assertRaises(
            (CapacityWaitTimeoutError, EngineLoadTimeoutError)
        ):
            await asyncio.wait_for(ensure_task, 2)
        self.assertEqual(service._cards[0].lease_state, "acquiring")

        cleaner.allow.set()
        await asyncio.wait_for(backend.start_started.wait(), 2)
        card = service._cards[0]
        self.assertEqual(card.lease_state, "held")
        self.assertFalse(card.warm)
        self.assertIsNotNone(card.vl.load_task)
        self.assertFalse(card.vl.load_task.done())
        self.assertIn(card.vl.state, ("waiting_lease", "loading"))
        self.assertEqual(len(h.lease.acquire_calls), 1)

        backend.allow_start.set()
        for _ in range(200):
            if service._cards[0].vl.state == "ready":
                break
            await asyncio.sleep(0.005)
        self.assertEqual(service._cards[0].vl.state, "ready")


    async def test_direct_ensure_v6_on_warm_vl_only_card_loads_v6(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        await make_card_warm(h)
        started_before = list(h.backend.started)
        cleaner_before = list(cleaner.calls)
        await service.ensure("v6", "req-v6-warm", 5)
        self.assertEqual(cleaner.calls, cleaner_before)
        self.assertEqual(
            h.backend.started, started_before + ["c0-v6"]
        )
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["lease_state"], "held")
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["v6"]["state"], "ready")
        self.assertEqual(card["v6"]["active"], 1)
        await service.touch("v6", "req-v6-warm", "end")

    async def test_concurrent_ensure_vl_and_v6_on_warm_vl_only_card(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        release_before = list(h.lease.release_calls)
        acquire_started = asyncio.Event()
        acquire_allow = asyncio.Event()
        acquire_gpus: list[list[int]] = []

        async def slow_acquire(wait_s, *, gpus=None, group_id=None):
            acquire_gpus.append(list(gpus or []))
            acquire_started.set()
            await acquire_allow.wait()
            return new_lease(h, lease_id="i5-lease", epoch=6)

        h.lease.acquire = slow_acquire
        vl_task = asyncio.create_task(
            service.ensure("vl", "req-i5-vl", 5)
        )
        await asyncio.wait_for(acquire_started.wait(), 2)
        v6_task = asyncio.create_task(
            service.ensure("v6", "req-i5-v6", 5)
        )
        for _ in range(200):
            if service._cards[0].v6.state == "waiting_lease":
                break
            await asyncio.sleep(0.005)
        self.assertEqual(service._cards[0].v6.state, "waiting_lease")
        self.assertIsNotNone(service._cards[0].v6.load_task)
        self.assertFalse(service._cards[0].v6.load_task.done())

        acquire_allow.set()
        await asyncio.wait_for(
            asyncio.gather(vl_task, v6_task), 3
        )
        self.assertEqual(acquire_gpus, [[0]])
        self.assertEqual(h.lease.release_calls, release_before)
        card = card_snapshot(service, 0)
        self.assertEqual(card["lease_state"], "held")
        self.assertEqual(card["lease_id"], "i5-lease")
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["v6"]["state"], "ready")
        self.assertEqual(card["vl"]["active"], 1)
        self.assertEqual(card["v6"]["active"], 1)
        self.assertEqual(h.backend.started.count("c0-vl-a"), 1)
        self.assertEqual(h.backend.started.count("c0-v6"), 1)
        await service.touch("vl", "req-i5-vl", "end")
        await service.touch("v6", "req-i5-v6", "end")

    async def test_concurrent_ensure_unhealthy_warm_with_waiting_v6_slot(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        await make_card_warm(h)
        release_before = list(h.lease.release_calls)
        acquire_started = asyncio.Event()
        acquire_allow = asyncio.Event()
        acquire_gpus: list[list[int]] = []

        async def slow_acquire(wait_s, *, gpus=None, group_id=None):
            acquire_gpus.append(list(gpus or []))
            acquire_started.set()
            await acquire_allow.wait()
            return new_lease(h, lease_id="i5-cold-lease", epoch=7)

        h.lease.acquire = slow_acquire
        vl_task = asyncio.create_task(
            service.ensure("vl", "req-i5u-vl", 5)
        )
        await asyncio.wait_for(acquire_started.wait(), 2)
        v6_task = asyncio.create_task(
            service.ensure("v6", "req-i5u-v6", 5)
        )
        for _ in range(200):
            if service._cards[0].v6.state == "waiting_lease":
                break
            await asyncio.sleep(0.005)
        self.assertEqual(service._cards[0].v6.state, "waiting_lease")
        # VL 容器缺失导致 warm 不健康，清理必须能处理 waiting_lease 槽。
        h.backend.states["c0-vl-b"] = "exited"
        cleaner_before = len(cleaner.calls)
        acquire_allow.set()
        await asyncio.wait_for(
            asyncio.gather(vl_task, v6_task), 3
        )
        self.assertEqual(acquire_gpus, [[0]])
        self.assertEqual(h.lease.release_calls, release_before)
        self.assertGreater(len(cleaner.calls), cleaner_before)
        card = card_snapshot(service, 0)
        self.assertEqual(card["lease_state"], "held")
        self.assertEqual(card["lease_id"], "i5-cold-lease")
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["v6"]["state"], "ready")
        await service.touch("vl", "req-i5u-vl", "end")
        await service.touch("v6", "req-i5u-v6", "end")


class WarmSelfHealTest(unittest.IsolatedAsyncioTestCase):
    async def test_external_stop_tick_clears_stale_warm_and_cold_reloads(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        await make_card_warm(h)
        h.backend.states["c0-vl-b"] = "exited"

        await service.tick()
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertFalse(card["vl"]["healthy"])
        self.assertIsNone(service._cards[0].vl.load_done)
        self.assertEqual(h.backend.stopped, ["c0-vl-a"])
        payload = service.heartbeat_payload()
        vl0 = next(
            m
            for m in payload["models"]
            if m["model"] == "vl" and m["group_id"] == placement_group_id([0])
        )
        self.assertFalse(vl0["loaded"])
        self.assertEqual(vl0["actual_gpus"], [])

        cleaner_before = len(cleaner.calls)
        started_before = len(h.backend.started)
        await service.ensure("vl", "req-cold", 5)
        self.assertEqual(len(cleaner.calls), cleaner_before + 1)
        self.assertGreater(len(h.backend.started), started_before)
        self.assertEqual(card_snapshot(service, 0)["vl"]["state"], "ready")
        await service.touch("vl", "req-cold", "end")

    async def test_external_stop_detected_by_adopt_health_check(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        await make_card_warm(h)
        h.backend.states.pop("c0-vl-a")
        started_before = len(h.backend.started)
        cleaner_before = len(cleaner.calls)
        lease = new_lease(h, lease_id="after-external-stop", epoch=5)
        h.lease.leases_by_gpu[0] = lease

        reservation = await service.adopt_placement(
            placement_for(
                0, "vl", placement="plc_cold", request="r-cold"
            )
        )
        self.assertEqual(len(cleaner.calls), cleaner_before + 1)
        self.assertGreater(len(h.backend.started), started_before)
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["lease_id"], lease.lease_id)
        self.assertEqual(card["vl"]["state"], "ready")
        service.release_placement_selection(reservation)

    async def test_yield_on_warm_card_stops_containers_and_clears_warm(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        release_calls = list(h.lease.release_calls)
        entry = yield_entry(0, "old-lease", 1)
        self.assertTrue(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": [entry]}
            )
        )
        self.assertTrue(service._cards[0].yielded)

        await service.tick()
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertEqual(card["vl"]["healthy"], False)
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(h.lease.release_calls, release_calls)
        self.assertIn(0, h.agent.calls)
        self.assertTrue(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": []}
            )
        )
        self.assertFalse(service._cards[0].yielded)

    async def test_warm_release_flag_disabled_rolls_back_warm(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        release_calls = list(h.lease.release_calls)
        service.settings.warm_release = False

        await service.tick()
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(h.lease.release_calls, release_calls)
        self.assertIn(0, h.agent.calls)

    async def test_config_change_disallowing_gpu_cleans_warm(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        release_calls = list(h.lease.release_calls)
        h.center_config.result = AllowedConfig(
            server_id="server-70",
            epoch=2,
            revision=3,
            vl_gpus=(),
            v6_gpus=(),
        )
        h.clock.advance(h.settings.config_ttl_s + 1)
        await service.tick()
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(h.lease.release_calls, release_calls)

    async def test_startup_clears_warm_and_stops_orphans_then_cold_loads(self):
        backend = FakeBackend()
        backend.states = {
            "c0-vl-a": "running",
            "c0-vl-b": "running",
        }
        h = make_warm_harness(gpus=(0,), backend=backend)
        h.service._cards[0].warm = True
        service = await h.start()
        self.assertEqual(
            backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")
        await service.ensure("vl", "req-after-start", 5)
        self.assertEqual(card_snapshot(service, 0)["vl"]["state"], "ready")
        await service.touch("vl", "req-after-start", "end")

    async def test_shutdown_stops_warm_containers_and_clears_warm(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h, engine="vl")
        release_calls = list(h.lease.release_calls)

        await service.shutdown()
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(h.lease.release_calls, release_calls)
        await service.aclose()


    async def test_idle_stop_retry_restores_backoff_when_grace_not_reached(self):
        h = make_adopt_harness(
            gpus=(0,), settings_kwargs={"idle_grace_s": 15}
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        card = service._cards[0]
        saved_retry_at = h.clock.now - 1
        card.release_retry_at = saved_retry_at
        card.release_backoff_s = 7.0

        await service.tick()
        self.assertEqual(card.release_retry_at, saved_retry_at)
        self.assertEqual(card.release_backoff_s, 7.0)
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])

        h.clock.advance(16)
        await service.tick()
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(len(h.lease.release_calls), 1)

    async def test_tick_batches_container_list_states_once_per_tick(self):
        h = make_warm_harness(gpus=(0, 1))
        service = await h.start()
        await make_card_warm(
            h, gpu=0, engine="vl", placement="plc_0", request="r0"
        )
        await make_card_warm(
            h, gpu=1, engine="vl", placement="plc_1", request="r1"
        )
        calls = 0
        orig = h.backend.list_states

        async def counting():
            nonlocal calls
            calls += 1
            return await orig()

        h.backend.list_states = counting
        await service.tick()
        self.assertEqual(calls, 1)
        self.assertTrue(card_snapshot(service, 0)["warm"])
        self.assertTrue(card_snapshot(service, 1)["warm"])

    async def test_tick_health_url_transient_retry_and_persistent_failure(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        state = {"fail": 0, "calls": 0}

        async def getter(url):
            state["calls"] += 1
            if state["fail"] > 0:
                state["fail"] -= 1
                return 500
            return 200

        service._http_get = getter
        state["fail"] = 1
        await service.tick()
        self.assertTrue(card_snapshot(service, 0)["warm"])
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(state["calls"], 2)
        # 健康复核间隔内下一次 tick 不重复探测 URL。
        await service.tick()
        self.assertEqual(state["calls"], 2)

        h.clock.advance(6)
        state["fail"] = 100
        await service.tick()
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertIn("c0-vl-a", h.backend.stopped)

    async def test_tick_health_probe_timeout_does_not_block_tick(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        state = {"calls": 0}

        async def getter(url):
            state["calls"] += 1
            if state["calls"] == 1:
                await asyncio.Event().wait()
            return 200

        service._http_get = getter
        loop = asyncio.get_running_loop()
        with mock.patch(
            "controller.multicard.WARM_HEALTH_CHECK_TIMEOUT_S", 0.05
        ):
            started = loop.time()
            await asyncio.wait_for(service.tick(), timeout=1.0)
            elapsed = loop.time() - started
        self.assertLess(elapsed, 0.8)
        self.assertTrue(card_snapshot(service, 0)["warm"])
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(state["calls"], 2)


class ScopedReleaseTest(unittest.IsolatedAsyncioTestCase):
    async def test_scoped_release_only_target_gpu_and_echo_normalized_gpus(self):
        h = make_warm_harness(gpus=(0, 1))
        service = await h.start()
        await make_card_warm(
            h, gpu=0, engine="vl", placement="plc_0", request="r0"
        )
        await make_card_warm(
            h, gpu=1, engine="vl", placement="plc_1", request="r1"
        )
        release_calls = list(h.lease.release_calls)
        stopped_before = list(h.backend.stopped)
        agent_before = list(h.agent.calls)

        result = await service.release_scoped(gpus=[0])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        self.assertEqual(h.lease.release_calls, release_calls)
        self.assertEqual(
            h.backend.stopped,
            stopped_before + ["c0-vl-b", "c0-vl-a"],
        )
        self.assertEqual(h.agent.calls, agent_before + [0])
        card0 = card_snapshot(service, 0)
        card1 = card_snapshot(service, 1)
        self.assertFalse(card0["warm"])
        self.assertEqual(card0["vl"]["state"], "stopped")
        self.assertTrue(card1["warm"])
        self.assertEqual(card1["vl"]["state"], "ready")

        result = await service.release_scoped()
        self.assertEqual(
            result,
            {"status": "completed", "scoped": False, "gpus": [1]},
        )
        self.assertEqual(h.agent.calls, agent_before + [0, 1])
        card1 = card_snapshot(service, 1)
        self.assertFalse(card1["warm"])
        self.assertEqual(card1["vl"]["state"], "stopped")

    async def test_scoped_release_normalizes_unsorted_gpus(self):
        h = make_warm_harness(gpus=(0, 1))
        service = await h.start()
        await make_card_warm(
            h, gpu=0, engine="vl", placement="plc_0", request="r0"
        )
        await make_card_warm(
            h, gpu=1, engine="vl", placement="plc_1", request="r1"
        )
        result = await service.release_scoped(gpus=[1, 0])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0, 1]},
        )

    async def test_scoped_release_noop_is_idempotent(self):
        h = make_warm_harness(gpus=(0, 1))
        service = await h.start()
        result = await service.release_scoped()
        self.assertEqual(
            result,
            {"status": "completed", "scoped": False, "gpus": []},
        )
        self.assertEqual(h.agent.calls, [])
        result = await service.release_scoped(gpus=[0])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        result = await service.release_scoped(gpus=[0])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        # 带 gpus 的请求成功返回前始终核验全部目标 GPU。
        self.assertEqual(h.agent.calls, [0, 0])
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])

    async def test_scoped_release_noop_busy_gpu_not_reported_completed(self):
        h = make_warm_harness(
            gpus=(0,),
            settings_kwargs={"card_cleanup_wait_s": 0.01},
        )
        service = await h.start()
        h.agent.used[0] = 2048
        with self.assertRaises(ScopedReleaseFailedError) as raised:
            await service.release_scoped(gpus=[0])
        self.assertEqual(raised.exception.code, "cleanup_failed")
        self.assertIn(0, h.agent.calls)
        h.agent.used[0] = 1024
        result = await service.release_scoped(gpus=[0])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        self.assertGreaterEqual(len(h.agent.calls), 2)

    async def test_scoped_release_busy_rejects_without_any_modification(self):
        h = make_warm_harness(gpus=(0, 1))
        service = await h.start()
        await service.ensure("vl", "req-busy", 5)
        # 确保占用在卡0。
        active_gpu = next(
            gpu
            for gpu in (0, 1)
            if service._cards[gpu].lease is not None
        )
        other_gpu = 1 - active_gpu
        await make_card_warm(
            h,
            gpu=other_gpu,
            engine="vl",
            placement="plc_other",
            request="r-other",
        )
        release_calls = list(h.lease.release_calls)
        stopped_before = list(h.backend.stopped)
        snapshot_before = service.snapshot()

        with self.assertRaises(ScopedReleaseBusyError) as raised:
            await service.release_scoped()
        self.assertEqual(raised.exception.error, "busy")
        self.assertEqual(raised.exception.code, "active")
        self.assertEqual(raised.exception.http_status, 409)
        self.assertEqual(h.backend.stopped, stopped_before)
        self.assertEqual(h.lease.release_calls, release_calls)
        self.assertEqual(service.snapshot(), snapshot_before)
        self.assertTrue(card_snapshot(service, other_gpu)["warm"])
        self.assertEqual(
            card_snapshot(service, active_gpu)["lease_state"], "held"
        )

        # 指定只释放 warm 目标卡（非 busy 卡）仍可成功。
        result = await service.release_scoped(gpus=[other_gpu])
        self.assertEqual(result["gpus"], [other_gpu])
        self.assertEqual(
            card_snapshot(service, active_gpu)["lease_state"], "held"
        )
        self.assertFalse(card_snapshot(service, other_gpu)["warm"])
        await service.touch("vl", "req-busy", "end")

    async def test_scoped_release_in_progress_maps_to_release_conflict(self):
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        stopped_before = list(h.backend.stopped)
        service._cards[0].warm_evicting = True

        with self.assertRaises(ScopedReleaseInProgressError) as raised:
            await service.release_scoped(gpus=[0])
        self.assertEqual(raised.exception.error, "release_conflict")
        self.assertEqual(raised.exception.code, "release_in_progress")
        self.assertEqual(raised.exception.http_status, 409)
        self.assertEqual(h.backend.stopped, stopped_before)
        self.assertTrue(card_snapshot(service, 0)["warm"])

    async def test_scoped_release_stop_failure_and_gpu_busy_return_cleanup_failed(self):
        # 停止容器失败。
        h = make_warm_harness(gpus=(0,))
        service = await h.start()
        await make_card_warm(h)
        h.backend.fail_stop.add("c0-vl-b")
        with self.assertRaises(ScopedReleaseFailedError) as raised:
            await service.release_scoped(gpus=[0])
        self.assertEqual(raised.exception.error, "release_failed")
        self.assertEqual(raised.exception.code, "cleanup_failed")
        self.assertEqual(raised.exception.http_status, 503)
        self.assertEqual(h.agent.calls, [])

        # 重试（清除故障后）可完成清理。
        h.backend.fail_stop.clear()
        result = await service.release_scoped(gpus=[0])
        self.assertEqual(result["gpus"], [0])
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertEqual(card["vl"]["state"], "stopped")

        # 显存未达标：失败保留 warm_memory_pending，重试必须重新核验。
        h2 = make_warm_harness(
            gpus=(0,),
            settings_kwargs={"card_cleanup_wait_s": 0.01},
        )
        service2 = await h2.start()
        await make_card_warm(h2)
        h2.agent.used[0] = 2048
        with self.assertRaises(ScopedReleaseFailedError) as raised:
            await service2.release_scoped(gpus=[0])
        self.assertEqual(raised.exception.code, "cleanup_failed")
        card2 = card_snapshot(service2, 0)
        self.assertFalse(card2["warm"])
        self.assertTrue(card2["warm_memory_pending"])
        self.assertEqual(card2["vl"]["state"], "stopped")
        first_calls = len(h2.agent.calls)
        self.assertGreater(first_calls, 0)
        with self.assertRaises(ScopedReleaseFailedError):
            await service2.release_scoped(gpus=[0])
        self.assertGreater(len(h2.agent.calls), first_calls)
        self.assertTrue(card_snapshot(service2, 0)["warm_memory_pending"])
        h2.agent.used[0] = 1024
        result = await service2.release_scoped(gpus=[0])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        card2 = card_snapshot(service2, 0)
        self.assertFalse(card2["warm_memory_pending"])
        agent_after_success = len(h2.agent.calls)
        # 成功后的 scoped 调用同样先核验目标 GPU 再返回 200。
        await service2.release_scoped(gpus=[0])
        self.assertEqual(len(h2.agent.calls), agent_after_success + 1)

        # 混合 warm + noop 目标：noop GPU 也必须核验。
        h4 = make_warm_harness(
            gpus=(0, 1),
            settings_kwargs={"card_cleanup_wait_s": 0.01},
        )
        service4 = await h4.start()
        await make_card_warm(
            h4, gpu=0, engine="vl", placement="plc_0", request="r0"
        )
        h4.agent.used[1] = 2048
        with self.assertRaises(ScopedReleaseFailedError):
            await service4.release_scoped(gpus=[0, 1])
        card4 = card_snapshot(service4, 0)
        self.assertFalse(card4["warm"])
        self.assertTrue(card4["warm_memory_pending"])
        self.assertIn(0, h4.agent.calls)
        self.assertIn(1, h4.agent.calls)
        h4.agent.used[1] = 0
        h4.agent.calls.clear()
        result = await service4.release_scoped(gpus=[0, 1])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0, 1]},
        )
        self.assertEqual(sorted(set(h4.agent.calls)), [0, 1])
        self.assertFalse(
            card_snapshot(service4, 0)["warm_memory_pending"]
        )

        # 无 gpus 调用核验失败后重试同样必须复核。
        h5 = make_warm_harness(
            gpus=(0, 1),
            settings_kwargs={"card_cleanup_wait_s": 0.01},
        )
        service5 = await h5.start()
        await make_card_warm(
            h5, gpu=0, engine="vl", placement="plc_0", request="r0"
        )
        h5.agent.used[0] = 2048
        with self.assertRaises(ScopedReleaseFailedError):
            await service5.release_scoped()
        self.assertTrue(
            card_snapshot(service5, 0)["warm_memory_pending"]
        )
        with self.assertRaises(ScopedReleaseFailedError):
            await service5.release_scoped()
        self.assertTrue(
            card_snapshot(service5, 0)["warm_memory_pending"]
        )
        h5.agent.used[0] = 0
        calls_before_success = len(h5.agent.calls)
        result = await service5.release_scoped()
        self.assertEqual(
            result,
            {"status": "completed", "scoped": False, "gpus": [0]},
        )
        self.assertGreater(len(h5.agent.calls), calls_before_success)
        self.assertFalse(
            card_snapshot(service5, 0)["warm_memory_pending"]
        )
        calls_after_success = len(h5.agent.calls)
        result = await service5.release_scoped()
        self.assertEqual(
            result,
            {"status": "completed", "scoped": False, "gpus": []},
        )
        self.assertEqual(len(h5.agent.calls), calls_after_success)

        # Agent 查询异常。
        h3 = make_warm_harness(gpus=(0,))
        service3 = await h3.start()
        await make_card_warm(h3)
        h3.agent.error = RuntimeError("agent down")
        with self.assertRaises(ScopedReleaseFailedError) as raised:
            await service3.release_scoped(gpus=[0])
        self.assertEqual(raised.exception.code, "cleanup_failed")

    async def test_scoped_release_waits_for_tick_stop_retry_without_false_503(self):
        class FlakyBlockingBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.fail_next = False
                self.block_stop = False
                self.stop_started = asyncio.Event()
                self.allow_stop = asyncio.Event()

            async def stop(self, name):
                if self.fail_next:
                    self.fail_next = False
                    raise RuntimeError("stop failed once")
                if self.block_stop and name == "c0-vl-b":
                    self.stop_started.set()
                    await self.allow_stop.wait()
                await super().stop(name)

        backend = FlakyBlockingBackend()
        h = make_warm_harness(
            gpus=(0,),
            backend=backend,
            settings_kwargs={"stop_retry_base_s": 1},
        )
        service = await h.start()
        await make_card_warm(h)
        backend.fail_next = True
        with self.assertRaises(ScopedReleaseFailedError):
            await service.release_scoped(gpus=[0])
        self.assertEqual(
            service._cards[0].vl.state, "stop_failed"
        )
        h.clock.advance(2)

        backend.block_stop = True
        orig_read_states = service._read_container_states_safe
        release_paused = asyncio.Event()
        release_allow = asyncio.Event()
        paused_once = False

        async def wrapped_read_states():
            nonlocal paused_once
            states = await orig_read_states()
            if not paused_once:
                paused_once = True
                release_paused.set()
                await release_allow.wait()
            return states

        service._read_container_states_safe = wrapped_read_states
        release_task = asyncio.create_task(
            service.release_scoped(gpus=[0])
        )
        await asyncio.wait_for(release_paused.wait(), 2)
        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        self.assertEqual(service._cards[0].vl.state, "stopping")
        release_allow.set()
        await asyncio.sleep(0.05)
        self.assertFalse(release_task.done())
        backend.allow_stop.set()
        result, _ = await asyncio.wait_for(
            asyncio.gather(release_task, tick_task), 3
        )
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        card = card_snapshot(service, 0)
        self.assertFalse(card["warm"])
        self.assertFalse(card["warm_memory_pending"])
        self.assertEqual(card["vl"]["state"], "stopped")

    async def test_scoped_release_pending_retry_blocks_concurrent_work(self):
        agent = BlockingGpuAgent()
        h = make_warm_harness(
            gpus=(0,),
            agent=agent,
            settings_kwargs={"card_cleanup_wait_s": 0.01},
        )
        service = await h.start()
        await make_card_warm(h)
        agent.used[0] = 2048
        with self.assertRaises(ScopedReleaseFailedError):
            await service.release_scoped(gpus=[0])
        self.assertTrue(
            card_snapshot(service, 0)["warm_memory_pending"]
        )

        service.settings.card_cleanup_wait_s = 5.0
        agent.block = True
        agent.started.clear()
        agent.allow.clear()
        retry_task = asyncio.create_task(
            service.release_scoped(gpus=[0])
        )
        await asyncio.wait_for(agent.started.wait(), 2)
        card = service._cards[0]
        self.assertTrue(card.warm_evicting)

        adopt_calls_before = len(h.lease.adopt_calls)
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(
                    0,
                    "vl",
                    placement="plc_pending",
                    request="r-pending",
                )
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertIs(raised.exception.retryable, True)
        self.assertEqual(len(h.lease.adopt_calls), adopt_calls_before)

        with self.assertRaises(ScopedReleaseInProgressError) as conflict:
            await service.release_scoped(gpus=[0])
        self.assertEqual(conflict.exception.code, "release_in_progress")

        orig_sleep = service._sleep

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        acquire_before = len(h.lease.acquire_calls)
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-pending", 1)
        service._sleep = orig_sleep
        self.assertEqual(len(h.lease.acquire_calls), acquire_before)
        self.assertIsNone(card.lease)
        self.assertEqual(card.vl.state, "stopped")

        agent.used[0] = 0
        agent.block = False
        agent.allow.set()
        result = await asyncio.wait_for(retry_task, 3)
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        snap = card_snapshot(service, 0)
        self.assertFalse(snap["warm_memory_pending"])
        self.assertIsNone(snap["lease_id"])

    async def test_scoped_release_noop_gpus_reserves_card_during_agent_wait(self):
        agent = BlockingGpuAgent()
        h = make_warm_harness(
            gpus=(0,),
            agent=agent,
            settings_kwargs={"card_cleanup_wait_s": 5.0},
        )
        service = await h.start()
        agent.block = True
        task = asyncio.create_task(service.release_scoped(gpus=[0]))
        await asyncio.wait_for(agent.started.wait(), 2)
        card = service._cards[0]
        self.assertTrue(card.warm_evicting)

        with self.assertRaises(ScopedReleaseInProgressError):
            await service.release_scoped(gpus=[0])
        with self.assertRaises(PlacementNotAdmittedError):
            await service.adopt_placement(
                placement_for(
                    0,
                    "vl",
                    placement="plc_noop",
                    request="r-noop",
                )
            )
        orig_sleep = service._sleep

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        acquire_before = len(h.lease.acquire_calls)
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-noop", 1)
        service._sleep = orig_sleep
        self.assertEqual(len(h.lease.acquire_calls), acquire_before)
        self.assertIsNone(card.lease)

        agent.block = False
        agent.allow.set()
        result = await asyncio.wait_for(task, 3)
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        self.assertFalse(card.warm_evicting)
        self.assertIsNone(card.lease)
        self.assertEqual(card.vl.state, "stopped")

    async def test_scoped_release_stop_and_gpu_wait_share_deadline(self):
        h = make_warm_harness(
            gpus=(0,),
            settings_kwargs={"card_cleanup_wait_s": 1.0},
        )
        service = await h.start()
        await make_card_warm(h)
        captured: dict = {}

        async def fake_stop(card, engine, states, max_wait_s):
            slot = card.slot(engine)
            if slot.state != "stopped":
                h.clock.advance(0.75)
                slot.state = "stopped"
                slot.healthy = False
                slot.load_done = None
            return True

        async def fake_wait(gpus, max_wait_s):
            captured["gpus"] = list(gpus)
            captured["wait"] = max_wait_s
            return True

        service._stop_warm_slot_for_release = fake_stop
        service._wait_gpus_free_scoped = fake_wait
        result = await service.release_scoped(gpus=[0])
        self.assertEqual(
            result,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        self.assertEqual(captured["gpus"], [0])
        self.assertGreater(captured["wait"], 0.1)
        self.assertLess(captured["wait"], 0.5)

    async def test_scoped_release_final_recheck_rejects_state_change(self):
        agent = BlockingGpuAgent()
        h = make_warm_harness(
            gpus=(0,),
            agent=agent,
            settings_kwargs={"card_cleanup_wait_s": 5.0},
        )
        service = await h.start()
        agent.block = True
        task = asyncio.create_task(service.release_scoped(gpus=[0]))
        await asyncio.wait_for(agent.started.wait(), 2)
        card = service._cards[0]
        card.vl.state = "ready"
        card.vl.healthy = True
        agent.block = False
        agent.allow.set()
        with self.assertRaises(ScopedReleaseBusyError) as raised:
            await asyncio.wait_for(task, 3)
        self.assertEqual(raised.exception.code, "active")
        self.assertFalse(card.warm_evicting)

    async def test_pending_card_cold_load_runs_cleaner_before_clearing_pending(self):
        cleaner = FakeCleaner()
        h = make_warm_harness(
            gpus=(0,),
            cleaner=cleaner,
            settings_kwargs={"card_cleanup_wait_s": 0.01},
        )
        service = await h.start()
        await make_card_warm(h)
        h.agent.used[0] = 2048
        with self.assertRaises(ScopedReleaseFailedError):
            await service.release_scoped(gpus=[0])
        self.assertTrue(
            card_snapshot(service, 0)["warm_memory_pending"]
        )
        cleaner_before = len(cleaner.calls)
        await service.ensure("vl", "req-pending-cold", 5)
        self.assertEqual(len(cleaner.calls), cleaner_before + 1)
        snap = card_snapshot(service, 0)
        self.assertEqual(snap["lease_state"], "held")
        self.assertFalse(snap["warm_memory_pending"])
        self.assertEqual(snap["vl"]["state"], "ready")
        await service.touch("vl", "req-pending-cold", "end")

    async def test_release_scoped_validates_gpus_before_write_gate(self):
        h = make_warm_harness(
            gpus=(0,),
            settings_kwargs={"controller_token_file": None},
        )
        service = h.service
        for bad in ([9], [0, 0], [], [True], ["0"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    await service.release_scoped(gpus=bad)
        with self.assertRaises(WriteUnavailableError):
            await service.release_scoped(gpus=[0])
        with self.assertRaises(WriteUnavailableError):
            await service.release_scoped()

    async def test_scoped_release_does_not_touch_other_gpu(self):
        h = make_warm_harness(gpus=(0, 1))
        service = await h.start()
        await make_card_warm(
            h, gpu=0, engine="v6", placement="plc_0v6", request="r0"
        )
        await make_card_warm(
            h, gpu=1, engine="vl", placement="plc_1vl", request="r1"
        )
        stopped_before = list(h.backend.stopped)
        result = await service.release_scoped(gpus=[0])
        self.assertEqual(result["gpus"], [0])
        self.assertEqual(
            h.backend.stopped, stopped_before + ["c0-v6"]
        )
        self.assertEqual(
            card_snapshot(service, 1)["vl"]["state"], "ready"
        )
        self.assertTrue(card_snapshot(service, 1)["warm"])


class FakeScopedService:
    def __init__(self) -> None:
        self.result = {
            "status": "completed",
            "scoped": True,
            "gpus": [0],
        }
        self.error: Exception | None = None
        self.calls: list[tuple] = []

    def health_snapshot(self) -> dict:
        return {
            "state": "ready",
            "startup_pending": False,
            "lease_held": False,
            "engines": {},
            "inflight": {"total": 0, "vl": 0, "v6": 0},
            "gpu_free": True,
        }

    async def release_scoped(self, force: bool = False, gpus=None):
        self.calls.append((force, list(gpus) if gpus is not None else None))
        if self.error is not None:
            raise self.error
        return self.result


class FakeLegacyService:
    def __init__(self) -> None:
        self.operation_id = "op-legacy"
        self.calls: list[bool] = []

    def health_snapshot(self) -> dict:
        return {
            "state": "ready",
            "startup_pending": False,
            "lease_held": False,
            "engines": {},
            "inflight": {"total": 0, "vl": 0, "v6": 0},
            "gpu_free": True,
        }

    def request_release(self, force: bool = False) -> str:
        self.calls.append(force)
        return self.operation_id


class ReleaseApiTest(unittest.IsolatedAsyncioTestCase):
    async def _make_client(self, service) -> TestClient:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        token_file = Path(tmp.name) / "controller.token"
        token_file.write_text(TOKEN + "\n", encoding="utf-8")
        os.chmod(token_file, 0o600)
        settings = ControllerSettings(
            enabled=True,
            dry_run=False,
            takeover=True,
            controller_token_file=token_file,
        )
        app = create_app(settings, service, version="0.4.2")
        server = TestServer(app)
        client = TestClient(server)
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def _post(self, client, payload):
        response = await client.post(
            "/release",
            json=payload,
            headers={TOKEN_HEADER: TOKEN},
        )
        return response, await response.json()

    async def test_release_scoped_success_and_error_mapping(self):
        service = FakeScopedService()
        client = await self._make_client(service)
        response, payload = await self._post(
            client, {"force": False, "gpus": [0]}
        )
        self.assertEqual(response.status, 200)
        self.assertEqual(
            payload,
            {"status": "completed", "scoped": True, "gpus": [0]},
        )
        self.assertEqual(service.calls, [(False, [0])])

        cases = (
            (ScopedReleaseBusyError(), 409, "busy", "active"),
            (
                ScopedReleaseInProgressError(),
                409,
                "release_conflict",
                "release_in_progress",
            ),
            (
                ScopedReleaseFailedError(),
                503,
                "release_failed",
                "cleanup_failed",
            ),
        )
        for error, status, error_code, code in cases:
            with self.subTest(error=type(error).__name__):
                service.error = error
                response, payload = await self._post(
                    client, {"gpus": [0]}
                )
                self.assertEqual(response.status, status)
                self.assertEqual(
                    payload, {"error": error_code, "code": code}
                )

    async def test_release_rejects_invalid_gpus_and_unknown_fields(self):
        service = FakeScopedService()
        client = await self._make_client(service)
        bad_payloads = [
            {"gpus": []},
            {"gpus": None},
            {"gpus": [0, 0]},
            {"gpus": [True]},
            {"gpus": [-1]},
            {"gpus": ["0"]},
            {"gpus": 0},
            {"gpus": {"gpu": 0}},
            {"force": "yes"},
            {"force": False, "unknown": 1},
            {"gpus": [0], "extra": "x"},
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                response, body = await self._post(client, payload)
                self.assertEqual(response.status, 400)
                self.assertEqual(body, {"error": "bad_request"})
        self.assertEqual(service.calls, [])

        service.error = ValueError("gpu 不在本机卡片配置中")
        response, body = await self._post(client, {"gpus": [9]})
        self.assertEqual(response.status, 400)
        self.assertEqual(body, {"error": "bad_request"})

    async def test_health_release_scoped_capability_by_service(self):
        legacy = FakeLegacyService()
        legacy_client = await self._make_client(legacy)
        response = await legacy_client.get("/health")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertIs(payload["release_scoped"], False)

        scoped = FakeScopedService()
        scoped_client = await self._make_client(scoped)
        response = await scoped_client.get("/health")
        self.assertEqual(response.status, 200)
        payload = await response.json()
        self.assertIs(payload["release_scoped"], True)
        self.assertNotIn("token", payload)

    async def test_release_legacy_service_still_works_and_rejects_gpus(self):
        service = FakeLegacyService()
        client = await self._make_client(service)
        response, payload = await self._post(client, {})
        self.assertEqual(response.status, 202)
        self.assertEqual(
            payload, {"operation_id": "op-legacy", "status": "accepted"}
        )
        self.assertEqual(service.calls, [False])

        response, payload = await self._post(client, {"force": True})
        self.assertEqual(response.status, 202)
        self.assertEqual(service.calls, [False, True])

        response, payload = await self._post(client, {"gpus": [0]})
        self.assertEqual(response.status, 503)
        self.assertEqual(payload, {"error": "unsupported_operation"})
        self.assertEqual(service.calls, [False, True])

        response, payload = await self._post(
            client, {"force": False, "unknown": 1}
        )
        self.assertEqual(response.status, 400)
        self.assertEqual(payload, {"error": "bad_request"})


if __name__ == "__main__":
    unittest.main()
