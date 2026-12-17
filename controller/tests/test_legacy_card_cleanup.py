"""71 legacy 控制器租约后清卡测试。"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path

from controller.__main__ import ConfigError, build_runtime
from controller.card_cleanup import CardCleaner, CardCleanupError
from controller.lease import LeaseConflict, LeaseError
from controller.service import (
    ControllerService,
    LeaseWaitTimeoutError,
    OwnerMismatchError,
    ServiceError,
)
from controller.tests.test_service import (
    FakeLeaseClient,
    ServiceTestBase,
    make_lease,
    make_settings,
)


class FakeCleaner:
    def __init__(
        self,
        *,
        error=None,
        errors=None,
        on_call=None,
        block_event=None,
    ) -> None:
        self.error = error
        self.errors = list(errors or [])
        self.on_call = on_call
        self.block_event = block_event
        self.calls: list[dict] = []
        self.entered = asyncio.Event()

    async def prepare(
        self, gpu, agent, threshold, *, wait_s=None
    ) -> None:
        self.calls.append(
            {
                "gpu": gpu,
                "agent": agent,
                "threshold": threshold,
                "wait_s": wait_s,
            }
        )
        if self.block_event is not None:
            self.entered.set()
            await self.block_event.wait()
        if self.on_call is not None:
            self.on_call()
        if self.errors:
            item = self.errors.pop(0)
            if isinstance(item, BaseException):
                raise item
        if self.error is not None:
            raise self.error


class LegacyCleanupTest(ServiceTestBase):
    async def test_cleanup_success_before_adopt_and_no_repeat_for_second_engine(
        self,
    ):
        cleaner = FakeCleaner()
        service = self.make_service(card_cleaner=cleaner)

        result = await service.ensure("vl", "r1", 30)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(len(cleaner.calls), 1)
        call = cleaner.calls[0]
        self.assertEqual(call["gpu"], 0)
        self.assertIs(call["agent"], self.agent)
        self.assertEqual(call["threshold"], 1024)
        self.assertEqual(call["wait_s"], 30.0)
        self.assertEqual(self.engines.start_calls, ["vl"])
        snap = service.snapshot()
        self.assertEqual(snap["lease"]["lease_id"], "lease-1")
        self.assertIsNone(snap["last_error"])

        # 同一域租约下的第二个引擎不重复清卡。
        await service.ensure("v6", "r2", 30)
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(self.engines.start_calls, ["vl", "v6"])

    async def test_release_then_reacquire_cleans_again(self):
        cleaner = FakeCleaner()
        service = self.make_service(card_cleaner=cleaner)

        await service.ensure("vl", "r1", 30)
        self.assertEqual(len(cleaner.calls), 1)
        operation_id = service.request_release(force=True)
        await service.wait_operation(operation_id)
        self.assertIsNone(service.snapshot()["lease"])

        await service.ensure("v6", "r2", 30)

        self.assertEqual(len(cleaner.calls), 2)
        self.assertEqual(len(self.lease.acquire_calls), 2)
        self.assertIn("v6", self.engines.start_calls)

    async def test_both_engine_cleans_once_for_shared_lease(self):
        cleaner = FakeCleaner()
        service = self.make_service(card_cleaner=cleaner)

        result = await service.ensure("both", "r1", 30)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(self.engines.start_calls, ["vl", "v6"])

    async def test_cleanup_busy_releases_and_retries_without_poisoning(
        self,
    ):
        cleaner = FakeCleaner(
            errors=[CardCleanupError("card_cleanup_busy")]
        )
        service = self.make_service(card_cleaner=cleaner)

        result = await service.ensure("vl", "r1", 30)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(len(self.lease.acquire_calls), 2)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(len(cleaner.calls), 2)
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertIsNone(service.snapshot()["last_error"])

    async def test_cleanup_timeout_records_code_without_start_or_loading(self):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_timeout")
        )
        service = self.make_service(card_cleaner=cleaner)

        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 1)

        self.assertEqual(self.engines.start_calls, [])
        self.assertGreaterEqual(len(self.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["lease"])
        self.assertEqual(snap["last_error"], "card_cleanup_timeout")
        self.assertNotIn(snap["state"], ("loading", "error"))

    async def test_cleanup_release_404_409_conflict_treated_released(self):
        for error in (
            LeaseConflict("gone", status=409, detail="gone"),
            LeaseError("gone", status=404, detail="gone"),
            LeaseError("gone", status=409, detail="gone"),
        ):
            with self.subTest(error=repr(error)):
                cleaner = FakeCleaner(
                    errors=[CardCleanupError("card_cleanup_busy")]
                )
                self.lease = type(self.lease)(self.clock)
                self.engines = type(self.engines)(
                    self.clock, self.agent
                )
                self.lease.release_queue = [error]
                service = self.make_service(card_cleaner=cleaner)

                result = await service.ensure("vl", "r1", 30)

                self.assertEqual(result["state"], "ready")
                self.assertEqual(len(self.lease.release_calls), 1)
                self.assertEqual(len(self.lease.acquire_calls), 2)
                self.assertEqual(self.engines.start_calls, ["vl"])
                self.assertIsNone(service.snapshot()["last_error"])

    async def test_cleanup_release_real_failure_enters_error_fail_closed(
        self,
    ):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        self.lease.release_queue = [RuntimeError("release failed")]
        service = self.make_service(card_cleaner=cleaner)

        with self.assertRaises(ServiceError) as ctx:
            await service.ensure("vl", "r1", 5)

        self.assertEqual(ctx.exception.code, "controller_error")
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(len(self.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertEqual(snap["state"], "error")
        self.assertIsNotNone(snap["lease"])
        self.assertEqual(snap["lease"]["lease_id"], "lease-1")
        self.assertIn("card_cleanup_busy", snap["last_error"])
        self.assertIn("release_failed", snap["last_error"])
        with self.assertRaises(ServiceError):
            await service.ensure("vl", "r2", 5)

    async def test_expired_lease_before_cleanup_is_discarded(self):
        expired = make_lease(
            self.clock, lease_id="expired", expires_in=0
        )
        self.lease.acquire_queue = [expired]
        cleaner = FakeCleaner()
        service = self.make_service(card_cleaner=cleaner)

        result = await service.ensure("vl", "r1", 30)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(len(self.lease.acquire_calls), 2)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(
            self.lease.release_calls[0].lease_id, "expired"
        )
        self.assertEqual(self.engines.start_calls, ["vl"])

    async def test_lease_expiring_during_cleanup_not_adopted(self):
        lease = make_lease(
            self.clock, lease_id="short", expires_in=10
        )
        self.lease.acquire_queue = [lease]
        cleaner = FakeCleaner(
            on_call=lambda: self.clock.advance(11)
        )
        service = self.make_service(card_cleaner=cleaner)

        result = await service.ensure("vl", "r1", 120)

        self.assertEqual(result["state"], "ready")
        self.assertEqual(len(cleaner.calls), 2)
        self.assertEqual(len(self.lease.acquire_calls), 2)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(
            self.lease.release_calls[0].lease_id, "short"
        )
        self.assertEqual(self.engines.start_calls, ["vl"])
        self.assertEqual(
            service.snapshot()["lease"]["lease_id"], "lease-1"
        )

    async def test_late_acquire_after_timeout_no_cleaner_or_adopt(self):
        self.lease.acquire_gate = asyncio.Event()
        cleaner = FakeCleaner()
        service = self.make_service(card_cleaner=cleaner)

        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 1)
        acquire_task = service._acquire_task
        self.lease.acquire_gate.set()
        await asyncio.wait_for(acquire_task, 2)

        self.assertEqual(cleaner.calls, [])
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(len(self.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["lease"])
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["last_error"], "card_cleanup_cancelled")

    async def test_cleanup_success_after_timeout_releases_without_adopt(self):
        block = asyncio.Event()
        cleaner = FakeCleaner(block_event=block)
        service = self.make_service(card_cleaner=cleaner)

        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 1)
        self.assertEqual(len(cleaner.calls), 1)
        acquire_task = service._acquire_task
        block.set()
        await asyncio.wait_for(acquire_task, 2)

        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(len(self.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["lease"])
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["last_error"], "card_cleanup_cancelled")

    async def test_acquire_error_backoff_stops_when_no_waiters(self):
        class FailThenBlockLease(FakeLeaseClient):
            def __init__(self, clock):
                super().__init__(clock)
                self.first = True

            async def acquire(self, wait_s: int):
                self.acquire_calls.append(wait_s)
                if self.first:
                    self.first = False
                    raise LeaseError("temporary network error")
                await asyncio.Event().wait()

        lease = FailThenBlockLease(self.clock)
        cleaner = FakeCleaner()
        service = self.make_service(
            lease=lease, card_cleaner=cleaner
        )

        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 1)
        acquire_task = service._acquire_task
        await asyncio.wait_for(
            asyncio.gather(acquire_task, return_exceptions=True), 2
        )

        self.assertEqual(len(lease.acquire_calls), 1)
        self.assertEqual(cleaner.calls, [])
        self.assertEqual(lease.release_calls, [])
        self.assertEqual(self.engines.start_calls, [])
        self.assertTrue(acquire_task.done())
        snap = service.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertIsNone(snap["lease"])

    async def test_release_error_retry_preserves_error_until_release_succeeds(
        self,
    ):
        cleaner = FakeCleaner(
            errors=[CardCleanupError("card_cleanup_busy")]
        )
        self.lease.release_queue = [RuntimeError("release failed 1")]
        service = self.make_service(card_cleaner=cleaner)

        with self.assertRaises(ServiceError):
            await service.ensure("vl", "r1", 5)

        snap = service.snapshot()
        original_error = snap["last_error"]
        self.assertEqual(snap["state"], "error")
        self.assertEqual(snap["lease"]["lease_id"], "lease-1")
        self.assertIn("card_cleanup_busy", original_error)
        self.assertIn("release_failed", original_error)
        self.assertEqual(self.engines.start_calls, [])

        # error 状态下再次 release 失败：必须仍保持 error 且保留 lease。
        self.lease.release_queue = [RuntimeError("release failed 2")]
        operation_id = service.request_release(force=True)
        await service.wait_operation(operation_id)

        snap = service.snapshot()
        self.assertEqual(snap["state"], "error")
        self.assertEqual(snap["lease"]["lease_id"], "lease-1")
        self.assertEqual(snap["last_error"], original_error)
        self.assertIsNone(snap["release_retry_at"])
        self.assertEqual(self.engines.start_calls, [])
        with self.assertRaises(ServiceError):
            await service.ensure("vl", "r2", 5)
        self.assertEqual(self.engines.start_calls, [])

        # release 成功后恢复 idle，重新 ensure 会重新清卡并加载。
        operation_id = service.request_release(force=True)
        await service.wait_operation(operation_id)
        snap = service.snapshot()
        self.assertEqual(snap["state"], "idle")
        self.assertIsNone(snap["lease"])

        await service.ensure("vl", "r3", 30)
        self.assertEqual(len(cleaner.calls), 2)
        self.assertEqual(self.lease.acquire_calls, [600, 600])
        self.assertEqual(self.engines.start_calls, ["vl"])

    async def test_cleanup_cancel_preserves_owner_mismatch(self):
        cleaner = FakeCleaner(block_event=asyncio.Event())
        service = self.make_service(card_cleaner=cleaner)
        ensure_task = asyncio.create_task(
            service.ensure("vl", "r1", 600)
        )
        await asyncio.wait_for(cleaner.entered.wait(), 2)
        service._enter_owner_mismatch("owner_mismatch")
        acquire_task = service._acquire_task
        self.assertIsNotNone(acquire_task)
        acquire_task.cancel()
        await asyncio.gather(acquire_task, return_exceptions=True)

        with self.assertRaises(OwnerMismatchError):
            await asyncio.wait_for(ensure_task, 2)
        snap = service.snapshot()
        self.assertEqual(snap["state"], "owner_mismatch")
        self.assertEqual(snap["last_error"], "owner_mismatch")
        self.assertIsNone(snap["lease"])
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(self.engines.start_calls, [])

    async def test_shutdown_during_cleanup_preserves_owner_mismatch(self):
        cleaner = FakeCleaner(block_event=asyncio.Event())
        service = self.make_service(card_cleaner=cleaner)
        ensure_task = asyncio.create_task(
            service.ensure("vl", "r1", 600)
        )
        await asyncio.wait_for(cleaner.entered.wait(), 2)
        service._enter_owner_mismatch("owner_mismatch")
        snap = await service.shutdown()

        self.assertEqual(snap["state"], "owner_mismatch")
        self.assertEqual(snap["last_error"], "owner_mismatch")
        self.assertIsNone(snap["lease"])
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertEqual(self.engines.start_calls, [])
        with self.assertRaises(OwnerMismatchError):
            await asyncio.wait_for(ensure_task, 2)

    async def test_cleanup_failure_stops_retry_when_no_waiters(self):
        block = asyncio.Event()
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy"),
            block_event=block,
        )
        service = self.make_service(card_cleaner=cleaner)

        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 1)
        self.assertEqual(service.snapshot()["ensure_waiters"], 0)
        acquire_task = service._acquire_task
        self.assertIsNotNone(acquire_task)
        block.set()
        await asyncio.wait_for(
            asyncio.gather(acquire_task, return_exceptions=True), 2
        )

        self.assertEqual(len(self.lease.acquire_calls), 1)
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertTrue(acquire_task.done())
        snap = service.snapshot()
        self.assertIsNone(snap["lease"])
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["last_error"], "card_cleanup_busy")
        self.assertEqual(self.engines.start_calls, [])

    async def test_secret_cleanup_code_not_exposed_in_snapshot(self):
        secret = "sk-secret-token-0123456789"
        cleaner = FakeCleaner(error=CardCleanupError(secret))
        service = self.make_service(card_cleaner=cleaner)

        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 1)
        await self.yield_loop()

        snap = service.snapshot()
        self.assertEqual(snap["last_error"], "card_cleanup_failed")
        self.assertNotIn(secret, json.dumps(snap))
        self.assertEqual(self.engines.start_calls, [])

    async def test_default_cleaner_occupied_gpu_fails_closed(self):
        class OccupiedAgent(type(self.agent)):
            def __init__(self, clock):
                super().__init__(clock=clock)

            async def gpu_used_mb(self, gpu_index):
                return 2048

        agent = OccupiedAgent(self.clock)
        service = self.make_service(
            agent=agent,
            card_cleaner=CardCleaner("", None),
        )

        with self.assertRaises(LeaseWaitTimeoutError):
            await service.ensure("vl", "r1", 1)
        await self.yield_loop()

        self.assertEqual(self.engines.start_calls, [])
        self.assertGreaterEqual(len(self.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["lease"])
        self.assertEqual(
            snap["last_error"], "card_occupied_no_cleaner"
        )
        self.assertNotIn(snap["state"], ("loading", "error"))

    async def test_wait_for_fallback_uses_cleanup_wait_limit(self):
        class SlowCleaner:
            def __init__(self):
                self.wait_values = []

            async def prepare(
                self, gpu, agent, threshold, *, wait_s=None
            ):
                self.wait_values.append(wait_s)
                await asyncio.sleep(2)

        cleaner = SlowCleaner()
        settings = make_settings(card_cleanup_wait_s=0.05)
        service = self.make_service(
            settings=settings, card_cleaner=cleaner
        )
        lease = make_lease(self.clock, expires_in=3600)

        loop = asyncio.get_running_loop()
        started = loop.time()
        code = await service._prepare_cleanup_after_acquire(lease)
        elapsed = loop.time() - started

        self.assertEqual(code, "card_cleanup_timeout")
        self.assertLess(elapsed, 0.5)
        self.assertEqual(cleaner.wait_values, [0.05])

    async def test_cleanup_cancellation_releases_lease_without_start(self):
        cleaner = FakeCleaner(block_event=asyncio.Event())
        service = self.make_service(card_cleaner=cleaner)
        ensure_task = asyncio.create_task(
            service.ensure("vl", "r1", 30)
        )
        await asyncio.wait_for(cleaner.entered.wait(), 2)
        acquire_task = service._acquire_task
        self.assertIsNotNone(acquire_task)
        ensure_task.cancel()
        await asyncio.gather(ensure_task, return_exceptions=True)
        acquire_task.cancel()
        await asyncio.gather(acquire_task, return_exceptions=True)

        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(len(self.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["lease"])
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["last_error"], "card_cleanup_cancelled")
        self.assertTrue(acquire_task.done())

    async def test_close_during_cleanup_releases_lease_without_start(self):
        cleaner = FakeCleaner(block_event=asyncio.Event())
        service = self.make_service(card_cleaner=cleaner)
        ensure_task = asyncio.create_task(
            service.ensure("vl", "r1", 600)
        )
        await asyncio.wait_for(cleaner.entered.wait(), 2)
        acquire_task = service._acquire_task
        await service.aclose()

        with self.assertRaises(ServiceError) as ctx:
            await asyncio.wait_for(ensure_task, 2)
        self.assertEqual(ctx.exception.code, "closing")
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(len(self.lease.acquire_calls), 1)
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(len(self.lease.release_calls), 1)
        snap = service.snapshot()
        self.assertIsNone(snap["lease"])
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["last_error"], "card_cleanup_cancelled")
        self.assertTrue(acquire_task.done())

    async def test_shutdown_during_cleanup_with_live_ensure_no_restart(self):
        cleaner = FakeCleaner(block_event=asyncio.Event())
        service = self.make_service(card_cleaner=cleaner)
        ensure_task = asyncio.create_task(
            service.ensure("vl", "r1", 600)
        )
        await asyncio.wait_for(cleaner.entered.wait(), 2)
        acquire_task = service._acquire_task
        snap = await service.shutdown()

        self.assertIsNone(snap["lease"])
        self.assertEqual(snap["state"], "idle")
        self.assertEqual(snap["last_error"], "card_cleanup_cancelled")
        with self.assertRaises(ServiceError) as ctx:
            await asyncio.wait_for(ensure_task, 2)
        self.assertEqual(ctx.exception.code, "closing")
        self.assertEqual(self.engines.start_calls, [])
        self.assertEqual(len(self.lease.acquire_calls), 1)
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(len(self.lease.release_calls), 1)
        self.assertTrue(acquire_task.done())


class LegacyBuildRuntimeCleanerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.center_token = self._write_secret("center.token")
        self.agent_token = self._write_secret("agent.token")

    def _write_secret(self, name: str) -> Path:
        path = self.tmp / name
        path.write_text("secret-token\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def _settings(self, **overrides):
        return make_settings(
            multicard=False,
            card_specs_file=None,
            **overrides,
        )

    def _env(self, **overrides):
        env = {
            "PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443",
            "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            "PADDLEOCR_CTRL_CENTER_TOKEN_FILE": str(self.center_token),
            "PADDLEOCR_CTRL_AGENT_TOKEN_FILE": str(self.agent_token),
            "PADDLEOCR_CTRL_STATE_FILE": str(self.tmp / "state.json"),
            "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                self.tmp / "recovery.lock"
            ),
            "PADDLEOCR_CTRL_TAKEOVER_OK_FILE": str(
                self.tmp / "takeover.ok"
            ),
        }
        env.update(overrides)
        return env

    def test_legacy_runtime_without_url_injects_empty_cleaner(self):
        async def scenario():
            runtime = build_runtime(self._settings(), self._env())
            try:
                self.assertIsInstance(
                    runtime.service, ControllerService
                )
                cleaner = runtime.service._card_cleaner
                self.assertIsInstance(cleaner, CardCleaner)
                self.assertEqual(cleaner._url, "")
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

    def test_legacy_runtime_with_url_injects_configured_cleaner(self):
        imagehub_token = self._write_secret("imagehub.token")
        url = "https://127.0.0.1:5569/api/internal/image/release"

        async def scenario():
            runtime = build_runtime(
                self._settings(),
                self._env(
                    PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                    PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(
                        imagehub_token
                    ),
                ),
            )
            try:
                cleaner = runtime.service._card_cleaner
                self.assertIsInstance(cleaner, CardCleaner)
                self.assertEqual(cleaner._url, url)
                self.assertEqual(cleaner._token, "secret-token")
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

    def test_legacy_runtime_cleanup_config_fails_closed(self):
        url = "https://127.0.0.1:5569/api/internal/image/release"
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(),
                self._env(
                    PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                    PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(
                        self.tmp / "missing.token"
                    ),
                ),
            )
        imagehub_token = self._write_secret("imagehub.token")
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(),
                self._env(
                    PADDLEOCR_CTRL_CARD_CLEANUP_URL=url,
                    PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE=str(
                        imagehub_token
                    ),
                    PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE=str(
                        self.tmp / "missing-ca.pem"
                    ),
                ),
            )


if __name__ == "__main__":
    unittest.main()
