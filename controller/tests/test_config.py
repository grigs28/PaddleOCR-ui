"""控制器独立配置与三重闸门测试（Task 1）。

固定要求：
- ``PADDLEOCR_CTRL_`` 前缀的独立配置，不读取 UI 的 ``.env``。
- 默认 ``ENABLED=0``、``DRY_RUN=1``、``TAKEOVER=0``。
- 只有 ``ENABLED=1, DRY_RUN=0, TAKEOVER=1`` 时 ``real_actions_allowed`` 为真。
- 未配置 token 文件路径时写操作配置不可用。
"""

import os
import sys
import tempfile
import unittest
from itertools import product
from pathlib import Path
from unittest import mock

from controller.config import ControllerSettings


class ControllerSettingsDefaultsTest(unittest.TestCase):
    """默认值必须与设计文档/任务简报一致。"""

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_defaults(self):
        settings = ControllerSettings.from_env()

        self.assertIs(settings.enabled, False)
        self.assertIs(settings.dry_run, True)
        self.assertIs(settings.takeover, False)
        self.assertEqual(settings.control_listen, "127.0.0.1:7870")
        self.assertEqual(settings.domain, "PADDLEOCR")
        self.assertEqual(settings.gpu, 0)
        self.assertEqual(settings.lease_ttl_s, 3600)
        self.assertEqual(settings.lease_wait_chunk_s, 600)
        self.assertEqual(settings.lease_wait_total_s, 9000)
        self.assertEqual(settings.idle_grace_s, 5)
        self.assertEqual(settings.activity_stale_s, 14400)
        self.assertEqual(settings.gpu_free_mb_threshold, 1024)
        self.assertEqual(settings.recovery_grace_s, 60)
        self.assertEqual(settings.warmup_hold_s, 300)
        self.assertEqual(settings.shutdown_drain_timeout_s, 10800)
        self.assertIsNone(settings.controller_token_file)

    def test_dry_run_is_safe_by_default(self):
        settings = ControllerSettings.from_env()

        self.assertFalse(settings.real_actions_allowed)
        self.assertFalse(settings.control_token_configured)
        self.assertFalse(settings.write_operations_available)


