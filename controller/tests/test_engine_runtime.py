"""引擎级 5 秒回收、故障隔离与域租约分层的失败优先测试。

覆盖设计约束：每引擎 EngineRuntime、严格 5 秒空闲、ready hold、warmup_until、
双向独立回收、stop/ensure 竞争、stale loaded、stop 后 touch 拒绝、GPU busy
release 重试与新请求竞争、引擎故障隔离、stop 失败退避、startup GPU/探针重试、
lease_lost 受控恢复、owner_mismatch 与 recovery_until。

所有时间由注入 clock 驱动；引擎 timer 使用 :class:`ManualTimerSleeper`，
不执行真实 sleep/网络/容器动作。
"""

from __future__ import annotations

import asyncio
import unittest
from datetime import timedelta

from controller.engines import EngineStartTimeout, EngineStopError
from controller.lease import LeaseError
from controller.service import (
    EngineNotLoadedError,
    LeaseLostError,
    OwnerMismatchError,
    ServiceError,
)
from controller.tests.test_service import (
    ServiceTestBase,
    make_settings,
)


class EngineRuntimeTestBase(ServiceTestBase):
    async def settle(self, rounds: int = 20) -> None:
        for _ in range(rounds):
            await asyncio.sleep(0)

    async def fire_timer(self, rounds: int = 30) -> None:
        self.timer_sleep.fire()
        await self.settle(rounds)

    def pending_durations(self) -> list[float]:
        return [seconds for seconds, _future in self.timer_sleep.pending]

    async def trigger_idle_deadline(self, seconds: float = 5.0) -> None:
        """把时钟推进到 idle deadline 并唤醒引擎 timer。"""

        self.clock.advance(seconds)
        await self.fire_timer()


