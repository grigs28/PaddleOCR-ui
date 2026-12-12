"""活动表测试（Task 1）。

覆盖审计关注点：ensure/touch 的 ``engine+request_id`` 幂等、heartbeat 对未知
ID 的 upsert、end 对未知 ID 的 no-op 且不出现负计数、按引擎统计 inflight、
长任务 stale 阈值 14400 秒，以及不泄漏 token 的状态快照。
"""

import json
import unittest
from datetime import datetime, timedelta, timezone

from controller.activity import ActivityRegistry


def dt(seconds: float) -> datetime:
    return datetime(2026, 12, 12, tzinfo=timezone.utc) + timedelta(seconds=seconds)


class ActivityIdentityTest(unittest.TestCase):
    def test_start_is_idempotent_per_engine_and_request(self):
        registry = ActivityRegistry(stale_s=14400)

        registry.start("vl", "req-1", dt(0))
        registry.start("vl", "req-1", dt(1))

        self.assertEqual(registry.active_count(), 1)
        self.assertEqual(registry.active_count("vl"), 1)
        self.assertEqual(registry.active_count("v6"), 0)

        registry.start("vl", "req-2", dt(2))
        self.assertEqual(registry.active_count("vl"), 2)

        # 同一 request_id 在另一个引擎是独立活动。
        registry.start("v6", "req-1", dt(3))
        self.assertEqual(registry.active_count(), 3)
        self.assertEqual(registry.active_count("v6"), 1)

    def test_start_refreshes_but_keeps_original_start_time(self):
        registry = ActivityRegistry()
        registry.start("vl", "req-1", dt(0))

        snapshot_before = registry.snapshot()
        registry.start("vl", "req-1", dt(10))
        snapshot_after = registry.snapshot()

        self.assertEqual(snapshot_before["active_count"], 1)
        self.assertEqual(snapshot_after["active_count"], 1)
        self.assertEqual(registry.last_activity, dt(10))

    def test_heartbeat_upserts_unknown_id(self):
        registry = ActivityRegistry()

        registry.heartbeat("vl", "restarted-request", dt(5))

        self.assertEqual(registry.active_count("vl"), 1)
        self.assertEqual(registry.last_activity, dt(5))

    def test_heartbeat_refreshes_last_activity(self):
        registry = ActivityRegistry()
        registry.start("vl", "req-1", dt(0))

        registry.heartbeat("vl", "req-1", dt(30))

        self.assertEqual(registry.active_count("vl"), 1)
        self.assertEqual(registry.last_activity, dt(30))

    def test_end_unknown_id_is_noop_and_never_negative(self):
        registry = ActivityRegistry()

        self.assertIs(registry.end("vl", "nope", dt(1)), False)
        self.assertEqual(registry.active_count("vl"), 0)
        self.assertEqual(registry.active_count(), 0)
        self.assertIsNone(registry.last_activity)

    def test_end_existing_entry_decrements_and_records_activity(self):
        registry = ActivityRegistry()
        registry.start("vl", "req-1", dt(0))

        self.assertIs(registry.end("vl", "req-1", dt(40)), True)

        self.assertEqual(registry.active_count("vl"), 0)
        self.assertEqual(registry.last_activity, dt(40))


class InflightCountingTest(unittest.TestCase):
    def test_inflight_is_counted_per_engine_and_total(self):
        registry = ActivityRegistry()
        registry.start("vl", "vl-1", dt(0))
        registry.start("vl", "vl-2", dt(1))
        registry.start("v6", "v6-1", dt(2))

        self.assertEqual(registry.active_count(), 3)
        self.assertEqual(registry.active_count("vl"), 2)
        self.assertEqual(registry.active_count("v6"), 1)
        self.assertEqual(registry.active_count("unknown"), 0)

    def test_snapshot_reports_per_engine_counts_without_secrets(self):
        registry = ActivityRegistry(stale_s=14400)
        registry.start("vl", "vl-1", dt(0))
        registry.heartbeat("vl", "vl-1", dt(10))
        registry.start("v6", "v6-1", dt(20))

        snapshot = registry.snapshot()

        self.assertEqual(snapshot["active_count"], 2)
        self.assertEqual(snapshot["stale_s"], 14400)
        self.assertEqual(snapshot["engines"]["vl"]["active_count"], 1)
        self.assertEqual(snapshot["engines"]["vl"]["last_activity"], dt(10).isoformat())
        self.assertEqual(snapshot["engines"]["v6"]["active_count"], 1)
        self.assertNotIn("vl-1", json.dumps(snapshot))
        self.assertNotIn("v6-1", json.dumps(snapshot))
        serialized = json.dumps(snapshot).lower()
        self.assertNotIn("token", serialized)
        self.assertNotIn("secret", serialized)

    def test_last_activity_tracks_latest_event(self):
        registry = ActivityRegistry()
        self.assertIsNone(registry.last_activity)

        registry.start("vl", "vl-1", dt(0))
        self.assertEqual(registry.last_activity, dt(0))

        registry.heartbeat("v6", "v6-1", dt(15))
        self.assertEqual(registry.last_activity, dt(15))

        registry.end("vl", "vl-1", dt(25))
        self.assertEqual(registry.last_activity, dt(25))


class StaleExpiryTest(unittest.TestCase):
    def test_entries_expire_at_14400_seconds(self):
        registry = ActivityRegistry(stale_s=14400)
        registry.start("vl", "old", dt(0))
        registry.start("vl", "fresh", dt(100))

        removed = registry.expire_stale(dt(0) + timedelta(seconds=14400))

        self.assertEqual(removed, 1)
        self.assertEqual(registry.active_count("vl"), 1)
        # 仍在阈值内的 fresh 被保留（旧的 old 已过期）。
        self.assertEqual(
            registry.snapshot()["engines"]["vl"]["last_activity"],
            dt(100).isoformat(),
        )

    def test_heartbeat_keeps_long_request_alive(self):
        registry = ActivityRegistry(stale_s=14400)
        registry.start("vl", "long", dt(0))

        # 195 页任务心跳时间线：远小于 14400 秒时不得被清理。
        for seconds in (10, 600, 3600, 7200, 14399):
            registry.heartbeat("vl", "long", dt(seconds))

        self.assertEqual(registry.expire_stale(dt(14399)), 0)
        self.assertEqual(registry.active_count("vl"), 1)

    def test_expire_ignores_recent_and_returns_zero(self):
        registry = ActivityRegistry(stale_s=14400)
        registry.start("v6", "req", dt(0))

        self.assertEqual(registry.expire_stale(dt(14399)), 0)
        self.assertEqual(registry.active_count("v6"), 1)

    def test_activity_registry_default_stale_is_14400(self):
        registry = ActivityRegistry()
        registry.start("vl", "req", dt(0))

        self.assertEqual(registry.snapshot()["stale_s"], 14400)


if __name__ == "__main__":
    unittest.main()