class TripleGateTest(unittest.TestCase):
    """真实动作闸门：三个开关必须同时满足。"""

    def _settings(self, enabled: bool, dry_run: bool, takeover: bool):
        env = {
            "PADDLEOCR_CTRL_ENABLED": "1" if enabled else "0",
            "PADDLEOCR_CTRL_DRY_RUN": "1" if dry_run else "0",
            "PADDLEOCR_CTRL_TAKEOVER": "1" if takeover else "0",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            return ControllerSettings.from_env()

    def test_only_all_three_enabled_allows_real_actions(self):
        for enabled, dry_run, takeover in product((True, False), repeat=3):
            with self.subTest(enabled=enabled, dry_run=dry_run, takeover=takeover):
                settings = self._settings(enabled, dry_run, takeover)
                self.assertIs(
                    settings.real_actions_allowed,
                    enabled and not dry_run and takeover,
                )

    def test_missing_token_file_keeps_write_operations_unavailable(self):
        settings = self._settings(True, False, True)

        self.assertTrue(settings.real_actions_allowed)
        self.assertFalse(settings.control_token_configured)
        self.assertFalse(settings.write_operations_available)

    def test_token_file_path_makes_write_operations_configurable(self):
        env = {
            "PADDLEOCR_CTRL_ENABLED": "1",
            "PADDLEOCR_CTRL_DRY_RUN": "0",
            "PADDLEOCR_CTRL_TAKEOVER": "1",
            "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE": "/run/paddleocr/controller.token",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = ControllerSettings.from_env()

        self.assertEqual(
            settings.controller_token_file,
            Path("/run/paddleocr/controller.token"),
        )
        self.assertTrue(settings.control_token_configured)
        self.assertTrue(settings.write_operations_available)

    def test_all_three_off_keeps_write_operations_unavailable(self):
        settings = self._settings(False, True, False)

        self.assertFalse(settings.real_actions_allowed)
        self.assertFalse(settings.write_operations_available)


class TokenFileNormalizationTest(unittest.TestCase):
    """空串/纯空白 token 路径必须归一为未配置，避免 fail-open。"""

    def _settings(self, token_value: str):
        env = {
            "PADDLEOCR_CTRL_ENABLED": "1",
            "PADDLEOCR_CTRL_DRY_RUN": "0",
            "PADDLEOCR_CTRL_TAKEOVER": "1",
            "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE": token_value,
        }
        with mock.patch.dict(os.environ, env, clear=True):
            return ControllerSettings.from_env()

    def test_empty_whitespace_and_dot_token_paths_are_unset(self):
        for value in ("", "   ", "\t", "\n", " \t\n ", ".", "./", " . ", " ./ "):
            with self.subTest(value=repr(value)):
                settings = self._settings(value)

                self.assertIsNone(settings.controller_token_file)
                self.assertFalse(settings.control_token_configured)
                # 三重闸门本身仍成立，但写操作必须因缺 token 路径而不可用。
                self.assertTrue(settings.real_actions_allowed)
                self.assertFalse(settings.write_operations_available)

    def test_valid_token_path_is_trimmed_and_kept(self):
        settings = self._settings("  /run/paddleocr/controller.token  ")

        self.assertEqual(
            settings.controller_token_file,
            Path("/run/paddleocr/controller.token"),
        )
        self.assertTrue(settings.control_token_configured)
        self.assertTrue(settings.write_operations_available)


class NumericBoundsTest(unittest.TestCase):
    """时长/比例必须有安全边界，防止误清活动或越界续租。"""

    def _settings(self, **overrides):
        env = {
            f"PADDLEOCR_CTRL_{name.upper()}": str(value)
            for name, value in overrides.items()
        }
        with mock.patch.dict(os.environ, env, clear=True):
            return ControllerSettings.from_env()

    def test_negative_and_zero_unsafe_durations_are_rejected(self):
        invalid_values = {
            "lease_ttl_s": ("0", "-1"),
            "lease_wait_total_s": ("0", "-1"),
            "lease_wait_chunk_s": ("0", "-1"),
            # 0 或负值会让所有活动立即 stale，长任务可能被误清。
            "activity_stale_s": ("0", "-1"),
            "recovery_grace_s": ("0", "-1"),
            "vl_start_timeout_s": ("0", "-1"),
            "v6_start_timeout_s": ("0", "-1"),
            # 空闲宽限至少 1 秒、上限 300 秒，不能为 0/负数。
            "idle_grace_s": ("0", "-1", "301", "1000"),
            "warmup_hold_s": ("-1",),
            "shutdown_drain_timeout_s": ("-1",),
            "gpu_free_mb_threshold": ("-1",),
            "gpu": ("-1",),
        }
        for field, values in invalid_values.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    with self.assertRaises(ValueError):
                        self._settings(**{field: value})

    def test_zero_is_allowed_for_non_idle_controls(self):
        settings = self._settings(
            warmup_hold_s="0",
            shutdown_drain_timeout_s="0",
        )

        self.assertEqual(settings.warmup_hold_s, 0)
        self.assertEqual(settings.shutdown_drain_timeout_s, 0)

    def test_idle_grace_must_be_between_one_and_three_hundred(self):
        for value in ("1", "5", "6", "15", "300"):
            with self.subTest(value=value):
                settings = self._settings(idle_grace_s=value)
                self.assertEqual(settings.idle_grace_s, int(value))

        for value in ("0", "-1", "301", "1000"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self._settings(idle_grace_s=value)

    def test_renew_at_ratio_must_be_strictly_between_zero_and_one(self):
        for value in ("0", "0.0", "1", "1.0", "-0.1", "1.5", "2"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    self._settings(renew_at_ratio=value)

        for value in ("0.01", "0.33", "0.99"):
            with self.subTest(value=value):
                settings = self._settings(renew_at_ratio=value)
                self.assertEqual(settings.renew_at_ratio, float(value))

    def test_wait_chunk_cannot_exceed_total(self):
        with self.assertRaises(ValueError):
            self._settings(lease_wait_chunk_s="601", lease_wait_total_s="600")

        settings = self._settings(
            lease_wait_chunk_s="600",
            lease_wait_total_s="600",
        )
        self.assertEqual(settings.lease_wait_chunk_s, 600)
        self.assertEqual(settings.lease_wait_total_s, 600)


class IndependentEnvTest(unittest.TestCase):
    """配置只认 PADDLEOCR_CTRL_ 前缀，不读取 UI 的 .env。"""

    def test_unprefixed_ui_style_env_is_ignored(self):
        env = {
            "ENABLED": "1",
            "DRY_RUN": "0",
            "TAKEOVER": "1",
            "CONTROL_LISTEN": "0.0.0.0:9999",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = ControllerSettings.from_env()

        self.assertFalse(settings.enabled)
        self.assertTrue(settings.dry_run)
        self.assertFalse(settings.takeover)
        self.assertEqual(settings.control_listen, "127.0.0.1:7870")

    def test_no_env_file_is_configured(self):
        self.assertIsNone(ControllerSettings.model_config.get("env_file"))

    def test_cwd_dot_env_is_not_read(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            Path(tmp_dir, ".env").write_text(
                "PADDLEOCR_CTRL_ENABLED=1\n"
                "PADDLEOCR_CTRL_DRY_RUN=0\n"
                "PADDLEOCR_CTRL_TAKEOVER=1\n",
                encoding="utf-8",
            )
            old_cwd = os.getcwd()
            os.chdir(tmp_dir)
            try:
                with mock.patch.dict(os.environ, {}, clear=True):
                    settings = ControllerSettings.from_env()
            finally:
                os.chdir(old_cwd)

        self.assertFalse(settings.enabled)
        self.assertTrue(settings.dry_run)
        self.assertFalse(settings.takeover)

    def test_prefixed_env_overrides_defaults(self):
        env = {
            "PADDLEOCR_CTRL_CONTROL_LISTEN": "127.0.0.1:7999",
            "PADDLEOCR_CTRL_IDLE_GRACE_S": "3",
            "PADDLEOCR_CTRL_ACTIVITY_STALE_S": "12000",
            "PADDLEOCR_CTRL_GPU_FREE_MB_THRESHOLD": "2048",
            "PADDLEOCR_CTRL_RECOVERY_GRACE_S": "30",
            "PADDLEOCR_CTRL_WARMUP_HOLD_S": "120",
            "PADDLEOCR_CTRL_SHUTDOWN_DRAIN_TIMEOUT_S": "7200",
            "PADDLEOCR_CTRL_RENEW_AT_RATIO": "0.5",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = ControllerSettings.from_env()

        self.assertEqual(settings.control_listen, "127.0.0.1:7999")
        self.assertEqual(settings.idle_grace_s, 3)
        self.assertEqual(settings.activity_stale_s, 12000)
        self.assertEqual(settings.gpu_free_mb_threshold, 2048)
        self.assertEqual(settings.recovery_grace_s, 30)
        self.assertEqual(settings.warmup_hold_s, 120)
        self.assertEqual(settings.shutdown_drain_timeout_s, 7200)
        self.assertEqual(settings.renew_at_ratio, 0.5)


class ImportIsolationTest(unittest.TestCase):
    """控制器模块不得拉入 UI 后端。"""

    def test_controller_import_does_not_load_backend_modules(self):
        import controller  # noqa: F401
        import controller.activity  # noqa: F401
        import controller.config  # noqa: F401
        import controller.state  # noqa: F401

        for module_name in (
            "backend.database",
            "backend.main",
            "backend.services.task_engine",
        ):
            with self.subTest(module=module_name):
                self.assertNotIn(module_name, sys.modules)


if __name__ == "__main__":
    unittest.main()
