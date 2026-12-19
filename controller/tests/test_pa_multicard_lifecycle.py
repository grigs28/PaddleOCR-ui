"""PA placement adopt 与整卡空闲退租生命周期测试。"""

from __future__ import annotations

import asyncio
import unittest
from dataclasses import replace

from controller.card_cleanup import CardCleanupError
from controller.lease import (
    LeaseConflict,
    LeaseError,
    LeaseInfo,
    LeaseProtocolError,
)
from controller.multicard import (
    CapacityWaitTimeoutError,
    PlacementConflictError,
    PlacementNotAdmittedError,
    PlacementRejectedError,
    PlacementTimeoutError,
    PlacementUnavailableError,
)
from controller.tests.test_multicard_service import (
    BlockingStopBackend,
    FakeBackend,
    FakeCleaner,
    FakeClock,
    FakeLeaseClient,
    ServiceHarness,
    make_settings,
)
from controller.center_config import placement_group_id


class AdoptLeaseClient(FakeLeaseClient):
    def __init__(self, clock: FakeClock, ttl_s: int = 3600) -> None:
        super().__init__(clock, ttl_s)
        self.adopt_calls: list[dict] = []
        self.adopt_error: Exception | None = None
        self.leases_by_gpu: dict[int, LeaseInfo] = {}

    async def adopt(self, payload: dict) -> LeaseInfo:
        self.adopt_calls.append(dict(payload))
        if self.adopt_error is not None:
            raise self.adopt_error
        gpu = payload["gpus"][0]
        lease = self.leases_by_gpu.get(gpu)
        if lease is None:
            self._next += 1
            lease = LeaseInfo(
                lease_id=f"adopt-{gpu}-{self._next}",
                epoch=7,
                server_id="server-70",
                gpus=[gpu],
                workers=1,
                expires_at=self.clock.now + self.ttl_s,
                group_id=payload["group_id"],
            )
            self.leases_by_gpu[gpu] = lease
        return lease


def make_adopt_harness(*, gpus=(0, 1), settings_kwargs=None, agent=None,
                       backend=None, cleaner=None, allowed=None):
    h = ServiceHarness(
        gpus=gpus,
        settings_kwargs=settings_kwargs,
        agent=agent,
        backend=backend,
        card_cleaner=cleaner,
        allowed=allowed,
    )
    lease = AdoptLeaseClient(h.clock, h.settings.lease_ttl_s)
    h.lease = lease
    h.service._lease_client = lease
    return h


def placement_for(gpu: int, engine: str, *, placement="plc_1",
                  request="req-1", attempt="att-1", workers=1, mem=0,
                  group_id=None, **extra) -> dict:
    payload = {
        "placement_id": placement,
        "request_id": request,
        "attempt_id": attempt,
        "domain": "PADDLEOCR",
        "model": engine,
        "group_id": group_id or placement_group_id([gpu]),
        "gpus": [gpu],
        "workers": workers,
        "mem_budget_mb": mem,
    }
    payload.update(extra)
    return payload


