"""Aster 0.40.24 yield_leases 消费与让路排空测试。"""

from __future__ import annotations

import asyncio
import json
import unittest
from types import SimpleNamespace

import aiohttp
from aiohttp import web

from dataclasses import replace

from controller.center_config import AllowedConfig, placement_group_id
from controller.multicard import (
    CapacityWaitTimeoutError,
    PlacementNotAdmittedError,
    PlacementUnavailableError,
)
from controller.front_proxy import FrontProxy
from controller.pa_heartbeat import HeartbeatLoop
from controller.tests.test_pa_multicard_lifecycle import (
    AdoptLeaseClient,
    make_adopt_harness,
    placement_for,
)
from controller.tests.test_multicard_service import (
    FakeCleaner,
    ServiceHarness,
)


def yield_entry(
    gpu: int,
    lease_id: str,
    epoch: int,
    *,
    server_id: str = "server-70",
    domain: str = "PADDLEOCR",
    group_id: str | None = None,
    gpus=None,
    yield_to: str = "OCR/mineru",
    reason: str = "mineru_priority",
) -> dict:
    return {
        "server_id": server_id,
        "gpu": gpu,
        "lease_id": lease_id,
        "epoch": epoch,
        "domain": domain,
        "group_id": group_id or placement_group_id([gpu]),
        "gpus": [gpu] if gpus is None else gpus,
        "yield_to": yield_to,
        "reason": reason,
    }


def make_custom_harness(
    *,
    gpus=(0,),
    server_id="server-70",
    http_get=None,
    cleaner=None,
    settings_kwargs=None,
):
    allowed = AllowedConfig(
        server_id=server_id,
        epoch=1,
        revision=1,
        vl_gpus=tuple(gpus),
        v6_gpus=tuple(gpus),
    )
    h = ServiceHarness(
        gpus=gpus,
        allowed=allowed,
        http_get=http_get,
        card_cleaner=cleaner,
        settings_kwargs=settings_kwargs,
    )
    lease = AdoptLeaseClient(h.clock, h.settings.lease_ttl_s)
    h.lease = lease
    h.service._lease_client = lease
    return h


