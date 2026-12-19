"""PA 新增配置与多卡运行时装配测试。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from controller.__main__ import ConfigError, build_runtime
from controller.config import ControllerSettings
from controller.multicard import MultiCardService
from controller.pa_heartbeat import HeartbeatLoop
from controller.pa_ingress import PaIngress


def make_settings(**overrides) -> ControllerSettings:
    values = {
        "enabled": True,
        "dry_run": False,
        "takeover": True,
        "controller_token_file": "/etc/paddleocr/controller.token",
    }
    values.update(overrides)
    return ControllerSettings(**values)


class PaSettingsTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {}, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_defaults_keep_pa_disabled_and_heartbeat_5s(self):
        settings = ControllerSettings.from_env()
        self.assertEqual(settings.ingress_listen, "")
        self.assertEqual(settings.heartbeat_interval_s, 5.0)
        self.assertEqual(settings.placement_wait_s, 600.0)
        self.assertEqual(settings.ingress_timeout_s, 3600.0)
        self.assertEqual(settings.idle_grace_s, 5)

    def test_env_parses_new_fields(self):
        env = {
            "PADDLEOCR_CTRL_INGRESS_LISTEN": "0.0.0.0:5562",
            "PADDLEOCR_CTRL_HEARTBEAT_INTERVAL_S": "2.5",
            "PADDLEOCR_CTRL_PLACEMENT_WAIT_S": "120",
            "PADDLEOCR_CTRL_INGRESS_TIMEOUT_S": "1800",
            "PADDLEOCR_CTRL_IDLE_GRACE_S": "15",
        }
        with mock.patch.dict(os.environ, env, clear=True):
            settings = ControllerSettings.from_env()
        self.assertEqual(settings.ingress_listen, "0.0.0.0:5562")
        self.assertEqual(settings.heartbeat_interval_s, 2.5)
        self.assertEqual(settings.placement_wait_s, 120.0)
        self.assertEqual(settings.ingress_timeout_s, 1800.0)
        self.assertEqual(settings.idle_grace_s, 15)

    def test_invalid_ingress_and_intervals_rejected(self):
        bad_values = {
            "PADDLEOCR_CTRL_INGRESS_LISTEN": (
                "5562",
                "0.0.0.0:0",
                "0.0.0.0:70000",
                "bad host:5562",
                "http://127.0.0.1:5562",
                "[::1:5562",
                "[a:b]:5562",
                "[bad]:5562",
            ),
            "PADDLEOCR_CTRL_HEARTBEAT_INTERVAL_S": ("0", "-1", "nan"),
            "PADDLEOCR_CTRL_PLACEMENT_WAIT_S": ("0", "-1", "inf"),
            "PADDLEOCR_CTRL_INGRESS_TIMEOUT_S": ("0", "-1"),
        }
        for key, values in bad_values.items():
            for value in values:
                with self.subTest(key=key, value=value):
                    with mock.patch.dict(
                        os.environ, {key: value}, clear=True
                    ):
                        with self.assertRaises(ValueError):
                            ControllerSettings.from_env()

    def test_task_hint_config_default_unchanged(self):
        settings = make_settings()
        self.assertEqual(settings.domain, "PADDLEOCR")


class RuntimeWiringTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.cards_file = self.tmp / "cards.json"
        self.cards_file.write_text(
            json.dumps(
                {
                    "front": {
                        "vl": {"listen": "127.0.0.1:7862"},
                        "v6": {"listen": "127.0.0.1:5561"},
                    },
                    "cards": {
                        "0": {
                            "vl": {
                                "containers": ["paddle-vlm-server-0"],
                                "health_urls": [
                                    "http://127.0.0.1:17862/health"
                                ],
                                "upstream": "http://127.0.0.1:17862",
                            },
                            "v6": {
                                "containers": ["paddleocr-gpu-0"],
                                "health_urls": [
                                    "http://127.0.0.1:15561/health"
                                ],
                                "upstream": "http://127.0.0.1:15561",
                            },
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        os.chmod(self.cards_file, 0o600)
        self.center_token = self._write_secret("center.token")
        self.agent_token = self._write_secret("agent.token")

    def _write_secret(self, name: str) -> Path:
        path = self.tmp / name
        path.write_text("credential-token\n", encoding="utf-8")
        os.chmod(path, 0o600)
        return path

    def _env(self) -> dict[str, str]:
        return {
            "PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443",
            "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            "PADDLEOCR_CTRL_CENTER_TOKEN_FILE": str(self.center_token),
            "PADDLEOCR_CTRL_AGENT_TOKEN_FILE": str(self.agent_token),
            "PADDLEOCR_CTRL_STATE_FILE": str(self.tmp / "state.json"),
            "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                self.tmp / "recovery.lock"
            ),
            "PADDLEOCR_CTRL_TAKEOVER_OK_FILE": str(self.tmp / "takeover.ok"),
        }

    def _settings(self, **overrides) -> ControllerSettings:
        values = {
            "enabled": True,
            "dry_run": True,
            "takeover": False,
            "multicard": True,
            "card_specs_file": self.cards_file,
            "heartbeat_interval_s": 7.0,
        }
        values.update(overrides)
        return ControllerSettings(**values)

    def test_multicard_builds_heartbeat_and_optional_ingress(self):
        async def scenario():
            runtime = build_runtime(self._settings(), self._env())
            try:
                self.assertIsInstance(runtime.service, MultiCardService)
                self.assertIsInstance(runtime.heartbeat, HeartbeatLoop)
                self.assertEqual(runtime.heartbeat.interval_s, 7.0)
                self.assertIsNone(runtime.ingress)
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

            runtime = build_runtime(
                self._settings(ingress_listen="127.0.0.1:5562"),
                self._env(),
            )
            try:
                self.assertIsInstance(runtime.ingress, PaIngress)
                self.assertEqual(runtime.ingress.listen, ("127.0.0.1", 5562))
                self.assertFalse(runtime.ingress.started)
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

    def test_legacy_mode_has_no_heartbeat_or_ingress(self):
        from controller.service import ControllerService

        async def scenario():
            settings = self._settings(
                multicard=False,
                card_specs_file=None,
                ingress_listen="127.0.0.1:5562",
            )
            runtime = build_runtime(settings, self._env())
            try:
                self.assertIsInstance(runtime.service, ControllerService)
                self.assertIsNone(runtime.heartbeat)
                self.assertIsNone(runtime.ingress)
                self.assertFalse(runtime.multicard)
            finally:
                await runtime.service.aclose()
                await runtime.aclose()

        asyncio.run(scenario())

    def test_ingress_bind_failure_is_fail_closed(self):
        async def scenario():
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.bind(("127.0.0.1", 0))
            sock.listen(1)
            port = sock.getsockname()[1]
            try:
                runtime = build_runtime(
                    self._settings(
                        ingress_listen=f"127.0.0.1:{port}"
                    ),
                    self._env(),
                )
                try:
                    with self.assertRaises(Exception):
                        await runtime.ingress.start()
                    self.assertFalse(runtime.ingress.started)
                    self.assertIsNone(runtime.ingress.address)
                finally:
                    await runtime.service.aclose()
                    await runtime.aclose()
            finally:
                sock.close()

        asyncio.run(scenario())

    def test_invalid_ingress_listen_in_build_runtime_fails_closed(self):
        async def scenario():
            # 绕过字段校验直接给非法值不应静默通过 PaIngress。
            settings = self._settings(ingress_listen="127.0.0.1:5562")
            object.__setattr__(settings, "ingress_listen", "bad")
            with self.assertRaises(ConfigError):
                build_runtime(settings, self._env())

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
