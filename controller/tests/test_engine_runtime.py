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
from controller.lease import LeaseError, LeaseInfo
from controller.state import StateStore
from controller.service import (
    EngineNotLoadedError,
    LeaseLostError,
    OwnerMismatchError,
    ReleaseInProgressError,
    ServiceError,
    TakeoverPendingError,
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
        self.assertEqual(ctx.exception.code, "takeover_pending")
        self.assertFalse(service._startup_done)
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "takeover_pending")
        self.assertTrue(snapshot["startup_pending"])
        self.assertFalse(snapshot["owner_verified"])
        self.assertIsNotNone(snapshot["startup_retry_at"])
        self.assertEqual(self.engines.stop_calls, [])

        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        self.assertTrue(service._startup_done)
        self.assertTrue(service.snapshot()["owner_verified"])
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


class OwnerRecheckTest(EngineRuntimeTestBase):
    async def test_periodic_probe_exception_enters_mismatch_then_recovers(self):
        mode = {"value": "ok"}

        async def probe():
            if mode["value"] == "raise":
                raise RuntimeError("probe down")
            if mode["value"] == "mismatch":
                return {
                    "lifecycle_owner": "aster",
                    "lease_management": True,
                    "container_management": True,
                }
            return {
                "lifecycle_owner": "paddleocr-controller",
                "lease_management": False,
                "container_management": False,
            }

        service = self.make_service(probe=probe)
        await service.startup_reconcile()
        self.assertTrue(service.snapshot()["owner_verified"])
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "hold", "start")
        stop_calls = list(self.engines.stop_calls)
        release_calls = list(self.lease.release_calls)

        mode["value"] = "raise"
        self.clock.advance(31.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "owner_mismatch")
        self.assertFalse(snapshot["owner_verified"])
        self.assertEqual(self.engines.stop_calls, stop_calls)
        self.assertEqual(self.lease.release_calls, release_calls)
        self.assertIsNone(snapshot["release_retry_at"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])

        mode["value"] = "ok"
        self.clock.advance(31.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertNotEqual(snapshot["state"], "owner_mismatch")
        self.assertTrue(snapshot["owner_verified"])
        self.assertIsNone(snapshot["last_error"])
        self.assertEqual(snapshot["engines"]["vl"]["state"], "ready")

        service.touch("vl", "hold", "end")
        await self.settle()
        self.assertIsNotNone(service._engine("vl").idle_timer)

    async def test_owner_mismatch_cancels_existing_release_retry(self):
        mode = {"value": "ok"}

        async def probe():
            if mode["value"] == "raise":
                raise RuntimeError("probe down")
            return {
                "lifecycle_owner": "paddleocr-controller",
                "lease_management": False,
                "container_management": False,
            }

        service = self.make_service(probe=probe)
        await service.startup_reconcile()
        await service.ensure("vl", "r1", 30)
        self.engines.gpu_result = False
        operation_id = service.request_release()
        await service.wait_operation(operation_id)
        self.assertIsNotNone(service.snapshot()["release_retry_at"])

        mode["value"] = "raise"
        self.clock.advance(31.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "owner_mismatch")
        self.assertIsNone(snapshot["release_retry_at"])
        self.assertEqual(self.lease.release_calls, [])

    async def test_periodic_probe_non_dict_is_fail_closed(self):
        mode = {"value": "ok"}

        async def probe():
            if mode["value"] == "bad":
                return "not-a-dict"
            return {
                "lifecycle_owner": "paddleocr-controller",
                "lease_management": False,
                "container_management": False,
            }

        service = self.make_service(probe=probe)
        await service.startup_reconcile()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "hold", "start")

        mode["value"] = "bad"
        self.clock.advance(31.0)
        await service.tick(self.clock.now)
        self.assertEqual(service.snapshot()["state"], "owner_mismatch")
        self.assertEqual(self.engines.stop_calls, [])
        self.assertEqual(self.lease.release_calls, [])

    async def test_release_verifies_owner_before_stopping_engines(self):
        mode = {"value": "ok"}

        async def probe():
            if mode["value"] == "mismatch":
                return {
                    "lifecycle_owner": "aster",
                    "lease_management": True,
                    "container_management": True,
                }
            return {
                "lifecycle_owner": "paddleocr-controller",
                "lease_management": False,
                "container_management": False,
            }

        service = self.make_service(probe=probe)
        await service.startup_reconcile()
        await service.ensure("vl", "r1", 30)
        self.engines.stop_calls.clear()
        self.lease.release_calls.clear()

        mode["value"] = "mismatch"
        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        self.assertEqual(self.engines.stop_calls, [])
        self.assertEqual(self.lease.release_calls, [])
        self.assertEqual(snapshot["state"], "owner_mismatch")
        self.assertIsNone(snapshot["release_retry_at"])
        operation = service.operation_status(operation_id)
        self.assertEqual(operation["status"], "failed")
        self.assertEqual(operation["error"], "owner_mismatch")

    async def test_release_midway_mismatch_does_not_release_or_retry(self):
        results = ["ok", "ok", "mismatch"]

        async def probe():
            value = results.pop(0) if results else "ok"
            if value == "mismatch":
                return {
                    "lifecycle_owner": "aster",
                    "lease_management": True,
                    "container_management": True,
                }
            return {
                "lifecycle_owner": "paddleocr-controller",
                "lease_management": False,
                "container_management": False,
            }

        service = self.make_service(probe=probe)
        await service.startup_reconcile()
        await service.ensure("vl", "r1", 30)
        self.engines.stop_calls.clear()
        self.lease.release_calls.clear()

        operation_id = service.request_release()
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        # 停止前复核通过、停止后 release 前复核失配：不再 release/retry。
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(self.lease.release_calls, [])
        self.assertEqual(snapshot["state"], "owner_mismatch")
        self.assertIsNone(snapshot["release_retry_at"])
        operation = service.operation_status(operation_id)
        self.assertEqual(operation["status"], "failed")
        self.assertEqual(operation["error"], "owner_mismatch")