class YieldHeartbeatIntegrationTest(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_loop_applies_yield_and_blocks_new_placement(self):
        h = make_adopt_harness(
            gpus=(0, 1),
            settings_kwargs={"instance_capacity": 1, "idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res0 = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_0", request="r0")
        )
        lease = service._cards[0].lease
        entry = yield_entry(0, lease.lease_id, lease.epoch)
        response = {"ok": True, "yield_leases": [entry]}

        class Client:
            async def heartbeat(self, payload):
                return response

        gate = asyncio.Event()

        async def fake_sleep(seconds):
            await gate.wait()

        loop = HeartbeatLoop(
            service, Client(), interval_s=5.0, sleep=fake_sleep
        )
        await loop.start()
        for _ in range(100):
            if service._cards[0].yielded:
                break
            await asyncio.sleep(0.005)
        self.assertTrue(service._cards[0].yielded)
        self.assertFalse(service._cards[1].yielded)
        card0 = service._cards[0]
        self.assertEqual(card0.yield_to, "OCR/mineru")
        self.assertEqual(card0.yield_reason, "mineru_priority")
        self.assertEqual(card0.yield_lease_id, lease.lease_id)
        self.assertEqual(card0.yield_epoch, lease.epoch)
        self.assertEqual(card0.yield_info["gpu"], 0)
        self.assertIsNone(loop.last_yield_error)
        await loop.stop()

        payload = service.heartbeat_payload()
        by_gpu = {}
        for model in payload["models"]:
            gpu = 0 if model["group_id"] == placement_group_id([0]) else 1
            by_gpu.setdefault(gpu, {})[model["model"]] = model
        # 让路卡：available=false，但 loaded/active/queue 真实。
        self.assertIs(by_gpu[0]["vl"]["available"], False)
        self.assertIs(by_gpu[0]["vl"]["loaded"], True)
        self.assertEqual(by_gpu[0]["vl"]["active"], 1)
        self.assertEqual(by_gpu[0]["vl"]["queue"], 0)
        self.assertEqual(by_gpu[0]["vl"]["actual_gpus"], [0])
        self.assertIs(by_gpu[0]["v6"]["available"], False)
        self.assertIs(by_gpu[0]["v6"]["loaded"], False)
        self.assertEqual(by_gpu[0]["vl"]["placement_adopt"], 1)
        self.assertEqual(by_gpu[0]["vl"]["center_placement"], 1)
        # 未让路卡维持正常 available=true。
        self.assertIs(by_gpu[1]["vl"]["available"], True)
        self.assertIs(by_gpu[1]["v6"]["available"], True)

        adopt_calls_before = len(h.lease.adopt_calls)
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(
                    0, "vl", placement="plc_blocked", request="rb"
                )
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertEqual(raised.exception.code, "not_admitted")
        self.assertIs(raised.exception.executed, False)
        self.assertIs(raised.exception.retryable, True)
        self.assertEqual(raised.exception.placement_id, "plc_blocked")
        self.assertEqual(len(h.lease.adopt_calls), adopt_calls_before)

        # 其它未让路卡不受影响。
        res1 = await service.adopt_placement(
            placement_for(1, "vl", placement="plc_other", request="ro")
        )
        self.assertNotEqual(res1.lease_id, res0.lease_id)
        service.release_placement_selection(res0)
        service.release_placement_selection(res1)

    async def test_loop_invalid_yield_does_not_crash_and_records_error(self):
        h = make_adopt_harness(gpus=(0,), cleaner=FakeCleaner())
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        lease = service._cards[0].lease
        good = {
            "ok": True,
            "yield_leases": [
                yield_entry(0, lease.lease_id, lease.epoch)
            ],
        }
        bad = {"ok": True, "yield_leases": "not-a-list"}

        class Client:
            def __init__(self):
                self.responses = [good, bad]

            async def heartbeat(self, payload):
                return self.responses.pop(0)

        loop = HeartbeatLoop(service, Client(), interval_s=5.0)
        self.assertTrue(await loop.run_once())
        self.assertTrue(service._cards[0].yielded)
        self.assertIsNone(loop.last_yield_error)
        self.assertTrue(await loop.run_once())
        # 非 list：保守保持让路状态，并记录脱敏错误。
        self.assertTrue(service._cards[0].yielded)
        self.assertEqual(loop.last_yield_error, "yield_leases_not_list")
        self.assertEqual(service.yield_error, "yield_leases_not_list")
        service.release_placement_selection(res)


class YieldDrainAndRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_drain_active_and_queued_then_release_and_clear_yield(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"instance_capacity": 1, "idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        first = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_1", request="r1")
        )
        lease = service._cards[0].lease
        entry = yield_entry(0, lease.lease_id, lease.epoch)
        yield_response = {"ok": True, "yield_leases": [entry]}

        queued_task = asyncio.create_task(
            service.adopt_placement(
                placement_for(0, "vl", placement="plc_2", request="r2"),
                wait_s=5,
            )
        )
        for _ in range(200):
            if service._cards[0].vl.pending_placements:
                break
            await asyncio.sleep(0.005)
        self.assertEqual(
            len(service._cards[0].vl.pending_placements), 1
        )

        self.assertTrue(service.apply_yield_leases(yield_response))
        card = service._cards[0]
        self.assertTrue(card.yielded)
        self.assertEqual(card.vl.active, 1)
        self.assertEqual(len(card.vl.pending_placements), 1)
        self.assertFalse(queued_task.done())

        hb = service.heartbeat_payload()
        model = next(
            m for m in hb["models"] if m["model"] == "vl"
        )
        self.assertIs(model["available"], False)
        self.assertIs(model["loaded"], True)
        self.assertEqual(model["active"], 1)
        self.assertEqual(model["queue"], 1)
        self.assertGreaterEqual(model["oldest_wait_s"], 0)

        # Minor1：让路中 empty 响应但仍有 active/queued 不清除 yielded。
        self.assertTrue(
            service.apply_yield_leases({"ok": True, "yield_leases": []})
        )
        self.assertTrue(service._cards[0].yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], False
        )

        # 已 active 请求完成：已接单排队 placement 继续拿到容量，不被取消。
        service.release_placement_selection(first)
        second = await asyncio.wait_for(queued_task, 3)
        self.assertEqual(service._cards[0].vl.active, 1)
        self.assertEqual(
            len(service._cards[0].vl.pending_placements), 0
        )
        self.assertEqual(h.lease.release_calls, [])
        service.release_placement_selection(second)
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        # 排空但 lease 尚未释放/容器仍 ready：仍保持 yielded。
        self.assertTrue(service._cards[0].yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], False
        )

        # 两者都完成后 15 秒空闲 → 停全部容器 → 验显存 → 整卡 release。
        h.clock.advance(14)
        await service.tick()
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])
        h.clock.advance(1)
        await service.tick()
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(h.lease.release_calls[0].lease_id, lease.lease_id)
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertTrue(card["yielded"])
        hb = service.heartbeat_payload()
        self.assertIs(hb["models"][0]["available"], False)
        self.assertFalse(hb["models"][0]["loaded"])

        # 释放后心跳仍返回旧组 yield：继续 yielded/available=false 且拒绝新 placement。
        self.assertTrue(service.apply_yield_leases(yield_response))
        self.assertTrue(service._cards[0].yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], False
        )
        adopt_calls = len(h.lease.adopt_calls)
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(0, "vl", placement="plc_3", request="r3")
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertEqual(len(h.lease.adopt_calls), adopt_calls)

        # 缺失 yield_leases / None：保持让路状态。
        for response in ({"ok": True}, {"ok": True, "yield_leases": None}):
            self.assertTrue(service.apply_yield_leases(response))
            self.assertTrue(service._cards[0].yielded)
            self.assertIs(
                service.heartbeat_payload()["models"][0]["available"],
                False,
            )

        # 空数组：清除让路，恢复 available=true 并允许新 placement。
        self.assertTrue(
            service.apply_yield_leases({"ok": True, "yield_leases": []})
        )
        self.assertFalse(service._cards[0].yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )
        third = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_3", request="r3")
        )
        self.assertEqual(len(h.lease.adopt_calls), adopt_calls + 1)
        service.release_placement_selection(third)

    async def test_yielded_ensure_uses_other_card_and_never_loads_yielded(self):
        h = make_adopt_harness(
            gpus=(0, 1),
            settings_kwargs={"instance_capacity": 1, "idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res0 = await service.adopt_placement(placement_for(0, "vl"))
        lease0 = service._cards[0].lease
        service.release_placement_selection(res0)
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease0.lease_id, lease0.epoch)
                ],
            }
        )
        self.assertTrue(service._cards[0].yielded)

        # direct ensure 不加载/复用 yielded 卡0，在卡1加载。
        await service.ensure("vl", "direct-1", 5)
        snap = service.snapshot()
        cards = {c["gpu"]: c for c in snap["cards"]}
        self.assertEqual(cards[0]["vl"]["active"], 0)
        self.assertEqual(cards[1]["vl"]["state"], "ready")
        self.assertEqual(cards[1]["vl"]["active"], 1)
        self.assertEqual(
            [call["gpus"] for call in h.lease.acquire_calls], [[1]]
        )
        await service.touch("vl", "direct-1", "end")

        # 仅 yielded 卡可用时 ensure 超时且不启动新加载。
        h2 = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"instance_capacity": 1, "idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service2 = await h2.start()
        res = await service2.adopt_placement(placement_for(0, "vl"))
        lease = service2._cards[0].lease
        service2.release_placement_selection(res)
        service2.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )
        started_before = list(h2.backend.started)

        async def fast_sleep(_seconds):
            h2.clock.advance(1.0)
            await asyncio.sleep(0)

        service2._sleep = fast_sleep
        with self.assertRaises(CapacityWaitTimeoutError):
            await service2.ensure("vl", "new", 2)
        self.assertEqual(h2.backend.started, started_before)
        self.assertEqual(service2._cards[0].vl.active, 0)
        self.assertEqual(h2.lease.acquire_calls, [])

    async def test_yielded_gpu_busy_retry_then_release_stays_unavailable(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        lease = service._cards[0].lease
        service.release_placement_selection(res)
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )
        h.agent.used[0] = 2048
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(h.lease.release_calls, [])
        self.assertIsNotNone(service.snapshot()["cards"][0]["lease_id"])
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], False
        )

        h.agent.used[0] = 1024
        h.clock.advance(h.settings.release_retry_base_s + 1)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], False
        )
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )


    async def test_yield_during_loading_ensure_still_completes(self):
        health_started = asyncio.Event()
        health_allow = asyncio.Event()

        async def gated_get(url):
            if ":17000/" in url:
                health_started.set()
                await health_allow.wait()
            return 200

        h = make_custom_harness(
            gpus=(0,),
            http_get=gated_get,
            cleaner=FakeCleaner(),
            settings_kwargs={
                "idle_grace_s": 15,
                "vl_start_timeout_s": 5,
            },
        )
        service = await h.start()
        res_v6 = await service.adopt_placement(
            placement_for(0, "v6", placement="plc_v6", request="rv6")
        )
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-load", 5)
        )
        await asyncio.wait_for(health_started.wait(), 2)
        for _ in range(200):
            if service._cards[0].pending_ensure.get("vl"):
                break
            await asyncio.sleep(0.005)
        card = service._cards[0]
        self.assertTrue(card.pending_ensure.get("vl"))
        lease = card.lease
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )
        self.assertTrue(card.yielded)
        # 已登记 waiter 的 pending_ensure 不被 yield 清除，queue 真实。
        await asyncio.sleep(0.06)
        self.assertTrue(card.pending_ensure.get("vl"))
        h.clock.advance(2)
        hb = service.heartbeat_payload()
        vl0 = next(
            m for m in hb["models"]
            if m["model"] == "vl" and m["group_id"] == placement_group_id([0])
        )
        self.assertIs(vl0["available"], False)
        self.assertEqual(vl0["queue"], 1)
        self.assertGreaterEqual(vl0["oldest_wait_s"], 2)

        health_allow.set()
        await asyncio.wait_for(ensure_task, 5)
        snap = service.snapshot()["cards"][0]
        self.assertEqual(snap["vl"]["state"], "ready")
        self.assertEqual(snap["vl"]["active"], 1)
        self.assertIn("req-load", card.vl.active_rids)
        self.assertEqual(h.lease.acquire_calls, [])
        service.release_placement_selection(res_v6)
        await service.touch("vl", "req-load", "end")

    async def test_yield_while_ensure_queued_still_gets_capacity(self):
        h = make_custom_harness(
            gpus=(0,),
            cleaner=FakeCleaner(),
            settings_kwargs={
                "idle_grace_s": 15,
                "instance_capacity": 1,
            },
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        card = service._cards[0]
        lease = card.lease
        wait_task = asyncio.create_task(
            service.ensure("vl", "req-q", 5)
        )
        for _ in range(200):
            if card.pending_ensure.get("vl") and service._waiters["vl"]:
                break
            await asyncio.sleep(0.005)
        self.assertTrue(card.pending_ensure.get("vl"))
        self.assertFalse(wait_task.done())

        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )
        await asyncio.sleep(0.06)
        self.assertTrue(card.yielded)
        self.assertTrue(card.pending_ensure.get("vl"))
        hb = service.heartbeat_payload()
        vl0 = next(
            m for m in hb["models"]
            if m["model"] == "vl" and m["group_id"] == placement_group_id([0])
        )
        self.assertIs(vl0["available"], False)
        self.assertEqual(vl0["active"], 1)
        self.assertEqual(vl0["queue"], 1)

        # 原有 active 完成后容量释放，yield 前等待者仍被接单完成。
        service.release_placement_selection(res)
        await asyncio.wait_for(wait_task, 5)
        snap = service.snapshot()["cards"][0]
        self.assertEqual(snap["vl"]["state"], "ready")
        self.assertEqual(snap["vl"]["active"], 1)
        self.assertIn("req-q", card.vl.active_rids)
        self.assertFalse(card.pending_ensure.get("vl"))
        self.assertEqual(h.lease.adopt_calls and len(h.lease.adopt_calls), 1)
        self.assertEqual(h.lease.acquire_calls, [])
        await service.touch("vl", "req-q", "end")

    async def test_yield_after_new_ensure_cannot_use_yielded_card(self):
        h = make_custom_harness(
            gpus=(0,),
            cleaner=FakeCleaner(),
            settings_kwargs={
                "idle_grace_s": 15,
                "instance_capacity": 1,
            },
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        card = service._cards[0]
        lease = card.lease
        service.release_placement_selection(res)
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "new-after-yield", 2)
        self.assertFalse(card.pending_ensure.get("vl"))
        self.assertEqual(card.vl.active, 0)
        self.assertEqual(card.vl.active_rids, set())
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], False
        )


    async def test_lease_lost_clears_preserved_ensure_and_clears_yield_when_idle(self):
        from controller.lease import LeaseError

        h = make_custom_harness(
            gpus=(0,),
            cleaner=FakeCleaner(),
            settings_kwargs={
                "idle_grace_s": 15,
                "instance_capacity": 1,
            },
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        card = service._cards[0]
        lease = card.lease
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-wait", 5)
        )
        for _ in range(200):
            if card.pending_ensure.get("vl"):
                break
            await asyncio.sleep(0.005)
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )
        self.assertTrue(card.yielded)
        self.assertTrue(card.pending_ensure.get("vl"))
        self.assertTrue(card.yield_preserved_waiters)

        h.lease.fail_renew[lease.lease_id] = LeaseError(
            "gone", status=404, detail="gone"
        )
        h.clock.advance(1300)
        await service.tick()
        self.assertFalse(card.pending_ensure)
        self.assertEqual(card.yield_preserved_waiters, set())
        self.assertIsNone(card.lease)
        self.assertEqual(card.lease_state, "idle")
        self.assertEqual(card.vl.state, "stopped")
        self.assertEqual(h.lease.release_calls, [])

        ensure_task.cancel()
        try:
            await ensure_task
        except asyncio.CancelledError:
            pass
        self.assertTrue(card.yielded)
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        self.assertFalse(card.yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )
        service.release_placement_selection(res)

    async def test_yield_preserved_ensure_health_failure_clears_and_releases(self):
        async def failing_health(url):
            if ":17000/" in url:
                return 500
            return 200

        h = make_custom_harness(
            gpus=(0,),
            http_get=failing_health,
            cleaner=FakeCleaner(),
            settings_kwargs={
                "idle_grace_s": 15,
                "vl_start_timeout_s": 1,
            },
        )
        service = await h.start()
        res_v6 = await service.adopt_placement(
            placement_for(0, "v6", placement="plc_v6", request="rv6")
        )
        card = service._cards[0]
        lease = card.lease
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-fail", 2)
        )
        await asyncio.wait_for(
            asyncio.gather(ensure_task, return_exceptions=True), 3
        )
        # health 失败后 yielded 卡不重试加载，pending/preserved 被清理。
        for _ in range(100):
            if not card.pending_ensure.get("vl"):
                break
            await asyncio.sleep(0.005)
        self.assertFalse(card.pending_ensure.get("vl"))
        self.assertEqual(card.yield_preserved_waiters, set())
        self.assertEqual(card.vl.state, "stopped")

        # 已释放 active 后按空闲规则停容器并退租，不被 preserved pending 卡死。
        service.release_placement_selection(res_v6)
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(h.lease.release_calls[0].lease_id, lease.lease_id)
        self.assertIsNone(service.snapshot()["cards"][0]["lease_id"])
        self.assertEqual(
            service.snapshot()["cards"][0]["lease_state"], "idle"
        )
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        self.assertFalse(card.yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )

    async def test_shutdown_clears_preserved_pending_and_releases(self):
        h = make_custom_harness(
            gpus=(0,),
            cleaner=FakeCleaner(),
            settings_kwargs={
                "idle_grace_s": 15,
                "instance_capacity": 1,
            },
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        card = service._cards[0]
        lease = card.lease
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-wait", 5)
        )
        for _ in range(200):
            if card.pending_ensure.get("vl"):
                break
            await asyncio.sleep(0.005)
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )
        self.assertTrue(card.pending_ensure.get("vl"))
        self.assertTrue(card.yield_preserved_waiters)

        await service.shutdown()
        self.assertFalse(card.pending_ensure)
        self.assertEqual(card.yield_preserved_waiters, set())
        self.assertIsNone(card.lease)
        self.assertEqual(card.lease_state, "idle")
        self.assertEqual(len(h.lease.release_calls), 1)
        ensure_task.cancel()
        try:
            await ensure_task
        except asyncio.CancelledError:
            pass
        service.release_placement_selection(res)


