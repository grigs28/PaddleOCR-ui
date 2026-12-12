"""控制器隔离、入口与部署交付物静态检查（Task 4）。

固定要求：

- import controller（含 api/__main__）不得加载任何 ``backend.*`` 模块。
- controller 包内源码不得 import backend。
- deploy 下的 systemd/env/watchdog 交付物存在且使用独立 venv，不引用 UI
  compose；默认三闸门、端口 7870、``PADDLEOCR_CTRL_`` 前缀、VL/v6 容器与
  健康端口均可配置；示例不含真实 token。
- watchdog 只停受管容器：不得 acquire/release，不得 docker.start；P1/DRY_RUN
  只记录。
- 入口显式 startup_reconcile + tick，SIGTERM/SIGINT 优雅停止，flock 单实例。
"""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from controller.__main__ import (
    ConfigError,
    build_engine_specs,
    build_runtime,
    main as entry_main,
    parse_listen,
)
from controller.config import ControllerSettings
from controller.recovery import RecoveryLock

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTROLLER_DIR = REPO_ROOT / "controller"
DEPLOY_DIR = REPO_ROOT / "deploy"

SERVICE_FILE = DEPLOY_DIR / "paddleocr-controller.service"
ENV_EXAMPLE = DEPLOY_DIR / "paddleocr-controller.env.example"
WATCHDOG_PY = DEPLOY_DIR / "paddleocr-controller-watchdog.py"
WATCHDOG_SERVICE = DEPLOY_DIR / "paddleocr-controller-watchdog.service"
WATCHDOG_TIMER = DEPLOY_DIR / "paddleocr-controller-watchdog.timer"
ENTRY_FILE = CONTROLLER_DIR / "__main__.py"
API_FILE = CONTROLLER_DIR / "api.py"

SECRET_PATTERNS = (
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"\bak_[A-Za-z0-9]{10,}"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{10,}"),
    re.compile(r"(?i)^PADDLEOCR_CTRL_(CONTROLLER|CENTER|AGENT)_TOKEN=[^/\s]"),
)


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