class DrainRaceTest(EngineRuntimeTestBase):
    async def test_ensure_during_draining_fails_fast_without_new_waiter(self):
        from controller.service import ReleaseInProgressError

        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        operation_id = service.request_release()
        self.assertEqual(service.snapshot()["state"], "draining")

        with self.assertRaises(ReleaseInProgressError):
            await service.ensure("v6", "r2", 30)
        self.assertEqual(service.snapshot()["ensure_waiters"], 0)

        await service.wait_operation(operation_id)
        self.assertEqual(service.snapshot()["state"], "idle")

    async def test_cancelled_ensure_waiting_for_stopping_release_exits(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.stop_gate = asyncio.Event()
        operation_id = service.request_release()
        await self.settle()
        self.assertEqual(service.snapshot()["state"], "stopping")

        waiter = asyncio.create_task(service.ensure("vl", "r2", 30))
        await self.settle()
        self.assertEqual(service.snapshot()["ensure_waiters"], 1)

        waiter.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await waiter
        self.assertEqual(service.snapshot()["ensure_waiters"], 0)

        self.engines.stop_gate.set()
        await service.wait_operation(operation_id)
        self.assertEqual(service.snapshot()["state"], "idle")


class StopRetryConcurrencyTest(EngineRuntimeTestBase):
    async def test_stop_retry_skips_engine_being_ensured(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        service.touch("vl", "req-1", "start")
        service.touch("vl", "req-1", "end")
        await self.settle()

        self.engines.stop_queue = [
            EngineStopError({"vl": RuntimeError("stop failed")})
        ]
        await self.trigger_idle_deadline()
        self.assertEqual(service.snapshot()["engines"]["vl"]["state"], "degraded")
        self.assertEqual(self.engines.stop_calls, ["vl"])

        # 失败 stop 未更新容器状态；置为 exited 以确保 ensure 走真实 start。
        for container in self.engines.containers["vl"]:
            self.agent.states[container] = "exited"
        # ensure 正在加载时 stop retry 到期：不得强制 stop 新引擎。
        self.engines.start_gate = asyncio.Event()
        waiter = asyncio.create_task(service.ensure("vl", "r2", 30))
        await self.settle()
        self.assertGreaterEqual(service.snapshot()["ensure_waiters"], 1)

        self.clock.advance(5.0)
        await service.tick(self.clock.now)
        self.assertEqual(self.engines.stop_calls, ["vl"])

        self.engines.start_gate.set()
        snapshot = await waiter
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])

        # 加载完成后 stop retry 已清除；未到新的 5 秒空闲 deadline 前不得 stop。
        self.clock.advance(0.5)
        await service.tick(self.clock.now)
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertTrue(service.snapshot()["engines"]["vl"]["loaded"])

    async def test_force_release_cancels_and_awaits_load_in_progress(self):
        service = self.make_service()
        await service.ensure("vl", "r1", 30)
        self.engines.start_gate = asyncio.Event()
        self.engines.start_gate_before_state = False
        waiter = asyncio.create_task(service.ensure("v6", "r2", 30))
        await self.settle()
        self.assertIn("v6", self.engines.start_calls)
        self.assertTrue(service._engine("v6").load_task is not None)

        operation_id = service.request_release(force=True)
        with self.assertRaises(ReleaseInProgressError):
            await waiter
        await service.wait_operation(operation_id)

        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "idle")
        self.assertIsNone(snapshot["lease"])
        self.assertIn("v6", self.engines.stop_calls)
        self.assertIsNone(service._engine("v6").load_task)
        self.assertFalse(snapshot["engines"]["v6"]["loaded"])