class YieldMatchingAndPreservationTest(unittest.IsolatedAsyncioTestCase):
    async def test_matching_rules_server_domain_group_gpu_lease(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        lease = service._cards[0].lease
        base = yield_entry(0, lease.lease_id, lease.epoch)

        mismatches = [
            {**base, "server_id": "server-other"},
            {**base, "domain": "OCR"},
            {**base, "gpu": 1, "gpus": [1]},
            {**base, "gpus": [1]},
            {**base, "group_id": placement_group_id([1])},
            {**base, "lease_id": "other-lease"},
            {**base, "epoch": lease.epoch + 1},
        ]
        for entry in mismatches:
            with self.subTest(entry=entry):
                service.apply_yield_leases(
                    {"ok": True, "yield_leases": [entry]}
                )
                self.assertFalse(service._cards[0].yielded)
                self.assertIs(
                    service.heartbeat_payload()["models"][0]["available"],
                    True,
                )

        # domain 大小写归一匹配。
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [{**base, "domain": "paddleocr"}],
            }
        )
        self.assertTrue(service._cards[0].yielded)
        self.assertEqual(
            service._cards[0].yield_info["domain"], "PADDLEOCR"
        )

        # 缺失字段/None 保持 yield；非法非 list/非法元素保守保持并记录错误。
        for response in ({"ok": True}, {"ok": True, "yield_leases": None}):
            service.apply_yield_leases(response)
            self.assertTrue(service._cards[0].yielded)
        for bad_response in (
            {"ok": True, "yield_leases": "bad"},
            {"ok": True, "yield_leases": [base, {"gpu": 0}]},
            {"ok": True, "yield_leases": [{**base, "gpu": True}]},
            {"ok": True, "yield_leases": [{**base, "gpus": "[0]"}]},
            {"ok": True, "yield_leases": [{**base, "epoch": False}]},
            {"ok": True, "yield_leases": [{**base, "yield_to": 1}]},
        ):
            with self.subTest(bad_response=bad_response):
                self.assertFalse(
                    service.apply_yield_leases(bad_response)
                )
                self.assertTrue(service._cards[0].yielded)
                self.assertIsNotNone(service.yield_error)
        # 缺失/None yield 字段保持让路状态并清空陈旧 yield_error。
        self.assertIsNotNone(service.yield_error)
        self.assertTrue(service.apply_yield_leases({"ok": True}))
        self.assertTrue(service._cards[0].yielded)
        self.assertIsNone(service.yield_error)
        service.apply_yield_leases({"ok": True, "yield_leases": "bad"})
        self.assertIsNotNone(service.yield_error)
        self.assertTrue(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": None}
            )
        )
        self.assertTrue(service._cards[0].yielded)
        self.assertIsNone(service.yield_error)
        self.assertFalse(service.apply_yield_leases("not-a-dict"))

        # Minor1：仍有 lease/未空闲时，空数组不清除 yielded。
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        self.assertTrue(service._cards[0].yielded)
        service.release_placement_selection(res)
        h.clock.advance(16)
        await service.tick()
        self.assertIsNone(service._cards[0].lease)
        # 本地释放/空闲后，空数组清除 yielded 并恢复 available。
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        self.assertFalse(service._cards[0].yielded)
        self.assertIsNone(service.yield_error)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )

    async def test_yield_without_local_lease_blocks_until_cleared(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        old_entry = yield_entry(0, "old-lease", 2)
        self.assertTrue(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": [old_entry]}
            )
        )
        self.assertTrue(service._cards[0].yielded)
        self.assertIsNone(service._cards[0].lease)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], False
        )
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(placement_for(0, "vl"))
        self.assertEqual(raised.exception.http_status, 503)
        self.assertEqual(len(h.lease.adopt_calls), 0)

        # 心跳缺失 yield 字段仍保持；空数组才恢复。
        service.apply_yield_leases({"ok": True})
        self.assertTrue(service._cards[0].yielded)
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        self.assertFalse(service._cards[0].yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )

    async def test_server_id_unverifiable_when_allowed_empty_and_no_lease(self):
        h = make_custom_harness(server_id="")
        service = await h.start()
        card = service._cards[0]
        other = yield_entry(0, "old-lease", 2, server_id="server-other")
        self.assertFalse(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": [other]}
            )
        )
        self.assertFalse(card.yielded)
        self.assertEqual(service.yield_error, "yield_server_unverifiable")
        # 已有 yield 时不可验证条目保守保持，不清除/不误改。
        card.yielded = True
        card.yield_info = {"sentinel": True}
        self.assertFalse(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": [other]}
            )
        )
        self.assertTrue(card.yielded)
        self.assertEqual(card.yield_info, {"sentinel": True})
        self.assertEqual(service.yield_error, "yield_server_unverifiable")

    async def test_lease_server_and_allowed_server_validation(self):
        # allowed 为空但本地 lease server 可验证：匹配 lease.server 才命中。
        h = make_custom_harness(server_id="")
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        card = service._cards[0]
        lease = card.lease
        self.assertEqual(lease.server_id, "server-70")
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(
                        0,
                        lease.lease_id,
                        lease.epoch,
                        server_id="server-99",
                    )
                ],
            }
        )
        self.assertFalse(card.yielded)
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(
                        0,
                        lease.lease_id,
                        lease.epoch,
                        server_id="server-70",
                    )
                ],
            }
        )
        self.assertTrue(card.yielded)
        service.release_placement_selection(res)

        # lease.server 与 allowed 不一致：忽略并记录/不应用/不清除。
        h2 = make_custom_harness(server_id="server-70")
        service2 = await h2.start()
        res2 = await service2.adopt_placement(placement_for(0, "vl"))
        card2 = service2._cards[0]
        lease2 = replace(card2.lease, server_id="server-99")
        card2.lease = lease2
        self.assertFalse(
            service2.apply_yield_leases(
                {
                    "ok": True,
                    "yield_leases": [
                        yield_entry(
                            0,
                            lease2.lease_id,
                            lease2.epoch,
                            server_id="server-99",
                        )
                    ],
                }
            )
        )
        self.assertFalse(card2.yielded)
        self.assertEqual(service2.yield_error, "yield_server_mismatch")
        card2.yielded = True
        card2.yield_info = {"sentinel": 1}
        self.assertFalse(
            service2.apply_yield_leases(
                {
                    "ok": True,
                    "yield_leases": [
                        yield_entry(
                            0,
                            lease2.lease_id,
                            lease2.epoch,
                            server_id="server-99",
                        )
                    ],
                }
            )
        )
        self.assertTrue(card2.yielded)
        service2.release_placement_selection(res2)

        # lease.server_id 缺失：不可验证，不命中。
        h3 = make_custom_harness(server_id="server-70")
        service3 = await h3.start()
        res3 = await service3.adopt_placement(placement_for(0, "vl"))
        card3 = service3._cards[0]
        lease3 = replace(card3.lease, server_id="")
        card3.lease = lease3
        self.assertFalse(
            service3.apply_yield_leases(
                {
                    "ok": True,
                    "yield_leases": [
                        yield_entry(
                            0,
                            lease3.lease_id,
                            lease3.epoch,
                            server_id="server-70",
                        )
                    ],
                }
            )
        )
        self.assertFalse(card3.yielded)
        self.assertEqual(
            service3.yield_error, "yield_server_unverifiable"
        )
        service3.release_placement_selection(res3)

    async def test_yield_entry_lengths_and_count_limits(self):
        h = make_custom_harness()
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        lease = service._cards[0].lease
        base = yield_entry(0, lease.lease_id, lease.epoch)
        service.apply_yield_leases(
            {"ok": True, "yield_leases": [base]}
        )
        self.assertTrue(service._cards[0].yielded)
        overlong = [
            {**base, "server_id": "s" * 257},
            {**base, "lease_id": "l" * 257},
            {**base, "domain": "d" * 65},
            {**base, "group_id": "g" * 129},
            {**base, "yield_to": "y" * 257},
            {**base, "reason": "r" * 257},
        ]
        for entry in overlong:
            with self.subTest(entry=list(entry)):
                self.assertFalse(
                    service.apply_yield_leases(
                        {"ok": True, "yield_leases": [entry]}
                    )
                )
                self.assertTrue(service._cards[0].yielded)
                self.assertEqual(
                    service.yield_error, "yield_leases_invalid_entry"
                )
        self.assertFalse(
            service.apply_yield_leases(
                {"ok": True, "yield_leases": [base] * 257}
            )
        )
        self.assertEqual(
            service.yield_error, "yield_leases_too_many"
        )
        self.assertTrue(service._cards[0].yielded)
        # snapshot 不因超长非法条目膨胀。
        self.assertLess(
            len(json.dumps(service.snapshot(), ensure_ascii=False)),
            16384,
        )
        service.release_placement_selection(res)

    async def test_old_yield_cleared_when_local_lease_replaced_different(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        lease = service._cards[0].lease
        old_entry = yield_entry(0, "old-lease", 2)
        # 新 lease 存在且与旧 yield 不匹配：不错误让路。
        service.apply_yield_leases(
            {"ok": True, "yield_leases": [old_entry]}
        )
        self.assertFalse(service._cards[0].yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )

        # 先按当前 lease 让路；旧条目在租约释放/空闲后仍按组匹配保持，
        # 只有清除响应（空数组）且本地空闲才清除。
        current = yield_entry(0, lease.lease_id, lease.epoch)
        service.apply_yield_leases(
            {"ok": True, "yield_leases": [current]}
        )
        self.assertTrue(service._cards[0].yielded)
        service.release_placement_selection(res)
        h.clock.advance(16)
        await service.tick()
        self.assertIsNone(service._cards[0].lease)
        service.apply_yield_leases(
            {"ok": True, "yield_leases": [old_entry]}
        )
        self.assertTrue(service._cards[0].yielded)
        service.apply_yield_leases({"ok": True, "yield_leases": []})
        self.assertFalse(service._cards[0].yielded)
        self.assertIs(
            service.heartbeat_payload()["models"][0]["available"], True
        )

    async def test_yield_active_ensure_touch_keeps_working(self):
        h = make_adopt_harness(gpus=(0,), cleaner=FakeCleaner())
        service = await h.start()
        await service.ensure("vl", "req-active", 5)
        lease = service._cards[0].lease
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease.lease_id, lease.epoch)
                ],
            }
        )
        self.assertTrue(service._cards[0].yielded)
        # 已登记 active 请求的 touch heartbeat/end 继续可用。
        result = await service.touch("vl", "req-active", "heartbeat")
        self.assertEqual(result["active_count"], 1)
        result = await service.touch("vl", "req-active", "end")
        self.assertEqual(result["active_count"], 0)
        self.assertEqual(len(h.lease.release_calls), 0)
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 1)