class ImportIsolationTest(unittest.TestCase):
    def test_controller_import_in_fresh_process_does_not_load_backend(self) -> None:
        script = (
            "import sys\n"
            "import controller.api\n"
            "import controller.__main__\n"
            "bad = [name for name in sys.modules "
            "if name == 'backend' or name.startswith('backend.')]\n"
            "raise SystemExit(1 if bad else 0)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)

    def test_controller_sources_do_not_import_backend(self) -> None:
        for path in sorted(CONTROLLER_DIR.glob("*.py")):
            with self.subTest(path=path.name):
                tree = ast.parse(_read(path), filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        modules = [alias.name for alias in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        modules = [node.module or ""]
                    else:
                        continue
                    for module in modules:
                        self.assertFalse(
                            module == "backend"
                            or module.startswith("backend."),
                            f"{path.name} import backend: {module}",
                        )


class ApiRouteShapeTest(unittest.TestCase):
    def test_api_has_unprefixed_routes(self) -> None:
        source = _read(API_FILE)

        self.assertIn('"/health"', source)
        self.assertIn('"/status"', source)
        self.assertIn('"/ensure"', source)
        self.assertIn('"/touch"', source)
        self.assertIn('"/warmup"', source)
        self.assertIn('"/release"', source)
        self.assertNotIn('"/api/', source)


class DeployFileTest(unittest.TestCase):
    def test_all_deploy_artifacts_exist(self) -> None:
        for path in (
            SERVICE_FILE,
            ENV_EXAMPLE,
            WATCHDOG_PY,
            WATCHDOG_SERVICE,
            WATCHDOG_TIMER,
        ):
            with self.subTest(path=path.name):
                self.assertTrue(path.is_file(), f"缺少 {path}")

    def test_controller_service_uses_independent_venv_and_restarts(self) -> None:
        source = _read(SERVICE_FILE)

        self.assertIn("Restart=always", source)
        self.assertIn("EnvironmentFile=", source)
        self.assertIn("RuntimeDirectoryPreserve=yes", source)
        self.assertIn(
            "/opt/paddleocr-controller/.venv/bin/python -m controller", source
        )
        self.assertIn("WorkingDirectory=/opt/paddleocr-controller", source)
        self.assertNotIn("0.0.0.0", source)
        self.assertNotIn("docker compose", source)
        self.assertNotIn("docker-compose", source)
        self.assertNotIn("PaddleOCR-ui", source)
        self.assertNotIn("/opt/webapp", source)

    def test_env_example_defaults_are_fail_closed_and_loopback_only(self) -> None:
        source = _read(ENV_EXAMPLE)

        self.assertIn("PADDLEOCR_CTRL_ENABLED=0", source)
        self.assertIn("PADDLEOCR_CTRL_DRY_RUN=1", source)
        self.assertIn("PADDLEOCR_CTRL_TAKEOVER=0", source)
        self.assertIn(
            "PADDLEOCR_CTRL_CONTROL_LISTEN=127.0.0.1:7870", source
        )
        self.assertNotIn("PADDLEOCR_CTRL_CONTROL_LISTEN=0.0.0.0", source)

    def test_env_example_configures_vl_and_v6_from_prefixed_env(self) -> None:
        source = _read(ENV_EXAMPLE)

        for key in (
            "PADDLEOCR_CTRL_VL_CONTAINERS=",
            "PADDLEOCR_CTRL_VL_HEALTH_PORTS=",
            "PADDLEOCR_CTRL_V6_CONTAINERS=",
            "PADDLEOCR_CTRL_V6_HEALTH_PORTS=",
            "PADDLEOCR_CTRL_AGENT_URL=",
            "PADDLEOCR_CTRL_CENTER_URL=",
            "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE=",
            "PADDLEOCR_CTRL_WATCHDOG_STATUS_URL=http://127.0.0.1:7870/status",
        ):
            with self.subTest(key=key):
                self.assertIn(key, source)

        self.assertNotIn("PADDLEOCR_CTRL_WATCHDOG_HEALTH_URL", source)

        # 默认保留旧 v6 名称/端口，同时以注释给出新名称/端口的可配置方式，
        # 不能在代码里只硬编码其中一种。
        self.assertIn("paddleocr-gpu", source)
        self.assertIn("5561", source)
        self.assertIn("paddleocr-v6", source)
        self.assertIn("7861", source)
        self.assertIn("PADDLEOCR_CTRL_VL_CONTAINERS=paddle-vlm-server,paddle-vl18", source)

    def test_env_example_contains_no_real_token(self) -> None:
        source = _read(ENV_EXAMPLE)

        for line in source.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            for pattern in SECRET_PATTERNS:
                with self.subTest(line=stripped, pattern=pattern.pattern):
                    self.assertIsNone(pattern.search(stripped))

    def test_watchdog_only_stops_managed_containers(self) -> None:
        source = _read(WATCHDOG_PY)
        lowered = source.lower()

        self.assertNotIn("acquire", lowered)
        self.assertNotIn("release", lowered)
        self.assertIn("docker.stop", lowered)
        self.assertNotIn("docker.start", lowered)
        self.assertIn("PADDLEOCR_CTRL_VL_CONTAINERS", source)
        self.assertIn("PADDLEOCR_CTRL_V6_CONTAINERS", source)
        self.assertIn("DRY_RUN", source)
        self.assertIn("real_actions_allowed", source)
        self.assertIn("127.0.0.1", source)
        self.assertIn("/status", source)
        self.assertIn("X-Controller-Token", source)
        self.assertNotIn("/health", source)
        self.assertIn("listener_check", source)
        self.assertIn("expected_uid", source)
        self.assertIn("redirect", lowered)

    def test_watchdog_service_does_not_remove_controller_runtime_dir(self) -> None:
        service = _read(WATCHDOG_SERVICE)
        controller = _read(SERVICE_FILE)

        self.assertNotIn("RuntimeDirectory", service)
        self.assertIn("RuntimeDirectoryPreserve=yes", controller)

    def test_watchdog_units_are_independent_and_periodic(self) -> None:
        service = _read(WATCHDOG_SERVICE)
        timer = _read(WATCHDOG_TIMER)

        self.assertIn("EnvironmentFile=", service)
        self.assertIn(
            "/opt/paddleocr-controller/.venv/bin/python "
            "/opt/paddleocr-controller/deploy/paddleocr-controller-watchdog.py",
            service,
        )
        self.assertIn("WorkingDirectory=/opt/paddleocr-controller", service)
        self.assertRegex(
            service,
            r"(?m)^Environment=.*PYTHONPATH=/opt/paddleocr-controller",
        )
        self.assertIn(
            "ReadWritePaths=/run/paddleocr-controller", service
        )
        self.assertNotIn("docker compose", service)
        self.assertNotIn("PaddleOCR-ui", service)
        self.assertIn("OnUnitActiveSec=", timer)
        self.assertIn("Unit=paddleocr-controller-watchdog.service", timer)

    def test_watchdog_imports_and_starts_from_unit_working_directory(self) -> None:
        """按 unit 的 WorkingDirectory/PYTHONPATH 启动，而非仓库根目录。"""

        service = _read(WATCHDOG_SERVICE)
        working_dir = re.search(
            r"(?m)^WorkingDirectory=(\S+)$", service
        )
        pythonpath = re.search(
            r"(?m)^Environment=.*PYTHONPATH=(\S+)$", service
        )
        self.assertIsNotNone(working_dir)
        self.assertIsNotNone(pythonpath)

        with tempfile.TemporaryDirectory() as tmp_dir:
            staging = Path(tmp_dir)
            (staging / "deploy").mkdir()
            os.symlink(
                CONTROLLER_DIR, staging / "controller", target_is_directory=True
            )
            os.symlink(
                WATCHDOG_PY, staging / "deploy" / WATCHDOG_PY.name
            )
            env = {
                key: value
                for key, value in os.environ.items()
                if not key.startswith("PADDLEOCR_CTRL_")
            }
            env["PYTHONPATH"] = str(staging)
            env.pop("PYTHONHOME", None)
            result = subprocess.run(
                [
                    sys.executable,
                    str(staging / "deploy" / WATCHDOG_PY.name),
                ],
                cwd=staging,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )

        # 无控制 token 时按安全策略退出 1；关键是 imports 成功。
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertNotIn("ModuleNotFoundError", result.stderr)
        self.assertNotIn("ImportError", result.stderr)
        self.assertIn("controller token file", result.stderr)


class EnabledRuntimeCredentialTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _write(self, name: str, mode: int = 0o600) -> Path:
        path = self.tmp / name
        path.write_text("credential-token\n", encoding="utf-8")
        os.chmod(path, mode)
        return path

    def _settings(self) -> ControllerSettings:
        return ControllerSettings(enabled=True, dry_run=True, takeover=False)

    def _env(self, center_token: Path, agent_token: Path) -> dict[str, str]:
        return {
            "PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443",
            "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            "PADDLEOCR_CTRL_CENTER_TOKEN_FILE": str(center_token),
            "PADDLEOCR_CTRL_AGENT_TOKEN_FILE": str(agent_token),
            "PADDLEOCR_CTRL_STATE_FILE": str(self.tmp / "state.json"),
            "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(self.tmp / "recovery.lock"),
            "PADDLEOCR_CTRL_LOCK_FILE": str(self.tmp / "controller.lock"),
            "PADDLEOCR_CTRL_TAKEOVER_OK_FILE": str(self.tmp / "takeover.ok"),
        }

    def test_enabled_runtime_requires_configured_credentials(self) -> None:
        with self.assertRaises(ConfigError):
            build_runtime(
                self._settings(),
                {
                    "PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443",
                    "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
                },
            )

    def test_enabled_runtime_rejects_insecure_credentials(self) -> None:
        good = self._write("good.token")
        bad_mode = self._write("bad-mode.token", mode=0o644)
        target = self._write("target.token")
        link = self.tmp / "link.token"
        os.symlink(target, link)

        scenarios = (
            (bad_mode, good, "center non-0600"),
            (good, bad_mode, "agent non-0600"),
            (link, good, "center symlink"),
            (good, link, "agent symlink"),
            ("/tmp/../etc/passwd", good, "center traversal"),
            (good, "/", "agent root path"),
        )
        for center, agent, name in scenarios:
            with self.subTest(scenario=name):
                env = self._env(center, agent)
                with self.assertRaises(ConfigError):
                    build_runtime(self._settings(), env)

    def test_valid_credentials_build_runtime(self) -> None:
        center = self._write("center.token")
        agent = self._write("agent.token")

        async def scenario() -> None:
            runtime = build_runtime(
                self._settings(), self._env(center, agent)
            )
            try:
                self.assertIsNotNone(runtime.service)
                self.assertIsNotNone(runtime.lease)
                self.assertIsNotNone(runtime.agent)
            finally:
                await runtime.aclose()
                await runtime.service.aclose()

        asyncio.run(scenario())

    def test_enabled_startup_exits_2_on_invalid_credentials(self) -> None:
        good = self._write("good.token")
        bad = self._write("bad.token", mode=0o644)
        env = {
            "PADDLEOCR_CTRL_ENABLED": "1",
            "PADDLEOCR_CTRL_DRY_RUN": "1",
            "PADDLEOCR_CTRL_TAKEOVER": "0",
            "PADDLEOCR_CTRL_CONTROL_LISTEN": "127.0.0.1:7870",
            "PADDLEOCR_CTRL_CENTER_URL": "https://127.0.0.1:8443",
            "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            "PADDLEOCR_CTRL_CENTER_TOKEN_FILE": str(bad),
            "PADDLEOCR_CTRL_AGENT_TOKEN_FILE": str(good),
            "PADDLEOCR_CTRL_LOCK_FILE": str(self.tmp / "controller.lock"),
            "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                self.tmp / "recovery.lock"
            ),
            "PADDLEOCR_CTRL_STATE_FILE": str(self.tmp / "state.json"),
        }
        root = logging.getLogger()
        handlers = root.handlers[:]
        level = root.level
        logging.disable(logging.CRITICAL)
        try:
            with mock.patch.dict(os.environ, env, clear=True):
                rc = entry_main()
        finally:
            logging.disable(logging.NOTSET)
            root.handlers[:] = handlers
            root.setLevel(level)

        self.assertEqual(rc, 2)

    def test_recovery_lock_is_exclusive_and_separate_from_instance_lock(
        self,
    ) -> None:
        path = self.tmp / "recovery.lock"
        first = RecoveryLock(path)
        second = RecoveryLock(path)
        self.assertTrue(first.try_hold())
        self.assertTrue(first.try_hold())  # 同实例重入
        self.assertFalse(second.try_hold())
        first.drop()  # 只减少重入计数，不得提前释放
        self.assertFalse(second.try_hold())
        self.assertTrue(first.held)
        first.drop()
        self.assertFalse(first.held)
        self.assertTrue(second.try_hold())
        second.drop()

        from controller.__main__ import DEFAULT_LOCK_FILE, DEFAULT_RECOVERY_LOCK_FILE

        self.assertNotEqual(DEFAULT_LOCK_FILE, DEFAULT_RECOVERY_LOCK_FILE)

    def test_recovery_lock_distinguishes_busy_from_unavailable(self) -> None:
        path = self.tmp / "recovery.lock"
        holder = RecoveryLock(path)
        contender = RecoveryLock(path)
        self.assertTrue(holder.try_hold())
        self.assertFalse(contender.try_hold())
        self.assertEqual(contender.last_error, "busy")
        holder.drop()

        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        unavailable = RecoveryLock(blocker / "recovery.lock")
        self.assertFalse(unavailable.try_hold())
        self.assertEqual(unavailable.last_error, "unavailable")


def _load_watchdog_module():
    spec = importlib.util.spec_from_file_location(
        "controller_watchdog_under_test", WATCHDOG_PY
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _request_header(request, name: str) -> str | None:
    for key, value in request.header_items():
        if key.lower() == name.lower():
            return value
    return None


class WatchdogSecurityTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.wd = _load_watchdog_module()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self._root = logging.getLogger()
        self._root_handlers = self._root.handlers[:]
        self._root_level = self._root.level
        logging.disable(logging.CRITICAL)

    def tearDown(self) -> None:
        logging.disable(logging.NOTSET)
        self._root.handlers[:] = self._root_handlers
        self._root.setLevel(self._root_level)

    def test_loopback_url_is_exact(self) -> None:
        self.assertEqual(
            self.wd.parse_loopback_url(
                "http://127.0.0.1:7870/status", expected_path="/status"
            ),
            ("127.0.0.1", 7870),
        )
        for value in (
            "http://0.0.0.0:7870/status",
            "https://127.0.0.1:7870/status",
            "http://localhost:7870/status",
            "http://127.0.0.1:7870/health",
            "http://127.0.0.1:7870/status?x=1",
            "http://127.0.0.1:7870/status#fragment",
            "http://user@127.0.0.1:7870/status",
            "http://127.0.0.1/status",
            "http://127.0.0.1:7870",
        ):
            with self.subTest(value=value):
                self.assertIsNone(
                    self.wd.parse_loopback_url(value, expected_path="/status")
                )

    def test_agent_base_url_is_normalized_without_double_path(self) -> None:
        expected = (
            "127.0.0.1",
            5578,
            "http://127.0.0.1:5578",
        )
        for value in (
            "http://127.0.0.1:5578",
            "http://127.0.0.1:5578/",
            "http://127.0.0.1:5578/agent/exec",
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    self.wd.parse_loopback_base_url(value), expected
                )
                self.assertEqual(
                    self.wd.agent_exec_url(value),
                    "http://127.0.0.1:5578/agent/exec",
                )

        for value in (
            "http://0.0.0.0:5578",
            "https://127.0.0.1:5578",
            "http://localhost:5578",
            "http://127.0.0.1:5578/other",
            "http://127.0.0.1:5578/agent/exec?x=1",
            "http://user@127.0.0.1:5578",
            "http://127.0.0.1/agent/exec",
        ):
            with self.subTest(value=value):
                self.assertIsNone(self.wd.parse_loopback_base_url(value))

    def test_status_probe_refuses_untrusted_listener_before_sending_token(self) -> None:
        url = "http://127.0.0.1:7870/status"
        called: list = []

        def opener(request):
            called.append(request)
            return 200, json.dumps(
                {"controller": "paddleocr-controller", "state": "ready"}
            ).encode()

        for identity in (None, {}, {"uid": 1000, "pid": 1}, {"uid": True}):
            with self.subTest(identity=identity):
                called.clear()
                self.assertFalse(
                    self.wd.control_plane_ok(
                        url,
                        "SECRET-TOKEN",
                        listener_check=lambda host, port: identity,
                        open_request=opener,
                    )
                )
                self.assertEqual(called, [])

    def test_status_probe_sends_token_only_after_identity_and_rejects_bad_states(
        self,
    ) -> None:
        url = "http://127.0.0.1:7870/status"
        requests: list = []

        def opener(request):
            requests.append(request)
            return 200, json.dumps(
                {"controller": "paddleocr-controller", "state": "ready"}
            ).encode()

        self.assertTrue(
            self.wd.control_plane_ok(
                url,
                "SECRET-TOKEN",
                listener_check=lambda host, port: {"uid": 0, "pid": 1},
                open_request=opener,
            )
        )
        self.assertEqual(
            _request_header(requests[0], "X-Controller-Token"), "SECRET-TOKEN"
        )

        for state in ("error", "lease_lost"):
            with self.subTest(state=state):

                def opener_bad(request, value=state):
                    return 200, json.dumps(
                        {
                            "controller": "paddleocr-controller",
                            "state": value,
                        }
                    ).encode()

                self.assertFalse(
                    self.wd.control_plane_ok(
                        url,
                        "SECRET-TOKEN",
                        listener_check=lambda host, port: {
                            "uid": 0,
                            "pid": 1,
                        },
                        open_request=opener_bad,
                    )
                )

    def test_agent_stop_refuses_untrusted_listener(self) -> None:
        called: list = []

        def opener(request):
            called.append(request)
            return 200, b'{"ok": true}'

        for identity in (None, {"uid": 1000, "pid": 1}):
            with self.subTest(identity=identity):
                called.clear()
                self.assertFalse(
                    self.wd.stop_managed_container(
                        "http://127.0.0.1:5578",
                        "AGENT-TOKEN",
                        "vl-a",
                        listener_check=lambda host, port: identity,
                        open_request=opener,
                    )
                )
                self.assertEqual(called, [])

    def test_agent_stop_sends_token_only_after_identity(self) -> None:
        requests: list = []

        def opener(request):
            requests.append(request)
            return 200, b'{"ok": true}'

        self.assertTrue(
            self.wd.stop_managed_container(
                "http://127.0.0.1:5578",
                "AGENT-TOKEN",
                "vl-a",
                listener_check=lambda host, port: {"uid": 0, "pid": 1},
                open_request=opener,
            )
        )
        self.assertEqual(
            requests[0].full_url, "http://127.0.0.1:5578/agent/exec"
        )
        self.assertNotIn("//agent/exec", requests[0].full_url)
        self.assertEqual(
            _request_header(requests[0], "X-Agent-Token"), "AGENT-TOKEN"
        )
        self.assertEqual(
            json.loads(requests[0].data.decode())["container"], "vl-a"
        )

    def test_redirect_handler_refuses_redirects(self) -> None:
        handler = self.wd._NoRedirectHandler()
        self.assertIsNone(
            handler.redirect_request(
                None, None, 302, "Found", {}, "http://127.0.0.1:1/"
            )
        )

    def test_default_open_uses_short_control_and_long_agent_timeouts(
        self,
    ) -> None:
        recorded: list[tuple[str, float]] = []

        def fake_default(request, timeout_s):
            recorded.append((request.full_url, timeout_s))
            if request.full_url.endswith("/status"):
                return 200, json.dumps(
                    {"controller": "paddleocr-controller", "state": "ready"}
                ).encode()
            return 200, b'{"ok": true}'

        with mock.patch.object(self.wd, "_default_open", fake_default):
            self.assertTrue(
                self.wd.control_plane_ok(
                    "http://127.0.0.1:7870/status",
                    "SECRET-TOKEN",
                    listener_check=lambda host, port: {"uid": 0, "pid": 1},
                )
            )
            self.assertTrue(
                self.wd.stop_managed_container(
                    "http://127.0.0.1:5578",
                    "AGENT-TOKEN",
                    "vl-a",
                    listener_check=lambda host, port: {"uid": 0, "pid": 1},
                )
            )

        self.assertEqual(recorded[0][1], self.wd.CONTROL_TIMEOUT_S)
        self.assertEqual(recorded[1][1], self.wd.AGENT_TIMEOUT_S)
        self.assertGreaterEqual(self.wd.AGENT_TIMEOUT_S, 10)
        self.assertLess(self.wd.CONTROL_TIMEOUT_S, self.wd.AGENT_TIMEOUT_S)

    def test_main_uses_shared_agent_base_url_without_double_path(self) -> None:
        control = self.tmp / "controller.token"
        control.write_text("CONTROL-TOKEN\n", encoding="utf-8")
        os.chmod(control, 0o600)
        agent = self.tmp / "agent.token"
        agent.write_text("AGENT-TOKEN\n", encoding="utf-8")
        os.chmod(agent, 0o600)
        urls: list[str] = []

        def opener(request):
            urls.append(request.full_url)
            if request.full_url.endswith("/status"):
                return 503, b"{}"
            return 200, b'{"ok": true}'

        rc = self.wd.main(
            {
                "PADDLEOCR_CTRL_ENABLED": "1",
                "PADDLEOCR_CTRL_DRY_RUN": "0",
                "PADDLEOCR_CTRL_TAKEOVER": "1",
                "PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD": "1",
                "PADDLEOCR_CTRL_WATCHDOG_INTERVAL_S": "1",
                "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE": str(control),
                "PADDLEOCR_CTRL_AGENT_TOKEN_FILE": str(agent),
                "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                    self.tmp / "recovery.lock"
                ),
                "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
                "PADDLEOCR_CTRL_VL_CONTAINERS": "vl-a",
                "PADDLEOCR_CTRL_V6_CONTAINERS": "v6-a",
            },
            listener_check=lambda host, port: {"uid": 0, "pid": 1},
            open_request=opener,
        )

        self.assertEqual(rc, 0)
        agent_urls = [url for url in urls if url.endswith("/agent/exec")]
        self.assertEqual(
            agent_urls,
            ["http://127.0.0.1:5578/agent/exec"] * 2,
        )
        self.assertFalse(any("//agent/exec" in url for url in urls))

    def test_main_reports_unavailable_recovery_lock_not_busy(self) -> None:
        control = self.tmp / "controller.token"
        control.write_text("CONTROL-TOKEN\n", encoding="utf-8")
        os.chmod(control, 0o600)
        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")

        rc = self.wd.main(
            {
                "PADDLEOCR_CTRL_ENABLED": "1",
                "PADDLEOCR_CTRL_DRY_RUN": "0",
                "PADDLEOCR_CTRL_TAKEOVER": "1",
                "PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD": "1",
                "PADDLEOCR_CTRL_WATCHDOG_INTERVAL_S": "1",
                "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE": str(control),
                "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
                "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                    blocker / "recovery.lock"
                ),
            },
            listener_check=lambda host, port: {"uid": 0, "pid": 1},
            open_request=lambda request: (503, b"{}"),
        )

        self.assertEqual(rc, 1)

    def test_dry_run_logs_only_and_never_calls_agent(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)
        requests: list = []

        def opener(request):
            requests.append(request)
            return 503, b"{}"

        rc = self.wd.main(
            {
                "PADDLEOCR_CTRL_ENABLED": "1",
                "PADDLEOCR_CTRL_DRY_RUN": "1",
                "PADDLEOCR_CTRL_TAKEOVER": "0",
                "PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD": "1",
                "PADDLEOCR_CTRL_WATCHDOG_INTERVAL_S": "1",
                "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE": str(token),
                "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                    self.tmp / "recovery.lock"
                ),
                "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            },
            listener_check=lambda host, port: {"uid": 0, "pid": 1},
            open_request=opener,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(len(requests), 1)

    def test_insecure_control_token_aborts_without_requests(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o644)
        requests: list = []

        rc = self.wd.main(
            {
                "PADDLEOCR_CTRL_ENABLED": "1",
                "PADDLEOCR_CTRL_DRY_RUN": "0",
                "PADDLEOCR_CTRL_TAKEOVER": "1",
                "PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD": "1",
                "PADDLEOCR_CTRL_WATCHDOG_INTERVAL_S": "1",
                "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE": str(token),
                "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                    self.tmp / "recovery.lock"
                ),
                "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            },
            listener_check=lambda host, port: {"uid": 0, "pid": 1},
            open_request=lambda request: requests.append(request) or (503, b"{}"),
        )

        self.assertEqual(rc, 1)
        self.assertEqual(requests, [])


class EntryPointTest(unittest.TestCase):
    def test_only_loopback_7870_is_accepted(self) -> None:
        self.assertEqual(
            parse_listen("127.0.0.1:7870"), ("127.0.0.1", 7870)
        )

        for value in (
            "0.0.0.0:7870",
            "192.168.0.71:7870",
            "localhost:7870",
            "::1:7870",
            "[::1]:7870",
            "127.0.0.1:7871",
            "127.0.0.1",
            "",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError):
                    parse_listen(value)

    def test_engine_specs_allow_vl_and_both_v6_forms_from_env(self) -> None:
        settings = ControllerSettings()

        defaults = build_engine_specs(settings, {})
        self.assertEqual(
            defaults["vl"].containers, ("paddle-vlm-server", "paddle-vl18")
        )
        self.assertEqual(defaults["vl"].health_ports, (7862, 8118))
        self.assertEqual(defaults["v6"].containers, ("paddleocr-gpu",))
        self.assertEqual(defaults["v6"].health_ports, (5561,))

        overridden = build_engine_specs(
            settings,
            {
                "PADDLEOCR_CTRL_VL_CONTAINERS": "vl-a, vl-b",
                "PADDLEOCR_CTRL_VL_HEALTH_PORTS": "9001,9002",
                "PADDLEOCR_CTRL_V6_CONTAINERS": "paddleocr-v6",
                "PADDLEOCR_CTRL_V6_HEALTH_PORTS": "7861",
            },
        )
        self.assertEqual(overridden["vl"].containers, ("vl-a", "vl-b"))
        self.assertEqual(overridden["vl"].health_ports, (9001, 9002))
        self.assertEqual(overridden["v6"].containers, ("paddleocr-v6",))
        self.assertEqual(overridden["v6"].health_ports, (7861,))

    def test_entrypoint_has_single_instance_signals_and_lifecycle(self) -> None:
        source = _read(ENTRY_FILE)

        self.assertIn("flock", source)
        self.assertIn("SIGTERM", source)
        self.assertIn("SIGINT", source)
        self.assertIn("startup_reconcile", source)
        self.assertIn("start_startup", source)
        self.assertIn("tick", source)
        self.assertIn("shutdown", source)
        self.assertIn("aclose", source)
        self.assertIn("asyncio.run", source)

    def test_entrypoint_rejects_non_loopback_listen(self) -> None:
        source = _read(ENTRY_FILE)

        # 强制 127.0.0.1:7870，显式拒绝 0.0.0.0 与其它 host。
        self.assertIn("127.0.0.1", source)
        self.assertIn("7870", source)
        self.assertIn("0.0.0.0", source)


if __name__ == "__main__":
    unittest.main()