class PlacementAdoptTest(unittest.IsolatedAsyncioTestCase):
    async def test_adopt_new_card_cleans_once_starts_slot_and_releases(self):
        cleaner = FakeCleaner()
        h = make_adopt_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()

        reservation = await service.adopt_placement(
            placement_for(0, "vl")
        )

        self.assertEqual(len(h.lease.adopt_calls), 1)
        self.assertEqual(h.lease.acquire_calls, [])
        self.assertEqual(cleaner.calls, [(0, 1024)])
        self.assertEqual(h.backend.started, ["c0-vl-a", "c0-vl-b"])
        self.assertEqual(reservation.gpu, 0)
        self.assertEqual(reservation.engine, "vl")
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "held")
        self.assertIsNotNone(card["lease_id"])
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["vl"]["active"], 1)
        self.assertEqual(card["vl"]["placement_active"], 1)

        self.assertTrue(service.release_placement_selection(reservation))
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["active"], 0)
        self.assertEqual(card["vl"]["placement_active"], 0)

    async def test_vl_and_v6_share_same_lease_and_single_cleanup(self):
        cleaner = FakeCleaner()
        h = make_adopt_harness(
            gpus=(0,),
            cleaner=cleaner,
            settings_kwargs={"instance_capacity": 2},
        )
        service = await h.start()

        vl_res = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_vl", request="r1")
        )
        v6_res = await service.adopt_placement(
            placement_for(0, "v6", placement="plc_v6", request="r2")
        )

        self.assertEqual(len(h.lease.adopt_calls), 2)
        self.assertEqual(h.lease.acquire_calls, [])
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(
            h.backend.started, ["c0-vl-a", "c0-vl-b", "c0-v6"]
        )
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["v6"]["state"], "ready")
        self.assertEqual(vl_res.lease_id, v6_res.lease_id)
        self.assertEqual(card["vl"]["active"], 1)
        self.assertEqual(card["v6"]["active"], 1)
        self.assertEqual(len(service.snapshot()["leases"]), 1)

        service.release_placement_selection(vl_res)
        service.release_placement_selection(v6_res)

    async def test_sequential_v6_reuses_existing_lease_no_second_clean(self):
        cleaner = FakeCleaner()
        h = make_adopt_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)

        res2 = await service.adopt_placement(
            placement_for(0, "v6", placement="plc_2", request="r2")
        )
        self.assertEqual(res.lease_id, res2.lease_id)
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(len(h.lease.adopt_calls), 2)
        self.assertEqual(h.lease.acquire_calls, [])
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["v6"]["state"], "ready")
        self.assertEqual(card["v6"]["active"], 1)
        service.release_placement_selection(res2)

    async def test_concurrent_adopt_same_card_shares_cleanup(self):
        cleaner_started = asyncio.Event()
        cleaner_allow = asyncio.Event()

        class SlowCleaner(FakeCleaner):
            async def prepare(self, gpu, agent, threshold, *, wait_s=None):
                self.calls.append((gpu, threshold))
                self.waits.append(wait_s)
                cleaner_started.set()
                await cleaner_allow.wait()

        cleaner = SlowCleaner()
        h = make_adopt_harness(
            gpus=(0,),
            cleaner=cleaner,
            settings_kwargs={"instance_capacity": 2},
        )
        service = await h.start()

        t1 = asyncio.create_task(
            service.adopt_placement(
                placement_for(0, "vl", placement="plc_a", request="ra")
            )
        )
        await asyncio.wait_for(cleaner_started.wait(), 2)
        t2 = asyncio.create_task(
            service.adopt_placement(
                placement_for(0, "v6", placement="plc_b", request="rb")
            )
        )
        await asyncio.sleep(0.02)
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(len(h.lease.adopt_calls), 1)
        cleaner_allow.set()
        res1, res2 = await asyncio.wait_for(
            asyncio.gather(t1, t2), 3
        )
        self.assertEqual(len(cleaner.calls), 1)
        self.assertEqual(len(h.lease.adopt_calls), 2)
        self.assertEqual(res1.lease_id, res2.lease_id)
        service.release_placement_selection(res1)
        service.release_placement_selection(res2)

    async def test_adopt_cleanup_failure_releases_and_starts_nothing(self):
        for error, expected_code in (
            (CardCleanupError("card_cleanup_busy"), "card_cleanup_busy"),
            (RuntimeError("boom"), "card_cleanup_failed"),
        ):
            with self.subTest(error=error):
                cleaner = FakeCleaner(error=error)
                h = make_adopt_harness(gpus=(0,), cleaner=cleaner)
                service = await h.start()
                with self.assertRaises(PlacementUnavailableError) as raised:
                    await service.adopt_placement(placement_for(0, "vl"))
                self.assertEqual(raised.exception.code, expected_code)
                self.assertEqual(h.backend.started, [])
                self.assertEqual(len(h.lease.release_calls), 1)
                self.assertEqual(h.lease.acquire_calls, [])
                card = service.snapshot()["cards"][0]
                self.assertIsNone(card["lease_id"])
                self.assertEqual(card["lease_state"], "idle")
                self.assertIsNotNone(card["lease_error"])

    async def test_adopt_cleanup_failure_release_failure_enters_error(self):
        cleaner = FakeCleaner(error=CardCleanupError("card_cleanup_busy"))
        h = make_adopt_harness(gpus=(0,), cleaner=cleaner)
        service = await h.start()
        lease_id = None

        async def failing_release(lease):
            h.lease.release_calls.append(lease)
            raise LeaseError("down", status=503, detail="down")

        h.lease.release = failing_release
        with self.assertRaises(PlacementUnavailableError):
            await service.adopt_placement(placement_for(0, "vl"))
        snap = service.snapshot()
        card = snap["cards"][0]
        self.assertEqual(card["lease_state"], "error")
        self.assertIsNotNone(card["lease_id"])
        self.assertEqual(snap["state"], "degraded")
        self.assertEqual(h.backend.started, [])
        self.assertEqual(h.lease.acquire_calls, [])

    async def test_adopt_release_404_409_treated_as_released_on_cleanup_fail(self):
        for exc in (
            LeaseConflict("gone", status=409),
            LeaseError("gone", status=404),
            LeaseError("gone", status=409),
        ):
            with self.subTest(exc=exc):
                cleaner = FakeCleaner(
                    error=CardCleanupError("card_cleanup_busy")
                )
                h = make_adopt_harness(gpus=(0,), cleaner=cleaner)
                service = await h.start()

                async def release_gone(lease, exc=exc):
                    h.lease.release_calls.append(lease)
                    raise exc

                h.lease.release = release_gone
                with self.assertRaises(PlacementUnavailableError):
                    await service.adopt_placement(placement_for(0, "vl"))
                card = service.snapshot()["cards"][0]
                self.assertEqual(card["lease_state"], "idle")
                self.assertIsNone(card["lease_id"])

    async def test_adopt_center_rejections_map_to_not_admitted(self):
        cases = [
            (LeaseError("bad", status=400), 400, False),
            (LeaseConflict("conflict", status=409), 400, False),
            (LeaseError("gone", status=404), 400, False),
            (LeaseError("gone", status=410), 400, False),
            (LeaseError("down", status=503), 503, True),
            (LeaseError("limit", status=429), 429, True),
            (LeaseError("boom", status=500), 503, True),
        ]
        for exc, http_status, retryable in cases:
            with self.subTest(exc=exc):
                h = make_adopt_harness(gpus=(0,))
                service = await h.start()
                h.lease.adopt_error = exc
                with self.assertRaises(PlacementNotAdmittedError) as raised:
                    await service.adopt_placement(placement_for(0, "vl"))
                self.assertEqual(raised.exception.http_status, http_status)
                self.assertEqual(raised.exception.code, "not_admitted")
                self.assertIs(raised.exception.executed, False)
                self.assertIs(raised.exception.retryable, retryable)
                self.assertEqual(
                    raised.exception.placement_id, "plc_1"
                )
                self.assertEqual(h.lease.acquire_calls, [])
                self.assertEqual(h.backend.started, [])
                card = service.snapshot()["cards"][0]
                self.assertEqual(card["lease_state"], "idle")
                self.assertIsNone(card["lease_id"])

    async def test_adopt_network_uncertain_and_protocol_errors_not_not_admitted(self):
        # 网络超时/断连结果不确定：普通 503，不能 not_admitted。
        for exc in (
            LeaseError("timeout", status=None, detail="timeout"),
            LeaseError("transport", status=None, detail="transport"),
            RuntimeError("connection reset"),
        ):
            with self.subTest(exc=exc):
                h = make_adopt_harness(gpus=(0,))
                service = await h.start()
                h.lease.adopt_error = exc
                with self.assertRaises(PlacementUnavailableError) as raised:
                    await service.adopt_placement(placement_for(0, "vl"))
                self.assertNotIsInstance(
                    raised.exception, PlacementNotAdmittedError
                )
                self.assertEqual(raised.exception.http_status, 503)
                self.assertEqual(raised.exception.code, "adopt_unavailable")
                self.assertEqual(h.lease.acquire_calls, [])
                card = service.snapshot()["cards"][0]
                self.assertEqual(card["lease_state"], "idle")
                self.assertIsNone(card["lease_id"])

    async def test_adopt_protocol_error_releases_adopted_lease(self):
        h = make_adopt_harness(gpus=(0,))
        service = await h.start()
        lease = LeaseInfo(
            lease_id="adopted-bad-shape",
            epoch=4,
            server_id="server-70",
            gpus=[0],
            workers=1,
            expires_at=h.clock.now + 100,
            group_id=placement_group_id([0]),
        )
        exc = LeaseProtocolError(
            "bad shape", status=200, detail="adopt_invalid_response"
        )
        exc.lease_info = lease
        h.lease.adopt_error = exc
        with self.assertRaises(PlacementUnavailableError) as raised:
            await service.adopt_placement(placement_for(0, "vl"))
        self.assertNotIsInstance(raised.exception, PlacementNotAdmittedError)
        self.assertEqual(raised.exception.code, "adopt_invalid_response")
        self.assertEqual(raised.exception.http_status, 503)
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            ["adopted-bad-shape"],
        )
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "idle")
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_error"], "adopt_invalid_response")

    async def test_adopt_server_id_mismatch_releases_adopted_lease(self):
        h = make_adopt_harness(gpus=(0,))
        service = await h.start()
        h.lease.leases_by_gpu[0] = LeaseInfo(
            lease_id="adopted-wrong-server",
            epoch=5,
            server_id="other-server",
            gpus=[0],
            workers=1,
            expires_at=h.clock.now + 100,
            group_id=placement_group_id([0]),
        )
        with self.assertRaises(PlacementUnavailableError) as raised:
            await service.adopt_placement(placement_for(0, "vl"))
        self.assertNotIsInstance(raised.exception, PlacementNotAdmittedError)
        self.assertEqual(raised.exception.code, "adopt_invalid_response")
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            ["adopted-wrong-server"],
        )
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "idle")
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_error"], "adopt_invalid_response")

    async def test_adopt_rejects_invalid_placement_inputs(self):
        h = make_adopt_harness(gpus=(0,))
        service = await h.start()
        bad_inputs = [
            placement_for(0, "vl", model="bad"),
            placement_for(0, "vl", group_id="grp-wrong"),
            placement_for(0, "vl", gpus=[0, 1]),
            placement_for(0, "vl", gpus=[1]),
            placement_for(0, "vl", placement="bad"),
            placement_for(0, "vl", workers=0),
            placement_for(0, "vl", mem=-1),
            placement_for(0, "vl", domain="IMG"),
        ]
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(PlacementNotAdmittedError) as raised:
                    await service.adopt_placement(bad)
                self.assertEqual(raised.exception.code, "not_admitted")
                self.assertEqual(raised.exception.http_status, 400)
                self.assertIs(raised.exception.retryable, False)
                self.assertIs(raised.exception.executed, False)
                self.assertEqual(
                    raised.exception.placement_id,
                    bad.get("placement_id", ""),
                )
        self.assertEqual(h.lease.adopt_calls, [])
        self.assertEqual(h.lease.acquire_calls, [])

    async def test_adopt_existing_different_lease_returns_conflict(self):
        h = make_adopt_harness(gpus=(0,))
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        card = service._cards[0]
        old_lease = card.lease.id if hasattr(card.lease, "id") else card.lease.lease_id
        # 让 fake adopt 返回不同 lease id。
        h.lease.leases_by_gpu[0] = replace(
            card.lease, lease_id="different-lease", epoch=99
        )
        with self.assertRaises(PlacementConflictError) as raised:
            await service.adopt_placement(placement_for(0, "v6"))
        self.assertNotIsInstance(raised.exception, PlacementNotAdmittedError)
        self.assertEqual(raised.exception.http_status, 409)
        self.assertEqual(card.lease.lease_id, old_lease)
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            ["different-lease"],
        )
        self.assertEqual(h.backend.started, ["c0-vl-a", "c0-vl-b"])

    async def test_adopt_unavailable_card_states_reject(self):
        allowed = None
        for state in ("cleaning", "releasing", "error", "stopping"):
            with self.subTest(state=state):
                h = make_adopt_harness(gpus=(0,))
                service = await h.start()
                card = service._cards[0]
                card.lease_state = state
                if state == "error":
                    card.lease = LeaseInfo(
                        lease_id="old", epoch=1, server_id="s",
                        gpus=[0], workers=1, expires_at=h.clock.now + 100,
                        group_id=placement_group_id([0]),
                    )
                with self.assertRaises(PlacementNotAdmittedError) as raised:
                    await service.adopt_placement(placement_for(0, "vl"))
                self.assertEqual(raised.exception.http_status, 503)
                self.assertIs(raised.exception.retryable, True)
                self.assertIs(raised.exception.executed, False)
                self.assertEqual(raised.exception.placement_id, "plc_1")
                self.assertEqual(h.lease.adopt_calls, [])

    async def test_residual_error_lease_retries_with_backoff_until_success(self):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        h = make_adopt_harness(
            gpus=(0,),
            cleaner=cleaner,
            settings_kwargs={"release_retry_base_s": 2},
        )
        outcomes = [
            LeaseError("down", status=503),
            LeaseError("timeout", status=None, detail="timeout"),
            None,
        ]

        async def flaky_release(lease):
            h.lease.release_calls.append(lease)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome

        h.lease.release = flaky_release
        service = await h.start()

        with self.assertRaises(PlacementUnavailableError):
            await service.adopt_placement(placement_for(0, "vl"))
        card = service.snapshot()["cards"][0]
        lease_id = card["lease_id"]
        self.assertEqual(card["lease_state"], "error")
        self.assertIn("release_failed", card["lease_error"])
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertIn((lease_id, 7), service._residual_leases)

        # 第一次退避重试：仍失败，保留租约并拉长退避。
        h.clock.advance(3)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 2)
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "error")
        self.assertEqual(card["lease_id"], lease_id)
        first_retry_at = card["lease_id"] and service._cards[0].release_retry_at
        self.assertIsNotNone(first_retry_at)

        # 退避未到期不重复释放。
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 2)

        # 第二次退避后成功退租并清空 error -> idle。
        h.clock.advance(
            service._cards[0].release_retry_at - h.clock.now + 0.1
        )
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 3)
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertIsNone(card["lease_error"])
        self.assertEqual(service._residual_leases, {})
        self.assertEqual(card["vl"]["state"], "stopped")

    async def test_residual_error_lease_404_409_clears(self):
        for final_error in (
            LeaseConflict("gone", status=409),
            LeaseError("gone", status=404),
        ):
            with self.subTest(final_error=final_error):
                cleaner = FakeCleaner(
                    error=CardCleanupError("card_cleanup_busy")
                )
                h = make_adopt_harness(
                    gpus=(0,),
                    cleaner=cleaner,
                    settings_kwargs={"release_retry_base_s": 2},
                )
                outcomes = [LeaseError("down", status=503), final_error]

                async def flaky_release(lease, outcomes=outcomes, h=h):
                    h.lease.release_calls.append(lease)
                    outcome = outcomes.pop(0) if outcomes else None
                    if outcome is not None:
                        raise outcome

                h.lease.release = flaky_release
                service = await h.start()
                with self.assertRaises(PlacementUnavailableError):
                    await service.adopt_placement(placement_for(0, "vl"))
                self.assertEqual(
                    service.snapshot()["cards"][0]["lease_state"], "error"
                )
                h.clock.advance(3)
                await service.tick()
                card = service.snapshot()["cards"][0]
                self.assertIsNone(card["lease_id"])
                self.assertEqual(card["lease_state"], "idle")
                self.assertEqual(service._residual_leases, {})
                self.assertEqual(len(h.lease.release_calls), 2)

    async def test_direct_acquire_cleanup_release_failure_retried(self):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        h = make_adopt_harness(
            gpus=(0,),
            cleaner=cleaner,
            settings_kwargs={"release_retry_base_s": 2},
        )
        outcomes = [LeaseError("down", status=503), None]

        async def flaky_release(lease):
            h.lease.release_calls.append(lease)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome

        h.lease.release = flaky_release
        service = await h.start()

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "error")
        self.assertIsNotNone(card["lease_id"])
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertIn((card["lease_id"], 3), service._residual_leases)

        h.clock.advance(3)
        await service.tick()
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertEqual(service._residual_leases, {})
        self.assertEqual(len(h.lease.release_calls), 2)
        self.assertEqual(len(h.lease.acquire_calls), 1)

    async def test_orphan_release_failure_retried_via_tick(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"release_retry_base_s": 2},
        )
        service = await h.start()
        await service.ensure("vl", "req-1", 5)
        card = service._cards[0]
        existing_lease = card.lease
        h.lease.leases_by_gpu[0] = replace(
            existing_lease, lease_id="orphan-lease", epoch=9
        )
        outcomes = [LeaseError("down", status=503), None]

        async def flaky_release(lease):
            h.lease.release_calls.append(lease)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome

        h.lease.release = flaky_release
        with self.assertRaises(PlacementConflictError):
            await service.adopt_placement(placement_for(0, "v6"))
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            ["orphan-lease"],
        )
        self.assertIn(("orphan-lease", 9), service._residual_leases)
        # 卡自身既有租约不受影响。
        self.assertEqual(card.lease.lease_id, existing_lease.lease_id)
        self.assertEqual(card.lease_state, "held")

        h.clock.advance(3)
        await service.tick()
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            ["orphan-lease", "orphan-lease"],
        )
        self.assertEqual(service._residual_leases, {})
        self.assertEqual(card.lease.lease_id, existing_lease.lease_id)
        self.assertEqual(card.lease_state, "held")
        self.assertIsNone(card.lease_error)

    async def test_shutdown_releases_error_and_stopping_residual_leases(self):
        # error 残余租约：shutdown 强制释放并清空 error。
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        h = make_adopt_harness(gpus=(0,), cleaner=cleaner)
        h.lease.fail_release["adopt-0-1"] = LeaseError(
            "down", status=503
        )
        service = await h.start()
        with self.assertRaises(PlacementUnavailableError):
            await service.adopt_placement(placement_for(0, "vl"))
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "error")
        self.assertEqual(card["lease_id"], "adopt-0-1")
        h.lease.fail_release.clear()
        await service.shutdown()
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertEqual(service._residual_leases, {})
        # 首次失败 + shutdown 成功释放。
        self.assertEqual(len(h.lease.release_calls), 2)

        # stopping/releasing 残余：强制停容器并释放。
        for stale_state in ("stopping", "releasing"):
            with self.subTest(stale_state=stale_state):
                h2 = make_adopt_harness(
                    gpus=(0,),
                    settings_kwargs={"idle_grace_s": 15},
                )
                service2 = await h2.start()
                res = await service2.adopt_placement(
                    placement_for(0, "vl")
                )
                service2.release_placement_selection(res)
                service2._cards[0].lease_state = stale_state
                await service2.shutdown()
                card2 = service2.snapshot()["cards"][0]
                self.assertIsNone(card2["lease_id"])
                self.assertEqual(card2["lease_state"], "idle")
                self.assertEqual(card2["vl"]["state"], "stopped")
                self.assertEqual(len(h2.lease.release_calls), 1)
                self.assertEqual(
                    h2.backend.stopped, ["c0-vl-b", "c0-vl-a"]
                )

    async def test_duplicate_identical_placement_capacity_accounting(self):
        # capacity=2：相同 headers 并发请求各自独立计数。
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={
                "instance_capacity": 2,
                "idle_grace_s": 15,
            },
        )
        service = await h.start()
        payload = placement_for(
            0,
            "vl",
            placement="plc_same",
            request="req-same",
            attempt="att-same",
        )
        r1, r2 = await asyncio.gather(
            service.adopt_placement(dict(payload)),
            service.adopt_placement(dict(payload)),
        )
        self.assertNotEqual(r1.token, r2.token)
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["active"], 2)
        self.assertEqual(card["vl"]["placement_active"], 2)
        self.assertEqual(len(h.lease.adopt_calls), 2)

        service.release_placement_selection(r1)
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["active"], 1)
        self.assertEqual(card["vl"]["placement_active"], 1)
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])

        service.release_placement_selection(r2)
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(h.backend.stopped, ["c0-vl-b", "c0-vl-a"])
        self.assertEqual(len(h.lease.release_calls), 1)

        # capacity=1：第二个相同请求排队超时，不共享第一份计数。
        h1 = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={
                "instance_capacity": 1,
                "placement_wait_s": 1,
            },
        )
        service1 = await h1.start()
        first = await service1.adopt_placement(dict(payload))

        async def fast_sleep(_seconds):
            h1.clock.advance(1.0)
            await asyncio.sleep(0)

        service1._sleep = fast_sleep
        with self.assertRaises(PlacementTimeoutError):
            await service1.adopt_placement(dict(payload), wait_s=1)
        card1 = service1.snapshot()["cards"][0]
        self.assertEqual(card1["vl"]["active"], 1)
        self.assertEqual(card1["vl"]["placement_active"], 1)
        self.assertEqual(card1["vl"]["pending_placements"], 0)
        service1.release_placement_selection(first)

    async def test_colon_placement_ids_no_collision(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={
                "instance_capacity": 2,
                "idle_grace_s": 15,
            },
        )
        service = await h.start()
        p1 = placement_for(
            0, "vl", placement="plc_a:b", request="c", attempt="d"
        )
        p2 = placement_for(
            0, "vl", placement="plc_a", request="b:c", attempt="d"
        )
        r1, r2 = await asyncio.gather(
            service.adopt_placement(p1),
            service.adopt_placement(p2),
        )
        self.assertNotEqual(r1.token, r2.token)
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["active"], 2)
        service.release_placement_selection(r1)
        self.assertEqual(
            service.snapshot()["cards"][0]["vl"]["active"], 1
        )
        service.release_placement_selection(r2)

    async def test_direct_ensure_loads_idle_card_when_other_card_placement_active(self):
        h = make_adopt_harness(
            gpus=(0, 1),
            settings_kwargs={"instance_capacity": 1},
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        self.assertEqual(
            service.snapshot()["cards"][0]["vl"]["active"], 1
        )

        await service.ensure("vl", "direct-1", 5)
        snap = service.snapshot()
        cards = {card["gpu"]: card for card in snap["cards"]}
        self.assertEqual(cards[0]["vl"]["active"], 1)
        self.assertEqual(cards[0]["vl"]["state"], "ready")
        self.assertEqual(cards[1]["vl"]["state"], "ready")
        self.assertEqual(cards[1]["vl"]["active"], 1)
        self.assertEqual(
            [call["gpus"] for call in h.lease.acquire_calls], [[1]]
        )
        self.assertIn("c1-vl-a", h.backend.started)
        self.assertIn("c1-vl-b", h.backend.started)
        service.release_placement_selection(res)
        await service.touch("vl", "direct-1", "end")

    async def test_acquire_gpu_mismatch_release_failure_retried(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"release_retry_base_s": 2},
        )
        outcomes = [LeaseError("down", status=503), None]

        async def flaky_release(lease):
            h.lease.release_calls.append(lease)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome

        async def wrong_acquire(wait_s, *, gpus=None, group_id=None):
            h.lease.acquire_calls.append(
                {
                    "wait_s": wait_s,
                    "gpus": list(gpus or []),
                    "group_id": group_id,
                }
            )
            return LeaseInfo(
                lease_id="wrong-gpu-lease",
                epoch=3,
                server_id="server-70",
                gpus=[1],
                workers=1,
                expires_at=h.clock.now + 3600,
                group_id=group_id or "default",
            )

        h.lease.acquire = wrong_acquire
        h.lease.release = flaky_release
        service = await h.start()

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "error")
        self.assertEqual(card["lease_id"], "wrong-gpu-lease")
        self.assertIn(
            ("wrong-gpu-lease", 3), service._residual_leases
        )
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            ["wrong-gpu-lease"],
        )

        h.clock.advance(3)
        await service.tick()
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertEqual(service._residual_leases, {})
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            ["wrong-gpu-lease", "wrong-gpu-lease"],
        )
        self.assertEqual(len(h.lease.acquire_calls), 1)

    async def test_cleanup_orphan_release_failure_retried(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"release_retry_base_s": 2},
        )

        class MutatingCleaner(FakeCleaner):
            async def prepare(self, gpu, agent, threshold, *, wait_s=None):
                self.calls.append((gpu, threshold))
                self.waits.append(wait_s)
                h.service._cards[0].lease_state = "cleaning"

        h.service._card_cleaner = MutatingCleaner()
        outcomes = [LeaseError("down", status=503), None]

        async def flaky_release(lease):
            h.lease.release_calls.append(lease)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome

        h.lease.release = flaky_release
        service = await h.start()

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        with self.assertRaises(CapacityWaitTimeoutError):
            await service.ensure("vl", "req-1", 2)
        card = service.snapshot()["cards"][0]
        lease_id = card["lease_id"]
        self.assertIsNotNone(lease_id)
        self.assertIn((lease_id, 3), service._residual_leases)
        self.assertEqual(len(h.lease.release_calls), 1)

        h.clock.advance(3)
        await service.tick()
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertEqual(service._residual_leases, {})
        self.assertEqual(len(h.lease.release_calls), 2)

    async def test_shutdown_waits_inflight_adopt_and_releases_once(self):
        # 已有 lease 的慢 adopt：shutdown 等待其结束并正常退租一次。
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        first = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(first)
        adopt_started = asyncio.Event()
        adopt_allow = asyncio.Event()
        real_adopt = h.lease.adopt

        async def slow_adopt(payload):
            adopt_started.set()
            await adopt_allow.wait()
            return await real_adopt(payload)

        h.lease.adopt = slow_adopt
        adopt_task = asyncio.create_task(
            service.adopt_placement(
                placement_for(0, "vl", placement="plc_slow", request="r-slow")
            )
        )
        await asyncio.wait_for(adopt_started.wait(), 2)
        shutdown_task = asyncio.create_task(service.shutdown())
        await asyncio.sleep(0.05)
        self.assertFalse(shutdown_task.done())
        adopt_allow.set()
        with self.assertRaises(PlacementUnavailableError):
            await adopt_task
        await asyncio.wait_for(shutdown_task, 3)
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(service._residual_leases, {})
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertEqual(card["vl"]["state"], "stopped")

        # 新卡慢 adopt：shutdown 等待后由 adopt 路径释放 adopted 租约，无泄漏。
        h2 = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service2 = await h2.start()
        started2 = asyncio.Event()
        allow2 = asyncio.Event()
        real_adopt2 = h2.lease.adopt

        async def slow_adopt2(payload):
            started2.set()
            await allow2.wait()
            return await real_adopt2(payload)

        # 用 wrap 在 h2 的客户端上等待；真实返回新租约。
        h2.lease.adopt = slow_adopt2
        adopt_task2 = asyncio.create_task(
            service2.adopt_placement(
                placement_for(0, "vl", placement="plc_new", request="r-new")
            )
        )
        await asyncio.wait_for(started2.wait(), 2)
        shutdown_task2 = asyncio.create_task(service2.shutdown())
        await asyncio.sleep(0.05)
        self.assertFalse(shutdown_task2.done())
        allow2.set()
        with self.assertRaises(PlacementUnavailableError):
            await adopt_task2
        await asyncio.wait_for(shutdown_task2, 3)
        self.assertEqual(service2._residual_leases, {})
        card2 = service2.snapshot()["cards"][0]
        self.assertIsNone(card2["lease_id"])
        self.assertEqual(card2["lease_state"], "idle")
        self.assertEqual(h2.backend.started, [])
        self.assertEqual(len(h2.lease.release_calls), 1)
        self.assertEqual(
            [call.lease_id for call in h2.lease.release_calls],
            ["adopt-0-1"],
        )

    async def test_shutdown_release_retry_backoff_nonzero(self):
        cleaner = FakeCleaner(
            error=CardCleanupError("card_cleanup_busy")
        )
        h = make_adopt_harness(
            gpus=(0,),
            cleaner=cleaner,
            settings_kwargs={"release_retry_base_s": 2},
        )
        outcomes = [
            LeaseError("down", status=503),
            LeaseError("down", status=503),
            LeaseError("down", status=503),
            None,
        ]

        async def flaky_release(lease):
            h.lease.release_calls.append(lease)
            outcome = outcomes.pop(0) if outcomes else None
            if outcome is not None:
                raise outcome

        h.lease.release = flaky_release
        service = await h.start()
        with self.assertRaises(PlacementUnavailableError):
            await service.adopt_placement(placement_for(0, "vl"))
        self.assertEqual(len(h.lease.release_calls), 1)
        delays = []

        async def fake_sleep(seconds):
            delays.append(seconds)
            await asyncio.sleep(0)

        service._sleep = fake_sleep
        await service.shutdown()
        self.assertGreater(len(delays), 0)
        self.assertTrue(all(delay > 0 for delay in delays))
        self.assertEqual(len(h.lease.release_calls), 4)
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")
        self.assertEqual(service._residual_leases, {})

    async def test_placement_capacity_timeout_and_cancel_cleanup(self):
        h = make_adopt_harness(gpus=(0,))
        service = await h.start()

        async def fast_sleep(_seconds):
            h.clock.advance(1.0)
            await asyncio.sleep(0)

        service._sleep = fast_sleep
        first = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_1", request="r1")
        )
        with self.assertRaises(PlacementTimeoutError):
            await service.adopt_placement(
                placement_for(0, "vl", placement="plc_2", request="r2")
            )
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["active"], 1)
        self.assertEqual(card["vl"]["pending_placements"], 0)

        task = asyncio.create_task(
            service.adopt_placement(
                placement_for(0, "vl", placement="plc_3", request="r3"),
                wait_s=100,
            )
        )
        for _ in range(100):
            if card is not None and service._cards[0].vl.pending_placements:
                break
            await asyncio.sleep(0.005)
        self.assertEqual(
            len(service._cards[0].vl.pending_placements), 1
        )
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(
            len(service._cards[0].vl.pending_placements), 0
        )
        self.assertEqual(service._cards[0].vl.active, 1)
        service.release_placement_selection(first)