class YieldProxyBindingTest(unittest.IsolatedAsyncioTestCase):
    async def test_select_proxy_binds_request_id_and_skips_yielded_for_new(self):
        h = make_adopt_harness(
            gpus=(0, 1),
            settings_kwargs={"instance_capacity": 1, "idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        await service.ensure("vl", "A", 5)
        card0 = service._cards[0]
        card1 = service._cards[1]
        self.assertIn("A", card0.vl.active_rids)
        self.assertEqual(card0.vl.state, "ready")
        lease0 = card0.lease
        service.apply_yield_leases(
            {
                "ok": True,
                "yield_leases": [
                    yield_entry(0, lease0.lease_id, lease0.epoch)
                ],
            }
        )
        self.assertTrue(card0.yielded)

        # yield 后新 ensure B 不落到 yielded 卡0，而在卡1加载。
        await service.ensure("vl", "B", 5)
        self.assertIn("B", card1.vl.active_rids)
        self.assertEqual(card1.vl.state, "ready")
        self.assertNotIn("B", card0.vl.active_rids)

        # B 的代理选择必须绑定到 B -> 卡1，不得抢用卡0的 A 预约。
        sel_b = await service.select_proxy_instance(
            "vl", wait_s=0, request_id="B"
        )
        self.assertIsNotNone(sel_b)
        self.assertEqual(sel_b.gpu, 1)
        self.assertTrue(service.release_proxy_selection(sel_b))

        # yield 前登记的 A 仍可在 yielded 卡0完成代理。
        sel_a = await service.select_proxy_instance(
            "vl", wait_s=0, request_id="A"
        )
        self.assertIsNotNone(sel_a)
        self.assertEqual(sel_a.gpu, 0)
        self.assertTrue(service.release_proxy_selection(sel_a))

        # 不存在的 request_id 不分配；同 request_id 不可重复占用。
        self.assertIsNone(
            await service.select_proxy_instance(
                "vl", wait_s=0, request_id="C"
            )
        )
        sel_a2 = await service.select_proxy_instance(
            "vl", wait_s=0, request_id="A"
        )
        self.assertIsNotNone(sel_a2)
        self.assertIsNone(
            await service.select_proxy_instance(
                "vl", wait_s=0, request_id="A"
            )
        )
        self.assertTrue(service.release_proxy_selection(sel_a2))

        # 无 request_id 的旧调用跳过 yielded 卡0，只选卡1。
        sel_legacy = await service.select_proxy_instance("vl", wait_s=0)
        self.assertIsNotNone(sel_legacy)
        self.assertEqual(sel_legacy.gpu, 1)
        self.assertTrue(service.release_proxy_selection(sel_legacy))
        await service.touch("vl", "A", "end")
        await service.touch("vl", "B", "end")

    async def test_front_proxy_reads_internal_request_id_header(self):
        records = []

        async def upstream_handler(request: web.Request) -> web.Response:
            await request.read()
            records.append(dict(request.headers))
            return web.Response(text="ok")

        up_app = web.Application()
        up_app.router.add_route("*", "/{tail:.*}", upstream_handler)
        up_runner = web.AppRunner(up_app, access_log=None)
        await up_runner.setup()
        up_site = web.TCPSite(up_runner, "127.0.0.1", 0)
        await up_site.start()
        self.addAsyncCleanup(up_runner.cleanup)
        up_port = int(up_runner.addresses[0][1])

        class FakeService:
            def __init__(self):
                self.select_calls = []
                self.release_calls = []

            async def select_proxy_instance(
                self, engine, *, wait_s=0.0, request_id=None
            ):
                self.select_calls.append((engine, wait_s, request_id))
                return SimpleNamespace(
                    engine=engine,
                    gpu=0,
                    epoch=1,
                    request_id=request_id,
                )

            def release_proxy_selection(self, selection):
                self.release_calls.append(selection)
                return True

            def instance_upstream(self, engine, gpu):
                return f"http://127.0.0.1:{up_port}"

        service = FakeService()
        proxy = FrontProxy(service, None, select_wait_s=0.0)
        proxy._client = aiohttp.ClientSession()

        async def close_proxy():
            await proxy._client.close()

        self.addAsyncCleanup(close_proxy)

        async def ingress_handler(request: web.Request):
            return await proxy._forward("vl", request)

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", ingress_handler)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        self.addAsyncCleanup(runner.cleanup)
        port = int(runner.addresses[0][1])

        async with aiohttp.ClientSession() as client:
            async with client.post(
                f"http://127.0.0.1:{port}/ocr",
                data=b"body",
                headers={"X-PA-Internal-Request-Id": "B"},
            ) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(await response.text(), "ok")
            async with client.post(
                f"http://127.0.0.1:{port}/ocr", data=b"body"
            ) as response:
                self.assertEqual(response.status, 200)
            async with client.post(
                f"http://127.0.0.1:{port}/ocr",
                data=b"body",
                headers={"X-PA-Internal-Request-Id": "bad id"},
            ) as response:
                self.assertEqual(response.status, 400)

        self.assertEqual(
            [call[2] for call in service.select_calls], ["B", None]
        )
        self.assertEqual(len(service.release_calls), 2)
        # 内部请求头不向模型 upstream 泄漏。
        self.assertTrue(
            all(
                "X-PA-Internal-Request-Id" not in headers
                for headers in records
            )
        )

    async def test_front_proxy_old_async_release_fallback_request_id(self):
        class OldAsyncServiceEpoch:
            def __init__(self):
                self.calls = []

            async def select_proxy_instance(self, engine, *, wait_s=0.0):
                return None

            async def release_proxy_instance(
                self, engine, gpu, epoch=None
            ):
                self.calls.append((engine, gpu, epoch))

        class OldAsyncServiceBasic:
            def __init__(self):
                self.calls = []

            async def select_proxy_instance(self, engine, *, wait_s=0.0):
                return None

            async def release_proxy_instance(self, engine, gpu):
                self.calls.append((engine, gpu))

        service = OldAsyncServiceEpoch()
        proxy = FrontProxy(service, None)
        selection = SimpleNamespace(gpu=0, epoch=1, request_id="B")
        await proxy._release_proxy("vl", selection)
        self.assertEqual(service.calls, [("vl", 0, 1)])

        service2 = OldAsyncServiceBasic()
        proxy2 = FrontProxy(service2, None)
        await proxy2._release_proxy("vl", selection)
        self.assertEqual(service2.calls, [("vl", 0)])


if __name__ == "__main__":
    unittest.main()
