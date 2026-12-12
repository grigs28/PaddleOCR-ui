"""安全状态文件测试（Task 1）。

要求：原子替换、0600 权限、损坏 JSON 安全返回空状态并保留诊断、只接受白名单
字段、拒绝 token/secret 键。状态文件不保存完整响应或令牌。
"""

import json
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from controller.state import StateStore

ALLOWED_PAYLOAD = {
    "lease_id": "lease-abc",
    "epoch": 7,
    "domain": "PADDLEOCR",
    "server_id": "server-71",
    "expires_at": 1765000000,
    "engines": {"vl": {"ready": True}, "v6": {"ready": False}},
    "updated_at": "2026-12-12T08:00:00+00:00",
}


class StateStoreRoundTripTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "state" / "state.json"
        self.store = StateStore(self.path)

    def test_save_and_load_whitelisted_fields(self):
        self.store.save(ALLOWED_PAYLOAD)

        loaded = self.store.load()

        self.assertEqual(loaded, ALLOWED_PAYLOAD)
        self.assertIsNone(self.store.last_error)

    def test_recovery_window_can_be_represented_without_sleep(self):
        payload = {
            "state": "acquiring",
            "recovery_until": "2026-12-12T08:01:00+00:00",
        }

        self.store.save(payload)

        self.assertEqual(self.store.load(), payload)

    def test_save_creates_parent_directory_and_0600_file(self):
        self.assertFalse(self.path.parent.exists())

        self.store.save({"lease_id": "lease-abc"})

        self.assertTrue(self.path.is_file())
        mode = stat.S_IMODE(os.stat(self.path).st_mode)
        self.assertEqual(mode, 0o600)

    def test_save_atomically_replaces_previous_content(self):
        self.store.save({"lease_id": "old", "epoch": 1})
        self.store.save(ALLOWED_PAYLOAD)

        self.assertEqual(self.store.load(), ALLOWED_PAYLOAD)
        leftovers = [
            item.name
            for item in self.path.parent.iterdir()
            if item.name != self.path.name
        ]
        self.assertEqual(leftovers, [])

    def test_failed_replace_keeps_previous_file_and_cleans_temp(self):
        self.store.save({"lease_id": "old", "epoch": 1})
        original = self.path.read_bytes()

        with mock.patch(
            "controller.state.os.replace", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                self.store.save({"lease_id": "new", "epoch": 2})

        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.store.load(), {"lease_id": "old", "epoch": 1})
        leftovers = [
            item.name
            for item in self.path.parent.iterdir()
            if item.name != self.path.name
        ]
        self.assertEqual(leftovers, [])


class StateStoreCorruptionTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "state.json"
        self.store = StateStore(self.path)

    def test_missing_file_returns_empty_state(self):
        self.assertEqual(self.store.load(), {})
        self.assertIsNone(self.store.last_error)

    def test_corrupt_json_returns_empty_state_and_keeps_diagnostic(self):
        broken = b'{"lease_id": "abc", '
        self.path.write_bytes(broken)

        loaded = self.store.load()

        self.assertEqual(loaded, {})
        self.assertIsNotNone(self.store.last_error)
        self.assertIn("JSON", self.store.last_error)
        # 保留原始文件，便于诊断，不静默销毁证据。
        self.assertEqual(self.path.read_bytes(), broken)

    def test_non_object_json_returns_empty_state_with_diagnostic(self):
        self.path.write_text('["not", "an", "object"]', encoding="utf-8")

        self.assertEqual(self.store.load(), {})
        self.assertIsNotNone(self.store.last_error)

    def test_load_drops_disallowed_and_secret_keys(self):
        self.path.write_text(
            json.dumps(
                {
                    "lease_id": "lease-abc",
                    "evil_field": "nope",
                    "token": "super-secret",
                    "engines": {
                        "vl": {"ready": True, "secret": "nested-secret"},
                        "v6": {"ready": False},
                    },
                }
            ),
            encoding="utf-8",
        )

        loaded = self.store.load()

        self.assertEqual(
            loaded,
            {
                "lease_id": "lease-abc",
                "engines": {"vl": {"ready": True}, "v6": {"ready": False}},
            },
        )
        self.assertIsNotNone(self.store.last_error)
        self.assertNotIn("super-secret", json.dumps(loaded))
        self.assertNotIn("nested-secret", json.dumps(loaded))


    def test_read_failed_flag_distinguishes_errors_from_dropped_fields(self):
        self.assertEqual(self.store.load(), {})
        self.assertFalse(self.store.read_failed)
        self.assertIsNone(self.store.last_error)

        self.path.write_bytes(b'{"lease_id": "abc", ')
        self.assertEqual(self.store.load(), {})
        self.assertTrue(self.store.read_failed)
        self.assertIn("JSON", self.store.last_error)

        self.path.write_text(
            json.dumps({"evil_field": "nope"}), encoding="utf-8"
        )
        self.assertEqual(self.store.load(), {})
        # 仅丢弃不允许字段：读取成功，不得让控制器误判为状态文件不可读。
        self.assertFalse(self.store.read_failed)
        self.assertIsNotNone(self.store.last_error)


class StateStoreValidationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "state.json"
        self.store = StateStore(self.path)

    def _assert_rejected_without_writing(self, payload, *, exc=ValueError):
        with self.assertRaises(exc):
            self.store.save(payload)
        self.assertFalse(self.path.exists(), "拒绝写入时不得创建状态文件")

    def test_rejects_top_level_token_and_secret_keys(self):
        for key in (
            "token",
            "controller_token",
            "secret",
            "client_secret",
            "TOKEN",
            "Secret",
        ):
            with self.subTest(key=key):
                self._assert_rejected_without_writing(
                    {"lease_id": "lease-abc", key: "value"}
                )

    def test_rejects_nested_secret_keys(self):
        self._assert_rejected_without_writing(
            {
                "lease_id": "lease-abc",
                "engines": {"vl": {"ready": True, "token": "nested"}},
            }
        )

    def test_rejects_non_whitelisted_fields(self):
        for key in ("evil", "request_id", "full_response", "lease"):
            with self.subTest(key=key):
                self._assert_rejected_without_writing({key: "value"})

    def test_rejects_non_mapping_payload(self):
        self._assert_rejected_without_writing(
            ["lease_id", "lease-abc"], exc=TypeError
        )

    def test_rejects_non_json_serializable_values(self):
        self._assert_rejected_without_writing({"lease_id": object()})

    def test_rejection_does_not_overwrite_existing_state(self):
        self.store.save({"lease_id": "old"})
        original = self.path.read_bytes()

        with self.assertRaises(ValueError):
            self.store.save({"lease_id": "new", "secret": "leak"})

        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(self.store.load(), {"lease_id": "old"})


if __name__ == "__main__":
    unittest.main()