class CardIdleReclaimTest(unittest.IsolatedAsyncioTestCase):
    async def test_vl_finishes_first_card_not_released_until_v6_also_idle_15s(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        vl_res = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_vl", request="r1")
        )
        v6_res = await service.adopt_placement(
            placement_for(0, "v6", placement="plc_v6", request="r2")
        )
        h.clock.advance(5)
        service.release_placement_selection(vl_res)
        h.clock.advance(20)
        await service.tick()
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(
            service.snapshot()["cards"][0]["vl"]["state"], "ready"
        )
        self.assertEqual(
            service.snapshot()["cards"][0]["v6"]["state"], "ready"
        )

        service.release_placement_selection(v6_res)
        h.clock.advance(14)
        await service.tick()
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])

        h.clock.advance(1)
        await service.tick()
        self.assertEqual(
            h.backend.stopped, ["c0-v6", "c0-vl-b", "c0-vl-a"]
        )
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(h.lease.release_calls[0].lease_id, vl_res.lease_id)
        snap = service.snapshot()
        self.assertIsNone(snap["cards"][0]["lease_id"])
        self.assertEqual(snap["cards"][0]["lease_state"], "idle")
        self.assertEqual(snap["cards"][0]["vl"]["state"], "stopped")
        self.assertEqual(snap["cards"][0]["v6"]["state"], "stopped")

    async def test_new_request_within_grace_cancels_stop(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        h.clock.advance(10)
        await service.tick()
        self.assertEqual(h.backend.stopped, [])

        res2 = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_2", request="r2")
        )
        h.clock.advance(10)
        await service.tick()
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])
        service.release_placement_selection(res2)
        h.clock.advance(14)
        await service.tick()
        self.assertEqual(h.backend.stopped, [])
        h.clock.advance(1)
        await service.tick()
        self.assertEqual(h.backend.stopped, ["c0-vl-b", "c0-vl-a"])
        self.assertEqual(len(h.lease.release_calls), 1)

    async def test_placement_during_stop_rejected_before_adopt(self):
        backend = BlockingStopBackend()
        cleaner = FakeCleaner()
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            backend=backend,
            cleaner=cleaner,
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        backend.block_names.add("c0-vl-a")
        h.clock.advance(16)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        self.assertEqual(
            service.snapshot()["cards"][0]["lease_state"], "stopping"
        )
        # 统一契约：进入 stopping 后新 placement 在调中心 adopt 之前直接拒绝。
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(
                    0, "vl", placement="plc_new", request="r-new"
                )
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertEqual(raised.exception.code, "not_admitted")
        self.assertIs(raised.exception.executed, False)
        self.assertIs(raised.exception.retryable, True)
        self.assertEqual(raised.exception.placement_id, "plc_new")
        self.assertEqual(len(h.lease.adopt_calls), 1)
        self.assertEqual(h.lease.release_calls, [])

        backend.allow_stop.set()
        await asyncio.wait_for(tick_task, 2)
        # 停止继续完成并正常单次退租，无额外 orphan release。
        self.assertEqual(
            [call.lease_id for call in h.lease.release_calls],
            [res.lease_id],
        )
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "idle")
        self.assertIsNone(card["lease_id"])
        self.assertEqual(h.lease.acquire_calls, [])

    async def test_ensure_during_stop_waits_and_reacquires_after_release(self):
        backend = BlockingStopBackend()
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            backend=backend,
        )
        service = await h.start()
        await service.ensure("vl", "req-vl", 5)
        await service.ensure("v6", "req-v6", 5)
        await service.touch("vl", "req-vl", "end")
        await service.touch("v6", "req-v6", "end")
        old_lease = service.snapshot()["cards"][0]["lease_id"]
        backend.block_names.add("c0-v6")
        h.clock.advance(16)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        card = service._cards[0]
        self.assertEqual(card.lease_state, "stopping")
        self.assertEqual(card.vl.state, "ready")

        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-new", 5)
        )
        for _ in range(200):
            if service._waiters["vl"] > 0:
                break
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.05)
        # stopping 卡不得被当 serviceable，也不得登记 pending_ensure 阻塞退租。
        self.assertFalse(ensure_task.done())
        self.assertFalse(card.pending_ensure.get("vl"))
        self.assertEqual(h.lease.release_calls, [])

        backend.allow_stop.set()
        await asyncio.wait_for(tick_task, 2)
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(h.lease.release_calls[0].lease_id, old_lease)

        await asyncio.wait_for(ensure_task, 5)
        card_snap = service.snapshot()["cards"][0]
        self.assertEqual(len(h.lease.acquire_calls), 2)
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertEqual(card_snap["lease_state"], "held")
        self.assertIsNotNone(card_snap["lease_id"])
        self.assertNotEqual(card_snap["lease_id"], old_lease)
        self.assertEqual(card_snap["vl"]["state"], "ready")
        self.assertEqual(card_snap["vl"]["active"], 1)
        self.assertIn("c0-vl-a", h.backend.started)
        self.assertIn("c0-vl-b", h.backend.started)

    async def test_idle_stop_cancel_recovers_held_then_tick_releases(self):
        backend = BlockingStopBackend()
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            backend=backend,
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        backend.block_names.add("c0-vl-a")
        h.clock.advance(16)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        tick_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await tick_task

        card = service._cards[0]
        snap = service.snapshot()["cards"][0]
        self.assertEqual(snap["lease_state"], "held")
        self.assertIsNotNone(snap["lease_id"])
        self.assertEqual(snap["vl"]["state"], "stop_failed")
        self.assertEqual(card.vl.pending_stop, ("c0-vl-a",))
        self.assertEqual(h.lease.release_calls, [])

        backend.allow_stop.set()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 1)
        snap = service.snapshot()["cards"][0]
        self.assertIsNone(snap["lease_id"])
        self.assertEqual(snap["lease_state"], "idle")
        self.assertEqual(snap["vl"]["state"], "stopped")

    async def test_idle_stop_cancel_then_shutdown_stops_and_releases(self):
        backend = BlockingStopBackend()
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            backend=backend,
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        backend.block_names.add("c0-vl-a")
        h.clock.advance(16)

        tick_task = asyncio.create_task(service.tick())
        await asyncio.wait_for(backend.stop_started.wait(), 2)
        tick_task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await tick_task
        self.assertEqual(
            service.snapshot()["cards"][0]["lease_state"], "held"
        )

        backend.allow_stop.set()
        await service.shutdown()
        snap = service.snapshot()["cards"][0]
        self.assertIsNone(snap["lease_id"])
        self.assertEqual(snap["lease_state"], "idle")
        self.assertEqual(snap["vl"]["state"], "stopped")
        self.assertEqual(len(h.lease.release_calls), 1)

    async def test_inflight_adopt_blocks_idle_stop_during_center_rtt(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            cleaner=FakeCleaner(),
        )
        service = await h.start()
        first = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(first)
        original_lease = service._cards[0].lease

        adopt_started = asyncio.Event()
        adopt_allow = asyncio.Event()
        real_adopt = h.lease.adopt

        async def slow_adopt(payload):
            adopt_started.set()
            await adopt_allow.wait()
            return await real_adopt(payload)

        h.lease.adopt = slow_adopt
        h.clock.advance(16)
        adopt_task = asyncio.create_task(
            service.adopt_placement(
                placement_for(0, "vl", placement="plc_slow", request="r-slow")
            )
        )
        await asyncio.wait_for(adopt_started.wait(), 2)
        await service.tick()
        # 慢 adopt RTT 期间不进入停止/退租，不产生额外 release。
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(
            service._cards[0].lease_state, "held"
        )
        adopt_allow.set()
        new_res = await asyncio.wait_for(adopt_task, 3)
        self.assertEqual(new_res.lease_id, original_lease.lease_id)
        self.assertEqual(len(h.lease.adopt_calls), 2)
        self.assertEqual(h.lease.release_calls, [])
        self.assertEqual(h.backend.stopped, [])
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["state"], "ready")
        self.assertEqual(card["vl"]["active"], 1)
        service.release_placement_selection(new_res)

    async def test_placement_during_releasing_rejected_without_adopt(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        card = service._cards[0]
        card.lease_state = "releasing"
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(0, "vl", placement="plc_rel", request="r-rel")
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertIs(raised.exception.retryable, True)
        self.assertIs(raised.exception.executed, False)
        self.assertEqual(raised.exception.placement_id, "plc_rel")
        self.assertEqual(len(h.lease.adopt_calls), 1)
        self.assertEqual(h.lease.release_calls, [])

    async def test_ensure_during_stop_uses_other_idle_card(self):
        backend = BlockingStopBackend()
        h = make_adopt_harness(
            gpus=(0, 1),
            settings_kwargs={"idle_grace_s": 15},
            backend=backend,
        )
        service = await h.start()
        await service.ensure("vl", "req-0", 5)
        await service.touch("vl", "req-0", "end")
        card0 = service._cards[0]
        # 卡0 空闲等待停止；卡1 idle 可新 acquire。
        for gpu in (0, 1):
            card = service._cards[gpu]
            if card.lease is None:
                continue
            if card.lease is not None and gpu != 0:
                break
        card0.lease_state = "stopping"
        card0.vl.state = "stopping"
        # 构造卡0 releasing/stopping 不可服务，把卡1保持 idle。
        card1 = service._cards[1]
        self.assertIsNone(card1.lease)
        ensure_task = asyncio.create_task(
            service.ensure("vl", "req-1", 5)
        )
        await asyncio.wait_for(ensure_task, 5)
        snap = service.snapshot()
        cards = {c["gpu"]: c for c in snap["cards"]}
        self.assertEqual(cards[1]["vl"]["state"], "ready")
        self.assertEqual(cards[1]["vl"]["active"], 1)
        self.assertEqual(
            [call["gpus"] for call in h.lease.acquire_calls], [[0], [1]]
        )

    async def test_pending_placement_blocks_idle_stop_and_release(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15, "instance_capacity": 2},
        )
        service = await h.start()

        async def slow_health(url):
            return 200

        # 先占满容量并保持一个等待者。
        first = await service.adopt_placement(
            placement_for(0, "vl", placement="plc_1", request="r1")
        )
        service.release_placement_selection(first)
        second_res = await service.adopt_placement(
            placement_for(0, "v6", placement="plc_2", request="r2")
        )
        # 构造 v6 槽位仍在加载/等待（pending）状态。
        h.clock.advance(16)
        # 放入一个 pending placement，阻止整卡停止。
        slot = service._cards[0].v6
        slot.pending_placements["plc:wait:r:a"] = h.clock.now
        await service.tick()
        self.assertEqual(h.backend.stopped, [])
        self.assertEqual(h.lease.release_calls, [])
        service.release_placement_selection(second_res)
        slot.pending_placements.clear()
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(h.lease.release_calls != [], True)

    async def test_other_card_release_independent_of_global_waiters(self):
        h = make_adopt_harness(
            gpus=(0, 1),
            settings_kwargs={"idle_grace_s": 15},
        )
        service = await h.start()
        await asyncio.gather(
            service.ensure("vl", "req-1", 5),
            service.ensure("vl", "req-2", 5),
        )
        # req-1 落在卡0，req-2 落在卡1；仅卡0空闲。
        await service.touch("vl", "req-1", "end")
        service._waiters["vl"] = 1
        service._waiter_since["vl"] = [h.clock.now]
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(
            h.backend.stopped, ["c0-vl-b", "c0-vl-a"]
        )
        released = [call.gpus[0] for call in h.lease.release_calls]
        self.assertEqual(released, [0])
        cards = {c["gpu"]: c for c in service.snapshot()["cards"]}
        self.assertEqual(cards[0]["vl"]["state"], "stopped")
        self.assertIsNone(cards[0]["lease_id"])
        self.assertEqual(cards[1]["vl"]["state"], "ready")
        self.assertIsNotNone(cards[1]["lease_id"])

    async def test_stop_failure_retains_lease_backoff_and_retries(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        h.backend.fail_stop.add("c0-vl-b")
        h.clock.advance(16)
        await service.tick()

        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["state"], "stop_failed")
        self.assertIsNotNone(card["lease_id"])
        self.assertEqual(h.lease.release_calls, [])
        self.assertTrue(
            all(
                m["available"] is False
                for m in service.heartbeat_payload()["models"]
            )
        )
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(0, "v6", placement="plc_2", request="r2")
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertIs(raised.exception.executed, False)
        self.assertEqual(raised.exception.placement_id, "plc_2")
        # 停止重试前也不得加载新任务。
        self.assertEqual(h.backend.started, ["c0-vl-a", "c0-vl-b"])

        h.backend.fail_stop.clear()
        h.clock.advance(h.settings.stop_retry_base_s + 1)
        await service.tick()
        self.assertEqual(h.lease.release_calls[0].gpus, [0])
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["vl"]["state"], "stopped")

    async def test_gpu_busy_retains_lease_and_retries(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        h.agent.used[0] = 2048
        h.clock.advance(16)
        await service.tick()
        self.assertEqual(h.lease.release_calls, [])
        card = service.snapshot()["cards"][0]
        self.assertIsNotNone(card["lease_id"])
        self.assertEqual(card["vl"]["state"], "stopped")
        # 显存忙期间不接新任务。
        self.assertFalse(
            all(
                m["available"]
                for m in service.heartbeat_payload()["models"]
            )
        )
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(0, "v6", placement="plc_2", request="r2")
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertIs(raised.exception.executed, False)
        self.assertEqual(raised.exception.placement_id, "plc_2")

        h.agent.used[0] = 1024
        h.clock.advance(h.settings.release_retry_base_s + 1)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertIsNone(service.snapshot()["cards"][0]["lease_id"])

    async def test_release_failure_retains_lease_and_retries(self):
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        lease_id = res.lease_id
        service.release_placement_selection(res)
        h.lease.fail_release[lease_id] = LeaseError(
            "release down", status=503, detail="release down"
        )
        h.clock.advance(16)
        await service.tick()

        card = service.snapshot()["cards"][0]
        self.assertEqual(card["lease_state"], "held")
        self.assertEqual(card["lease_id"], lease_id)
        self.assertEqual(h.lease.release_calls, [h.lease.release_calls[0]])
        self.assertEqual(card["vl"]["state"], "stopped")
        with self.assertRaises(PlacementNotAdmittedError) as raised:
            await service.adopt_placement(
                placement_for(0, "v6", placement="plc_2", request="r2")
            )
        self.assertEqual(raised.exception.http_status, 503)
        self.assertIs(raised.exception.executed, False)
        self.assertEqual(raised.exception.placement_id, "plc_2")

        h.lease.fail_release.clear()
        h.clock.advance(h.settings.release_retry_base_s + 1)
        await service.tick()
        self.assertEqual(len(h.lease.release_calls), 2)
        card = service.snapshot()["cards"][0]
        self.assertIsNone(card["lease_id"])
        self.assertEqual(card["lease_state"], "idle")

    async def test_release_404_409_treated_released(self):
        for exc in (
            LeaseConflict("gone", status=409),
            LeaseError("gone", status=404),
            LeaseError("gone", status=410),
        ):
            with self.subTest(exc=exc):
                h = make_adopt_harness(
                    gpus=(0,), settings_kwargs={"idle_grace_s": 15}
                )
                service = await h.start()
                res = await service.adopt_placement(
                    placement_for(0, "vl")
                )
                service.release_placement_selection(res)
                h.lease.fail_release[res.lease_id] = exc
                h.clock.advance(16)
                await service.tick()
                card = service.snapshot()["cards"][0]
                self.assertIsNone(card["lease_id"])
                self.assertEqual(card["lease_state"], "idle")

    async def test_stop_idempotent_already_stopped_or_missing(self):
        class IdempotentBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.states = {}
                self.already = set()

            async def start(self, name):
                if name in self.already:
                    return
                await super().start(name)

            async def stop(self, name):
                if name in self.already:
                    from controller.multicard import ContainerBackendError

                    raise ContainerBackendError(
                        "Error response from daemon: Container is not running"
                    )
                await super().stop(name)

        backend = IdempotentBackend()
        h = make_adopt_harness(
            gpus=(0,),
            settings_kwargs={"idle_grace_s": 15},
            backend=backend,
        )
        service = await h.start()
        res = await service.adopt_placement(placement_for(0, "vl"))
        service.release_placement_selection(res)
        # 模拟容器已被外部停止 / 不存在。
        backend.already.update({"c0-vl-a", "c0-vl-b"})
        backend.states = {"c0-vl-a": "exited"}
        h.clock.advance(16)
        await service.tick()
        card = service.snapshot()["cards"][0]
        self.assertEqual(card["vl"]["state"], "stopped")
        self.assertEqual(len(h.lease.release_calls), 1)
        self.assertIsNone(card["lease_id"])

    async def test_lease_lost_cleans_card_then_idle_other_card_ok(self):
        h = make_adopt_harness(
            gpus=(0, 1), settings_kwargs={"idle_grace_s": 15}
        )
        service = await h.start()
        await asyncio.gather(
            service.ensure("vl", "req-1", 5),
            service.ensure("vl", "req-2", 5),
        )
        snap = service.snapshot()
        lease_cards = [c for c in snap["cards"] if c["lease_id"]]
        lost_gpu = lease_cards[0]["gpu"]
        other_gpu = lease_cards[1]["gpu"]
        lost_id = lease_cards[0]["lease_id"]
        h.lease.fail_renew[lost_id] = LeaseError(
            "gone", status=404, detail="gone"
        )
        h.clock.advance(1300)
        await service.tick()
        cards = {c["gpu"]: c for c in service.snapshot()["cards"]}
        self.assertEqual(cards[lost_gpu]["lease_state"], "idle")
        self.assertIsNone(cards[lost_gpu]["lease_id"])
        self.assertEqual(cards[lost_gpu]["vl"]["state"], "stopped")
        self.assertEqual(cards[other_gpu]["lease_state"], "held")
        self.assertEqual(cards[other_gpu]["vl"]["state"], "ready")


if __name__ == "__main__":
    unittest.main()