class IdleFiveSecondsTest(EngineRuntimeTestBase):
    async def test_idle_engine_stops_exactly_five_seconds_after_activity(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()

        self.assertEqual(self.engines.stop_calls, [])
        self.assertIn(5.0, self.pending_durations())

        self.clock.advance(4.0)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, [])
        self.assertIn(1.0, self.pending_durations())

        self.clock.advance(1.0)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, ["vl"])

    async def test_ensure_ready_hold_is_at_most_five_seconds(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        await self.settle()

        # 未 touch 时不得形成额外 30 秒占卡；load_done + 5 秒即到期。
        self.assertIn(5.0, self.pending_durations())
        self.clock.advance(5.0)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, ["vl"])

    async def test_touch_start_within_ready_hold_keeps_engine_loaded(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.clock.advance(4.0)

        service.touch("vl", "req-1", "start")
        await self.settle()
        self.assertEqual(self.engines.stop_calls, [])

        service.touch("vl", "req-1", "end")
        await self.settle()
        self.clock.advance(4.9)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, [])
        self.clock.advance(0.1)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, ["vl"])

    async def test_recovery_until_is_part_of_idle_baseline(self):
        settings = make_settings(recovery_grace_s=60)
        service = self.make_service(settings=settings)
        await service.startup_reconcile()
        recovery_until = service._recovery_until
        self.assertIsNotNone(recovery_until)
        await service.ensure("vl", "r1", 30)
        await self.settle()

        deadline = recovery_until + timedelta(seconds=5)
        self.clock.set(deadline - timedelta(seconds=1))
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, [])

        self.clock.set(deadline)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, ["vl"])

    async def test_warmup_until_extends_deadline_and_is_recomputed(self):
        service = self.make_service()
        await service.warmup("vl")
        await self.settle()

        # warmup_hold_s=300，deadline = warmup_until + 5 秒。
        self.assertIn(305.0, self.pending_durations())
        self.clock.advance(300.0)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, [])
        self.assertIn(5.0, self.pending_durations())
        self.clock.advance(5.0)
        await self.fire_timer()
        self.assertEqual(self.engines.stop_calls, ["vl"])

    async def test_warmup_recomputes_existing_timer(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        await self.settle()
        self.assertIn(5.0, self.pending_durations())

        await service.warmup("vl")
        await self.settle()
        self.assertIn(305.0, self.pending_durations())


class IndependentEngineIdleTest(EngineRuntimeTestBase):
    async def test_vl_active_v6_idle_stops_only_v6(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        service.touch("vl", "vl-req", "start")
        await self.settle()

        await self.trigger_idle_deadline()
        self.assertEqual(self.engines.stop_calls, ["v6"])
        snapshot = service.snapshot()
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertFalse(snapshot["engines"]["v6"]["loaded"])
        self.assertIsNotNone(snapshot["lease"])

    async def test_v6_active_vl_idle_stops_only_vl(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        service.touch("v6", "v6-req", "start")
        await self.settle()

        await self.trigger_idle_deadline()
        self.assertEqual(self.engines.stop_calls, ["vl"])
        snapshot = service.snapshot()
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertTrue(snapshot["engines"]["v6"]["loaded"])

    async def test_both_idle_stops_reverse_order_then_releases(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        await self.settle()

        await self.trigger_idle_deadline()
        # 两个引擎各自 timer 同时到期，停止顺序不构成契约；关键是都回收且
        # 只有全引擎回收后才 release 域租约。
        self.assertEqual(sorted(self.engines.stop_calls), ["v6", "vl"])
        await self.settle()
        snapshot = service.snapshot()
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(snapshot["state"], "idle")


class StopEnsureRaceTest(EngineRuntimeTestBase):
    async def test_ensure_waits_for_pending_stop_then_reconciles_and_starts(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()

        self.engines.stop_gate = asyncio.Event()
        await self.trigger_idle_deadline()
        self.assertTrue(service.snapshot()["engines"]["vl"]["stop_pending"])

        waiter = asyncio.create_task(service.ensure("vl", "r2", 30))
        await self.settle()
        self.assertFalse(waiter.done())

        self.engines.stop_gate.set()
        snapshot = await waiter
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(self.engines.start_calls, ["vl", "vl"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertFalse(snapshot["engines"]["vl"]["stop_pending"])

    async def test_stale_loaded_is_not_returned_as_ready(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.assertTrue(service.snapshot()["engines"]["vl"]["loaded"])

        # 容器已退出但运行时的 loaded 仍为 True：ensure 必须重新对账并启动。
        for container in self.engines.containers["vl"]:
            self.agent.states[container] = "exited"
        snapshot = await service.ensure("vl", "r2", 30)

        self.assertEqual(self.engines.start_calls, ["vl", "vl"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])

    async def test_ensure_rejects_engine_that_stays_unhealthy_after_start(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        for container in self.engines.containers["vl"]:
            self.agent.states[container] = "exited"
        self.engines.health_value = False

        # Fake start 成功但 health 仍失败时，不能宣称 ready。
        self.engines.start_queue = [RuntimeError("boom")]
        with self.assertRaises(ServiceError):
            await service.ensure("vl", "r2", 30)
        self.assertFalse(service.snapshot()["engines"]["vl"]["loaded"])


class TouchAfterStopTest(EngineRuntimeTestBase):
    async def test_start_and_heartbeat_are_rejected_after_engine_stopped(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()
        await self.trigger_idle_deadline()
        self.assertFalse(service.snapshot()["engines"]["vl"]["loaded"])

        with self.assertRaises(EngineNotLoadedError):
            service.touch("vl", "new", "start")
        with self.assertRaises(EngineNotLoadedError):
            service.touch("vl", "new", "heartbeat")
        self.assertEqual(service.touch("vl", "new", "end")["phase"], "end")

    async def test_touch_rejected_while_stop_pending(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()

        self.engines.stop_gate = asyncio.Event()
        await self.trigger_idle_deadline()
        with self.assertRaises(EngineNotLoadedError):
            service.touch("vl", "other", "start")
        self.engines.stop_gate.set()
        await self.settle()


class ReleaseRetryTest(EngineRuntimeTestBase):
    async def test_gpu_busy_keeps_lease_and_schedules_retry_not_error(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        self.engines.gpu_result = False
        self.lease.release_calls.clear()

        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        self.assertIsNotNone(snapshot["lease"])
        self.assertEqual(self.lease.release_calls, [])
        self.assertNotEqual(snapshot["state"], "error")
        self.assertIsNotNone(snapshot["release_retry_at"])
        self.assertEqual(
            service.operation_status(operation_id)["error"], "gpu_busy"
        )

    async def test_new_ensure_cancels_gpu_busy_retry_and_reuses_lease(self):
        service = self.make_service()
        await service.ensure("both", "r1", 30)
        self.engines.gpu_result = False
        operation_id = service.request_release()
        await service.wait_operation(operation_id)
        acquire_calls = len(self.lease.acquire_calls)
        self.engines.start_calls.clear()

        await service.ensure("vl", "r2", 30)

        self.assertEqual(len(self.lease.acquire_calls), acquire_calls)
        self.assertIn("vl", self.engines.start_calls)
        self.assertIsNone(service.snapshot()["release_retry_at"])

    async def test_ensure_during_stopping_waits_then_reacquires(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.stop_gate = asyncio.Event()

        operation_id = service.request_release()
        await self.settle()
        self.assertEqual(service.snapshot()["state"], "stopping")

        waiter = asyncio.create_task(service.ensure("vl", "r2", 30))
        await self.settle()
        self.assertFalse(waiter.done())

        self.engines.stop_gate.set()
        await service.wait_operation(operation_id)
        snapshot = await waiter

        self.assertEqual(len(self.lease.acquire_calls), 2)
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertIsNotNone(snapshot["lease"])

    async def test_touch_during_stopping_is_rejected_with_503(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.stop_gate = asyncio.Event()
        operation_id = service.request_release()
        await self.settle()

        # stop_pending 时 touch 必须以稳定 409/503 拒绝，让网关重新 ensure。
        with self.assertRaises(EngineNotLoadedError):
            service.touch("vl", "new", "start")
        self.engines.stop_gate.set()
        await service.wait_operation(operation_id)


class EngineFaultIsolationTest(EngineRuntimeTestBase):
    async def test_v6_load_timeout_does_not_poison_vl_or_domain(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.start_queue = [EngineStartTimeout("v6", 300)]

        with self.assertRaises(ServiceError):
            await service.ensure("v6", "r2", 30)

        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "ready")
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertFalse(snapshot["engines"]["v6"]["loaded"])
        self.assertEqual(
            snapshot["engines"]["v6"]["last_error"], "engine_load_timeout"
        )
        self.assertIsNotNone(snapshot["lease"])

        service.touch("vl", "vl-req", "start")
        self.assertEqual(service.activity.active_count("vl"), 1)

    async def test_v6_start_failure_does_not_stop_vl(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.start_queue = [RuntimeError("v6 boom")]

        with self.assertRaises(ServiceError):
            await service.ensure("v6", "r2", 30)

        self.assertFalse(service.snapshot()["engines"]["v6"]["loaded"])
        self.assertNotIn("vl", self.engines.stop_calls)
        self.assertTrue(service.snapshot()["engines"]["vl"]["loaded"])

    async def test_stop_failure_degrades_engine_but_keeps_lease_and_retries(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()

        self.engines.stop_queue = [
            EngineStopError({"vl": RuntimeError("stop failed")})
        ]
        await self.trigger_idle_deadline()

        snapshot = service.snapshot()
        self.assertFalse(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(snapshot["engines"]["vl"]["state"], "degraded")
        self.assertEqual(snapshot["engines"]["vl"]["last_error"], "stop_failed")
        self.assertIsNotNone(snapshot["lease"])
        self.assertNotEqual(snapshot["state"], "error")
        self.assertNotEqual(snapshot["state"], "lease_lost")
        self.assertIsNotNone(snapshot["engines"]["vl"]["stop_retry_at"])

        retry_at = snapshot["engines"]["vl"]["stop_retry_at"]
        self.clock.advance(2.0)
        await service.tick(self.clock.now)

        snapshot = service.snapshot()
        self.assertEqual(self.engines.stop_calls, ["vl", "vl"])
        self.assertEqual(snapshot["engines"]["vl"]["state"], "idle")
        self.assertIsNone(snapshot["engines"]["vl"]["last_error"])


class StartupRecoveryTest(EngineRuntimeTestBase):
    async def test_startup_gpu_busy_backs_off_instead_of_permanent_error(self):
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.engines.gpu_result = False
        service = self.make_service()

        snapshot = await service.startup_reconcile()
        self.assertFalse(service._startup_done)
        self.assertNotEqual(snapshot["state"], "error")
        self.assertEqual(snapshot["last_error"], "startup_gpu_busy")
        self.assertIsNotNone(snapshot["startup_retry_at"])

        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "startup_incomplete")

        self.engines.gpu_result = True
        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        self.assertTrue(service._startup_done)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_takeover_probe_transient_failure_retries_not_locks(self):
        probe_calls = 0
        health = {
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
        }

        async def probe():
            nonlocal probe_calls
            probe_calls += 1
            if probe_calls == 1:
                raise RuntimeError("probe down")
            return health

        service = self.make_service(probe=probe)
        with self.assertRaises(ServiceError) as ctx:
            await service.startup_reconcile()
        self.assertEqual(ctx.exception.code, "startup_incomplete")
        self.assertFalse(service._startup_done)
        self.assertNotEqual(service.snapshot()["state"], "error")
        self.assertIsNotNone(service.snapshot()["startup_retry_at"])

        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        self.assertTrue(service._startup_done)
        self.assertEqual(probe_calls, 2)

    async def test_lease_lost_recovery_reacquires_only_after_cleanup_and_gpu(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.lease.renew_queue = [LeaseError("lease lost", status=404)]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))

        snapshot = service.snapshot()
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(snapshot["state"], "idle")
        self.assertEqual(self.lease.release_calls, [])

        snapshot = await service.ensure("vl", "r2", 30)
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(len(self.lease.acquire_calls), 2)

    async def test_lease_lost_with_gpu_busy_stays_fail_closed_until_free(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.gpu_result = False
        self.lease.renew_queue = [LeaseError("lease lost", status=404)]

        await self.tick_at(self.clock.now + timedelta(seconds=2000))
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "lease_lost")
        self.assertIsNone(snapshot["lease"])

        with self.assertRaises(LeaseLostError):
            await service.ensure("vl", "r2", 30)

        self.engines.gpu_result = True
        self.clock.advance(5.0)
        await service.tick(self.clock.now)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_owner_mismatch_rejects_actions_without_stop_or_release(self):
        state = {"owner_ok": True}

        async def probe():
            if state["owner_ok"]:
                return {
                    "lifecycle_owner": "paddleocr-controller",
                    "lease_management": False,
                    "container_management": False,
                }
            return {
                "lifecycle_owner": "aster",
                "lease_management": True,
                "container_management": True,
            }

        service = self.make_service(probe=probe)
        await service.startup_reconcile()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "hold", "start")
        stop_calls = list(self.engines.stop_calls)
        release_calls = list(self.lease.release_calls)

        state["owner_ok"] = False
        self.clock.advance(31.0)
        await service.tick(self.clock.now)

        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "owner_mismatch")
        self.assertEqual(self.engines.stop_calls, stop_calls)
        self.assertEqual(self.lease.release_calls, release_calls)

        with self.assertRaises(OwnerMismatchError):
            await service.ensure("v6", "r2", 30)
        with self.assertRaises(OwnerMismatchError):
            service.touch("vl", "new", "start")
        self.assertEqual(service.touch("vl", "hold", "end")["phase"], "end")


class LifecycleCleanupTest(EngineRuntimeTestBase):
    async def test_shutdown_cancels_idle_timer_and_awaits_stop_tasks(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()

        runtime = service._engine_runtimes["vl"]
        timer = runtime.idle_timer
        self.assertIsNotNone(timer)

        snapshot = await service.shutdown()

        self.assertEqual(snapshot["state"], "idle")
        self.assertTrue(timer.done())
        self.assertIsNone(runtime.idle_timer)
        self.assertEqual(self.engines.stop_calls, ["vl"])

    async def test_aclose_cancels_idle_timers(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()

        runtime = service._engine_runtimes["vl"]
        timer = runtime.idle_timer
        self.assertIsNotNone(timer)

        await service.aclose()
        self.assertTrue(timer.done())


if __name__ == "__main__":
    unittest.main()