class StartupTransientTest(EngineRuntimeTestBase):
    async def test_startup_docker_ps_failure_backs_off_then_recovers(self):
        self.agent.error = RuntimeError("docker.ps down")
        service = self.make_service()

        snapshot = await service.startup_reconcile()
        self.assertFalse(service._startup_done)
        self.assertNotEqual(snapshot["state"], "error")
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertTrue(snapshot["startup_pending"])
        # owner 在失败前已验证：startup_incomplete 允许 watchdog fail-safe。
        self.assertTrue(snapshot["owner_verified"])
        self.assertEqual(snapshot["last_error"], "reconcile_failed")
        self.assertIsNotNone(snapshot["startup_retry_at"])

        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "startup_incomplete")

        self.agent.error = None
        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        self.assertTrue(service._startup_done)
        self.assertEqual(service.snapshot()["state"], "idle")

        snapshot = await service.ensure("vl", "r2", 30)
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])


class StoredLeaseRenewFailureTest(EngineRuntimeTestBase):
    def _save_stored_lease(self) -> StateStore:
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
        return store

    async def test_transient_renew_failure_keeps_startup_pending_without_stop(self):
        store = self._save_stored_lease()
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [
            LeaseError("temporary transport", status=500),
            LeaseError("temporary transport 2", status=500),
        ]
        service = self.make_service(state_store=store)

        snapshot = await service.startup_reconcile()
        self.assertFalse(service._startup_done)
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertTrue(snapshot["startup_pending"])
        self.assertEqual(
            snapshot["last_error"], "stored_lease_renew_failed"
        )
        self.assertIsNotNone(snapshot["startup_retry_at"])
        self.assertIsNone(snapshot["lease"])
        # 暂时失败不得 stop 未持租约引擎，也不得完成 startup。
        self.assertEqual(self.engines.stop_calls, [])
        self.assertEqual(self.engines.start_calls, [])

        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "startup_incomplete")
        self.assertFalse(service._startup_done)

        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertEqual(snapshot["state"], "ready")
        self.assertIsNotNone(snapshot["lease"])
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertEqual(self.engines.stop_calls, [])

    async def test_explicit_lost_runs_controlled_cleanup_not_healthy_unleased(self):
        store = self._save_stored_lease()
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [LeaseError("lease lost", status=404)]
        service = self.make_service(state_store=store)

        snapshot = await service.startup_reconcile()
        self.assertFalse(service._startup_done)
        self.assertIsNone(snapshot["lease"])
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertTrue(snapshot["startup_pending"])
        self.assertEqual(snapshot["last_error"], "lease_lost")
        # 显式 lost 走受控清理：停止受管引擎，绝不 release。
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(self.lease.release_calls, [])
        self.assertEqual(self.agent.states["vl-a"], "exited")

        with self.assertRaises(ServiceError) as ctx:
            service.request_release()
        self.assertEqual(ctx.exception.code, "startup_incomplete")

        await self.tick_at(self.clock.now + timedelta(seconds=1))
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertEqual(snapshot["state"], "idle")


    async def test_takeover_probe_failure_persist_keeps_stored_lease_and_retries_renew(
        self,
    ):
        store = self._save_stored_lease()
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
        probe_calls = {"count": 0}

        async def probe():
            probe_calls["count"] += 1
            if probe_calls["count"] == 1:
                raise RuntimeError("5562 probe down")
            return {
                "lifecycle_owner": "paddleocr-controller",
                "lease_management": False,
                "container_management": False,
            }

        service = self.make_service(state_store=store, probe=probe)

        # 探针在 state_store.load 之前失败：persist 不得抹掉 stored lease。
        with self.assertRaises(TakeoverPendingError):
            await service.startup_reconcile()
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "takeover_pending")
        self.assertFalse(snapshot["owner_verified"])
        self.assertEqual(self.engines.stop_calls, [])
        persisted = store.load()
        self.assertEqual(persisted.get("lease_id"), "lease-stored")
        self.assertEqual(persisted.get("epoch"), 7)

        # 下一轮续租 stored lease 并恢复 ready；绝不按 unleased stop 引擎。
        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertTrue(snapshot["owner_verified"])
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["lease"]["lease_id"], "lease-stored")
        self.assertEqual(self.lease.renew_calls[0].lease_id, "lease-stored")
        self.assertEqual(self.engines.stop_calls, [])

    async def test_touch_end_while_startup_pending_keeps_stored_lease(self):
        store = self._save_stored_lease()
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [LeaseError("temporary transport", status=500)]
        service = self.make_service(state_store=store)

        snapshot = await service.startup_reconcile()
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertTrue(snapshot["owner_verified"])
        self.assertEqual(store.load().get("lease_id"), "lease-stored")

        # 重启前请求的迟到 end 在 pending 期间不得抹掉 stored lease。
        result = service.touch("vl", "late-request", "end")
        self.assertEqual(result["state"], "startup_incomplete")
        persisted = store.load()
        self.assertEqual(persisted.get("lease_id"), "lease-stored")
        self.assertEqual(persisted.get("epoch"), 7)

        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertEqual(snapshot["lease"]["lease_id"], "lease-stored")
        self.assertEqual(self.lease.renew_calls[-1].lease_id, "lease-stored")
        self.assertEqual(self.engines.stop_calls, [])

    async def test_owner_fields_mismatch_keeps_stored_lease_on_disk(self):
        store = self._save_stored_lease()

        async def probe():
            return {
                "lifecycle_owner": "aster",
                "lease_management": True,
                "container_management": True,
            }

        service = self.make_service(state_store=store, probe=probe)
        with self.assertRaises(OwnerMismatchError):
            await service.startup_reconcile()
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "owner_mismatch")
        self.assertFalse(snapshot["owner_verified"])
        self.assertEqual(self.engines.stop_calls, [])
        self.assertEqual(store.load().get("lease_id"), "lease-stored")

    async def test_explicit_lost_clears_stored_lease_from_state_file(self):
        store = self._save_stored_lease()
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        self.lease.renew_queue = [LeaseError("lease lost", status=404)]
        service = self.make_service(state_store=store)

        snapshot = await service.startup_reconcile()
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertIsNone(snapshot["lease"])
        # owner 已验证，显式 lost 走受控清理。
        self.assertTrue(snapshot["owner_verified"])
        self.assertEqual(self.engines.stop_calls, ["vl"])
        persisted = store.load()
        self.assertNotIn("lease_id", persisted)
        self.assertNotIn("epoch", persisted)

        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertEqual(snapshot["state"], "idle")
        self.assertEqual(self.engines.stop_calls, ["vl"])
        self.assertEqual(len(self.lease.renew_calls), 1)

    async def test_unreadable_state_store_is_pending_without_stop_then_recovers(
        self,
    ):
        store = StateStore(self.tmp_path / "state.json")
        broken = b'{"lease_id": "lease-stored", '
        store.path.write_bytes(broken)
        self.agent.states = {"vl-a": "running", "vl-b": "running"}
        service = self.make_service(state_store=store)

        with self.assertRaises(TakeoverPendingError):
            await service.startup_reconcile()
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "takeover_pending")
        self.assertFalse(snapshot["owner_verified"])
        self.assertEqual(self.engines.stop_calls, [])
        # 读取失败不得被当作“无租约”，也不得覆盖原始状态文件。
        self.assertEqual(store.path.read_bytes(), broken)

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
        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertTrue(snapshot["owner_verified"])
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["lease"]["lease_id"], "lease-stored")
        self.assertEqual(self.engines.stop_calls, [])

    async def test_late_touch_end_does_not_overwrite_unreadable_state_file(self):
        store = StateStore(self.tmp_path / "state.json")
        broken = b'{"lease_id": "lease-stored", '
        store.path.write_bytes(broken)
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
        saved: list[dict] = []
        original_save = store.save

        def counting_save(mapping):
            saved.append(dict(mapping))
            return original_save(mapping)

        store.save = counting_save  # type: ignore[method-assign]
        service = self.make_service(state_store=store)

        with self.assertRaises(TakeoverPendingError):
            await service.startup_reconcile()
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "takeover_pending")
        self.assertFalse(snapshot["owner_verified"])
        self.assertEqual(store.path.read_bytes(), broken)
        self.assertEqual(saved, [])

        # 重启前请求的迟到 end 在 takeover_pending 下幂等放行；原文件仍
        # 不可读，_persist_state 必须直接返回，绝不调用 save 覆盖字节。
        result = service.touch("vl", "late-request", "end")
        self.assertEqual(result["state"], "takeover_pending")
        self.assertEqual(store.path.read_bytes(), broken)
        self.assertEqual(saved, [])
        self.assertEqual(self.engines.stop_calls, [])

        # 修复状态文件后重读、续租成功并接管，不按 unleased stop 引擎。
        original_save(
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
        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertTrue(snapshot["owner_verified"])
        self.assertEqual(snapshot["state"], "ready")
        self.assertEqual(snapshot["lease"]["lease_id"], "lease-stored")
        self.assertEqual(self.lease.renew_calls[-1].lease_id, "lease-stored")
        self.assertEqual(self.engines.stop_calls, [])

    async def test_takeover_pending_blocks_ensure_touch_and_release(self):
        async def probe():
            raise RuntimeError("5562 probe down")

        service = self.make_service(probe=probe)
        with self.assertRaises(TakeoverPendingError):
            await service.startup_reconcile()
        snapshot = service.snapshot()
        self.assertEqual(snapshot["state"], "takeover_pending")
        self.assertTrue(snapshot["startup_pending"])
        self.assertFalse(snapshot["owner_verified"])

        with self.assertRaises(TakeoverPendingError):
            await service.ensure("vl", "r1", 30)
        with self.assertRaises(TakeoverPendingError):
            service.touch("vl", "r1", "start")
        with self.assertRaises(TakeoverPendingError):
            service.request_release()

        self.assertEqual(self.engines.stop_calls, [])
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(self.lease.acquire_calls, [])


class AdoptedLeaseRecoveryTest(EngineRuntimeTestBase):
    async def test_adopted_lease_docker_ps_failure_backs_off_then_recovers(self):
        store = StateStore(self.tmp_path / "state.json")
        store.save(
            {
                "lease_id": "lease-adopted",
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
                lease_id="lease-adopted",
                epoch=7,
                server_id="srv-71",
                gpus=[0],
                workers=1,
                expires_at=self.clock.timestamp() + 3600,
            )
        ]
        self.agent.error = RuntimeError("docker.ps down")
        service = self.make_service(state_store=store)

        snapshot = await service.startup_reconcile()
        self.assertFalse(service._startup_done)
        self.assertNotEqual(snapshot["state"], "error")
        self.assertEqual(snapshot["state"], "startup_incomplete")
        self.assertTrue(snapshot["startup_pending"])
        # owner 在失败前已验证：startup_incomplete 允许 watchdog fail-safe。
        self.assertTrue(snapshot["owner_verified"])
        self.assertEqual(snapshot["last_error"], "reconcile_failed")
        self.assertIsNotNone(snapshot["startup_retry_at"])
        self.assertIsNotNone(snapshot["lease"])

        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("vl", "r1", 30)
        self.assertEqual(ctx.exception.code, "startup_incomplete")

        self.agent.error = None
        self.clock.advance(2.0)
        await service.tick(self.clock.now)
        snapshot = service.snapshot()
        self.assertTrue(service._startup_done)
        self.assertEqual(snapshot["state"], "ready")
        self.assertTrue(snapshot["engines"]["vl"]["loaded"])
        self.assertIsNone(snapshot["startup_retry_at"])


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
