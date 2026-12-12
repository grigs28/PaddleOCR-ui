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
import errno
import importlib.util
import json
import logging
import os
import re
import select
import socket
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
from controller.__main__ import RecoveryGuard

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
            "PADDLEOCR_CTRL_AGENT_URL=http://192.168.0.71:5578",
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
        token1 = first.try_hold()
        token2 = first.try_hold()
        self.assertIsNotNone(token1)
        self.assertIsNotNone(token2)
        self.assertIsNot(first, second)
        self.assertIsNone(second.try_hold())
        self.assertEqual(second.last_error, "busy")
        self.assertTrue(first.drop(token1))  # 只释放 token1 的 acquisition
        self.assertTrue(first.held)
        self.assertFalse(second.try_hold())
        self.assertFalse(first.drop(token1))  # 重复 drop 不释放他人
        self.assertTrue(first.held)
        self.assertTrue(first.drop(token2))
        self.assertFalse(first.held)
        token3 = second.try_hold()
        self.assertIsNotNone(token3)
        second.drop(token3)

        from controller.__main__ import DEFAULT_LOCK_FILE, DEFAULT_RECOVERY_LOCK_FILE

        self.assertNotEqual(DEFAULT_LOCK_FILE, DEFAULT_RECOVERY_LOCK_FILE)

    def test_recovery_lock_distinguishes_busy_from_unavailable(self) -> None:
        path = self.tmp / "recovery.lock"
        holder = RecoveryLock(path)
        contender = RecoveryLock(path)
        holder_token = holder.try_hold()
        self.assertIsNotNone(holder_token)
        self.assertIsNone(contender.try_hold())
        self.assertEqual(contender.last_error, "busy")
        holder.drop(holder_token)

        blocker = self.tmp / "blocker"
        blocker.write_text("not a directory", encoding="utf-8")
        unavailable = RecoveryLock(blocker / "recovery.lock")
        self.assertIsNone(unavailable.try_hold())
        self.assertEqual(unavailable.last_error, "unavailable")

    def test_recovery_guard_releases_only_own_overlapping_token(self) -> None:
        lock = RecoveryLock(self.tmp / "recovery.lock")
        guard = RecoveryGuard(lock)
        contender = RecoveryLock(self.tmp / "recovery.lock")

        guard.acquire()  # startup
        guard.acquire()  # overlapping release
        self.assertEqual(lock.depth, 2)
        self.assertIsNone(contender.try_hold())
        self.assertEqual(contender.last_error, "busy")

        guard.release()  # release 完成，但 startup token 仍持有
        self.assertTrue(lock.held)
        self.assertIsNone(contender.try_hold())

        guard.release()  # startup 完成，真正释放
        self.assertFalse(lock.held)
        token = contender.try_hold()
        self.assertIsNotNone(token)
        contender.drop(token)


def _load_watchdog_module():
    spec = importlib.util.spec_from_file_location(
        "controller_watchdog_under_test", WATCHDOG_PY
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeSocket:
    def __init__(self, peer_port: int) -> None:
        self._local = ("127.0.0.1", 40000)
        self._peer = ("127.0.0.1", peer_port)

    def getsockname(self):
        return self._local

    def getpeername(self):
        return self._peer


class FakeResponse:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self, amount: int = -1) -> bytes:
        return self._body


class FakeConnection:
    """记录 connect/request/close 顺序，用于证明验证先于发送。"""

    def __init__(self, events: list, responder, host: str, port: int) -> None:
        self.events = events
        self.responder = responder
        self.host = host
        self.port = port
        self.sock = None
        self.last_request = None

    def connect(self) -> None:
        self.events.append(("connect", self.host, self.port))
        self.sock = FakeSocket(self.port)

    def request(self, method, path, body=None, headers=None) -> None:
        self.last_request = (method, path, dict(headers or {}), body)
        self.events.append(("request", method, path))

    def getresponse(self):
        method, path, headers, body = self.last_request
        status, payload = self.responder(method, path, headers, body)
        return FakeResponse(status, payload)

    def close(self) -> None:
        self.events.append(("close",))


def _factory(events: list, responder):
    """构造可注入 connection_factory，并记录 timeout/connections。"""

    connections: list[FakeConnection] = []

    def factory(host, port, timeout_s):
        events.append(("factory", host, port, timeout_s))
        connection = FakeConnection(events, responder, host, port)
        connections.append(connection)
        return connection

    factory.connections = connections
    return factory


def _identity_check(identity, events: list):
    def check(host, port, *, local_address=None, peer_address=None):
        events.append(
            ("verify", host, port, local_address, peer_address)
        )
        return identity

    return check


def _ok_responder(method, path, headers, body):
    if path == "/status":
        return 200, json.dumps(
            {"controller": "paddleocr-controller", "state": "ready"}
        ).encode()
    return 200, b'{"ok": true}'


def _startup_incomplete_responder(method, path, headers, body):
    if path == "/status":
        return 200, json.dumps(
            {
                "controller": "paddleocr-controller",
                "state": "startup_incomplete",
                "startup_pending": True,
            }
        ).encode()
    return 200, b'{"ok": true}'


def _status_responder(state, owner_verified):
    """返回指定 state/owner_verified 的 /status；其它路径视为 Agent stop 成功。"""

    def responder(method, path, headers, body):
        if path == "/status":
            return 200, json.dumps(
                {
                    "controller": "paddleocr-controller",
                    "state": state,
                    "owner_verified": owner_verified,
                }
            ).encode()
        return 200, b'{"ok": true}'

    return responder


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

    def _watchdog_env(self, control: Path, **overrides) -> dict:
        env = {
            "PADDLEOCR_CTRL_ENABLED": "1",
            "PADDLEOCR_CTRL_DRY_RUN": "0",
            "PADDLEOCR_CTRL_TAKEOVER": "1",
            "PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD": "1",
            "PADDLEOCR_CTRL_WATCHDOG_INTERVAL_S": "1",
            "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE": str(control),
            "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE": str(
                self.tmp / "recovery.lock"
            ),
            "PADDLEOCR_CTRL_AGENT_URL": "http://127.0.0.1:5578",
            "PADDLEOCR_CTRL_VL_CONTAINERS": "vl-a",
            "PADDLEOCR_CTRL_V6_CONTAINERS": "v6-a",
        }
        env.update(overrides)
        return env

    @staticmethod
    def _agent_requests(factory) -> list:
        return [
            connection.last_request
            for connection in factory.connections
            if connection.last_request
            and connection.last_request[1] == "/agent/exec"
        ]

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

    def test_production_peer_check_rejects_missing_process_info(self) -> None:
        self.assertIsNone(
            self.wd.inspect_peer_connection(
                "127.0.0.1",
                9,
                local_address=("127.0.0.1", 1),
                peer_address=("127.0.0.1", 9),
            )
        )
        self.assertIsNone(
            self.wd.inspect_peer_connection(
                "127.0.0.1",
                9,
                local_address=("192.168.0.1", 1),
                peer_address=("192.168.0.1", 9),
            )
        )
        self.assertIsNone(
            self.wd.inspect_peer_connection(
                "0.0.0.0",
                9,
                local_address=("127.0.0.1", 1),
                peer_address=("127.0.0.1", 9),
            )
        )

    def test_connection_verification_never_falls_back_to_legacy_signature(
        self,
    ) -> None:
        events: list = []
        factory = _factory(events, _ok_responder)

        def legacy_check(host, port):
            return {"uid": 0, "pid": 1}

        self.assertFalse(
            self.wd.control_plane_ok(
                "http://127.0.0.1:7870/status",
                "SECRET-TOKEN",
                listener_check=legacy_check,
                connection_factory=factory,
            )
        )
        self.assertNotIn("request", [event[0] for event in events])

    def test_recovery_lock_eagain_is_busy_eacces_is_unavailable(self) -> None:
        from controller.recovery import RecoveryLock

        lock = RecoveryLock(self.tmp / "recovery.lock")
        with mock.patch(
            "controller.recovery.fcntl.flock",
            side_effect=OSError(errno.EAGAIN, "would block"),
        ):
            self.assertIsNone(lock.try_hold())
        self.assertEqual(lock.last_error, "busy")

        lock2 = RecoveryLock(self.tmp / "recovery-2.lock")
        with mock.patch(
            "controller.recovery.fcntl.flock",
            side_effect=OSError(errno.EACCES, "permission denied"),
        ):
            self.assertIsNone(lock2.try_hold())
        self.assertEqual(lock2.last_error, "unavailable")

    def test_proc_address_key_handles_ipv4_and_ipv6(self) -> None:
        self.assertEqual(
            self.wd._proc_address_key("127.0.0.1"),
            (socket.AF_INET, "0100007F"),
        )
        self.assertEqual(
            self.wd._proc_address_key("::1"),
            (
                socket.AF_INET6,
                "00000000000000000000000001000000",
            ),
        )

    def test_inspect_peer_connection_returns_server_pid_not_client(self) -> None:
        """真实子进程监听 127.0.0.1；验证返回服务端 accepted socket 的 pid。"""

        script = (
            "import socket, sys, time\n"
            "s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)\n"
            "s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
            "s.bind(('127.0.0.1', 0))\n"
            "s.listen(1)\n"
            "print(s.getsockname()[1], flush=True)\n"
            "conn, addr = s.accept()\n"
            "print('accepted', flush=True)\n"
            "time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        client = None
        try:
            ready, _, _ = select.select([proc.stdout], [], [], 5)
            if not ready:
                self.fail(f"server did not start: {proc.stderr.read()}")
            port = int(proc.stdout.readline().strip())
            client = socket.create_connection(
                ("127.0.0.1", port), timeout=5
            )
            ready, _, _ = select.select([proc.stdout], [], [], 5)
            if not ready:
                self.fail(
                    f"server did not accept: {proc.stderr.read()}"
                )
            self.assertEqual(proc.stdout.readline().strip(), "accepted")

            local_address = client.getsockname()
            peer_address = client.getpeername()
            identity = self.wd.inspect_peer_connection(
                "127.0.0.1",
                port,
                local_address=local_address,
                peer_address=peer_address,
            )

            self.assertIsNotNone(identity, "server socket process not resolved")
            self.assertEqual(identity["pid"], proc.pid)
            self.assertNotEqual(identity["pid"], os.getpid())
        finally:
            if client is not None:
                client.close()
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

    def test_agent_base_url_is_normalized_without_double_path(self) -> None:
        local_ips = {"127.0.0.1", "192.168.0.71"}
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
                    self.wd.parse_loopback_base_url(
                        value, local_ips=local_ips
                    ),
                    expected,
                )
                self.assertEqual(
                    self.wd.agent_exec_url(value),
                    "http://127.0.0.1:5578/agent/exec",
                )

        lan = self.wd.parse_loopback_base_url(
            "http://192.168.0.71:5578", local_ips=local_ips
        )
        self.assertEqual(
            lan, ("192.168.0.71", 5578, "http://192.168.0.71:5578")
        )
        self.assertEqual(
            self.wd.agent_exec_url(
                "http://192.168.0.71:5578", local_ips=local_ips
            ),
            "http://192.168.0.71:5578/agent/exec",
        )

        for value in (
            "http://0.0.0.0:5578",
            "https://127.0.0.1:5578",
            "http://localhost:5578",
            "http://127.0.0.1:5578/other",
            "http://127.0.0.1:5578/agent/exec?x=1",
            "http://user@127.0.0.1:5578",
            "http://127.0.0.1/agent/exec",
            "http://192.168.0.72:5578",
            "http://example.com:5578",
        ):
            with self.subTest(value=value):
                self.assertIsNone(
                    self.wd.parse_loopback_base_url(
                        value, local_ips=local_ips
                    )
                )

    def test_agent_base_url_accepts_only_local_literal_ips(self) -> None:
        local_ips = {"192.168.0.71"}
        self.assertEqual(
            self.wd.parse_loopback_base_url(
                "http://192.168.0.71:5578", local_ips=local_ips
            ),
            ("192.168.0.71", 5578, "http://192.168.0.71:5578"),
        )
        self.assertIsNone(
            self.wd.parse_loopback_base_url(
                "http://192.168.0.72:5578", local_ips=local_ips
            )
        )
        self.assertIsNone(
            self.wd.parse_loopback_base_url(
                "http://agent.local:5578", local_ips=local_ips
            )
        )

    def test_local_interface_ips_use_getaddrinfo_and_ip_addr(self) -> None:
        with mock.patch.object(
            self.wd.socket,
            "getaddrinfo",
            return_value=[
                (self.wd.socket.AF_INET, 0, 0, "", ("192.168.0.71", 0)),
            ],
        ) as getaddrinfo:
            with mock.patch.object(
                self.wd.subprocess,
                "run",
                return_value=mock.Mock(
                    returncode=1, stdout=""
                ),
            ):
                ips = self.wd.local_interface_ips()
        self.assertIn("192.168.0.71", ips)
        getaddrinfo.assert_called_once()

        output = (
            "2: eth0    inet 192.168.0.71/24 brd 192.168.0.255 scope global eth0\n"
            "2: eth0    inet6 fe80::1/64 scope link\n"
        )
        with mock.patch.object(
            self.wd.socket, "getaddrinfo", side_effect=OSError
        ):
            with mock.patch.object(
                self.wd.subprocess,
                "run",
                return_value=mock.Mock(returncode=0, stdout=output),
            ):
                ips = self.wd.local_interface_ips()
        self.assertIn("192.168.0.71", ips)
        self.assertIn("fe80::1", ips)

    def test_inspect_peer_accepts_local_interface_ip_but_not_remote(self) -> None:
        local_ips = {"192.168.0.71"}
        with mock.patch.object(
            self.wd, "_connection_inodes", return_value=[123]
        ) as inodes:
            with mock.patch.object(
                self.wd, "_pid_for_inode", return_value=321
            ):
                with mock.patch.object(
                    self.wd, "_process_uid", return_value=0
                ):
                    identity = self.wd.inspect_peer_connection(
                        "192.168.0.71",
                        5578,
                        local_address=("192.168.0.71", 40000),
                        peer_address=("192.168.0.71", 5578),
                        local_ips=local_ips,
                    )
        self.assertEqual(identity, {"uid": 0, "pid": 321})
        inodes.assert_called_once_with(
            ("192.168.0.71", 5578), ("192.168.0.71", 40000)
        )

        self.assertIsNone(
            self.wd.inspect_peer_connection(
                "192.168.0.72",
                5578,
                local_address=("192.168.0.72", 40000),
                peer_address=("192.168.0.72", 5578),
                local_ips=local_ips,
            )
        )

    def test_engine_level_error_and_owner_mismatch_are_not_mass_stop(self) -> None:
        url = "http://127.0.0.1:7870/status"
        for state in ("ready", "owner_mismatch"):
            with self.subTest(state=state):
                events: list = []

                def responder(method, path, headers, body, value=state):
                    return 200, json.dumps(
                        {
                            "controller": "paddleocr-controller",
                            "state": value,
                            "engines": {
                                "vl": {"state": "ready", "loaded": True},
                                "v6": {
                                    "state": "degraded",
                                    "loaded": False,
                                    "last_error": "stop_failed",
                                },
                            },
                        }
                    ).encode()

                self.assertTrue(
                    self.wd.control_plane_ok(
                        url,
                        "SECRET-TOKEN",
                        listener_check=_identity_check(
                            {"uid": 0, "pid": 1}, events
                        ),
                        connection_factory=_factory(events, responder),
                    )
                )

    def test_status_probe_refuses_untrusted_listener_before_sending_token(self) -> None:
        url = "http://127.0.0.1:7870/status"

        for identity in (None, {}, {"uid": 1000, "pid": 1}, {"uid": True}):
            with self.subTest(identity=identity):
                events: list = []
                self.assertFalse(
                    self.wd.control_plane_ok(
                        url,
                        "SECRET-TOKEN",
                        listener_check=_identity_check(identity, events),
                        connection_factory=_factory(events, _ok_responder),
                    )
                )
                self.assertNotIn(
                    "request", [event[0] for event in events]
                )
                self.assertIn(("connect", "127.0.0.1", 7870), events)

    def test_status_probe_sends_token_only_after_identity_and_rejects_bad_states(
        self,
    ) -> None:
        url = "http://127.0.0.1:7870/status"
        events: list = []
        factory = _factory(events, _ok_responder)
        self.assertTrue(
            self.wd.control_plane_ok(
                url,
                "SECRET-TOKEN",
                listener_check=_identity_check(
                    {"uid": 0, "pid": 1}, events
                ),
                connection_factory=factory,
            )
        )
        kinds = [event[0] for event in events]
        self.assertLess(kinds.index("connect"), kinds.index("verify"))
        self.assertLess(kinds.index("verify"), kinds.index("request"))
        self.assertEqual(
            events[-2], ("request", "GET", "/status")
        )
        self.assertEqual(
            factory.connections[0].last_request[2].get(
                "X-Controller-Token"
            ),
            "SECRET-TOKEN",
        )

        for state in (
            "error",
            "lease_lost",
            "startup_incomplete",
            "takeover_pending",
        ):
            with self.subTest(state=state):
                bad_events: list = []

                def responder(method, path, headers, body, value=state):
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
                        listener_check=_identity_check(
                            {"uid": 0, "pid": 1}, bad_events
                        ),
                        connection_factory=_factory(bad_events, responder),
                    )
                )

    def test_agent_stop_refuses_untrusted_listener(self) -> None:
        for identity in (None, {"uid": 1000, "pid": 1}):
            with self.subTest(identity=identity):
                events: list = []
                self.assertFalse(
                    self.wd.stop_managed_container(
                        "http://127.0.0.1:5578",
                        "AGENT-TOKEN",
                        "vl-a",
                        listener_check=_identity_check(identity, events),
                        connection_factory=_factory(events, _ok_responder),
                    )
                )
                self.assertNotIn(
                    "request", [event[0] for event in events]
                )

    def test_agent_stop_sends_token_only_after_identity(self) -> None:
        events: list = []
        factory = _factory(events, _ok_responder)
        self.assertTrue(
            self.wd.stop_managed_container(
                "http://127.0.0.1:5578",
                "AGENT-TOKEN",
                "vl-a",
                listener_check=_identity_check(
                    {"uid": 0, "pid": 1}, events
                ),
                connection_factory=factory,
            )
        )
        kinds = [event[0] for event in events]
        self.assertLess(kinds.index("connect"), kinds.index("verify"))
        self.assertLess(kinds.index("verify"), kinds.index("request"))
        self.assertEqual(events[-2], ("request", "POST", "/agent/exec"))
        connection = factory.connections[0]
        self.assertEqual(connection.host, "127.0.0.1")
        self.assertEqual(connection.port, 5578)
        self.assertEqual(
            connection.last_request[2].get("X-Agent-Token"),
            "AGENT-TOKEN",
        )
        self.assertEqual(
            json.loads(connection.last_request[3].decode())["name"],
            "vl-a",
        )

    def test_3xx_response_is_not_followed(self) -> None:
        events: list = []
        factory = _factory(events, lambda *args: (302, b""))
        self.assertFalse(
            self.wd.control_plane_ok(
                "http://127.0.0.1:7870/status",
                "SECRET-TOKEN",
                listener_check=_identity_check(
                    {"uid": 0, "pid": 1}, events
                ),
                connection_factory=factory,
            )
        )
        # 只发出一次原始请求，未跟随 Location。
        self.assertEqual(
            [event[0] for event in events].count("request"), 1
        )

    def test_connection_uses_short_control_and_long_agent_timeouts(
        self,
    ) -> None:
        events: list = []
        factory = _factory(events, _ok_responder)
        self.assertTrue(
            self.wd.control_plane_ok(
                "http://127.0.0.1:7870/status",
                "SECRET-TOKEN",
                listener_check=_identity_check(
                    {"uid": 0, "pid": 1}, events
                ),
                connection_factory=factory,
            )
        )
        self.assertTrue(
            self.wd.stop_managed_container(
                "http://127.0.0.1:5578",
                "AGENT-TOKEN",
                "vl-a",
                listener_check=_identity_check(
                    {"uid": 0, "pid": 1}, events
                ),
                connection_factory=factory,
            )
        )

        timeouts = [
            event[3] for event in events if event[0] == "factory"
        ]
        self.assertEqual(
            timeouts, [self.wd.CONTROL_TIMEOUT_S, self.wd.AGENT_TIMEOUT_S]
        )
        self.assertGreaterEqual(self.wd.AGENT_TIMEOUT_S, 10)
        self.assertLess(self.wd.CONTROL_TIMEOUT_S, self.wd.AGENT_TIMEOUT_S)

    def test_main_uses_shared_agent_base_url_without_double_path(self) -> None:
        control = self.tmp / "controller.token"
        control.write_text("CONTROL-TOKEN\n", encoding="utf-8")
        os.chmod(control, 0o600)
        agent = self.tmp / "agent.token"
        agent.write_text("AGENT-TOKEN\n", encoding="utf-8")
        os.chmod(agent, 0o600)
        events: list = []

        def responder(method, path, headers, body):
            if path == "/status":
                return 200, json.dumps(
                    {
                        "controller": "paddleocr-controller",
                        "state": "error",
                        "owner_verified": True,
                    }
                ).encode()
            return 200, b'{"ok": true}'

        factory = _factory(events, responder)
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
            listener_check=_identity_check({"uid": 0, "pid": 1}, events),
            connection_factory=factory,
        )

        self.assertEqual(rc, 0)
        agent_requests = [
            connection.last_request
            for connection in factory.connections
            if connection.last_request
            and connection.last_request[1] == "/agent/exec"
        ]
        self.assertEqual(len(agent_requests), 2)
        for method, path, headers, body in agent_requests:
            self.assertEqual(method, "POST")
            self.assertEqual(path, "/agent/exec")
            self.assertNotIn("//agent", path)
            self.assertEqual(headers.get("X-Agent-Token"), "AGENT-TOKEN")
        agent_targets = [
            event for event in events
            if event[0] == "factory" and event[2] == 5578
        ]
        self.assertEqual(len(agent_targets), 2)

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
            listener_check=_identity_check({"uid": 0, "pid": 1}, []),
            connection_factory=_factory(
                [], lambda *args: (503, b"{}")
            ),
        )

        self.assertEqual(rc, 1)

    def test_dry_run_logs_only_and_never_calls_agent(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)
        events: list = []
        factory = _factory(events, lambda *args: (503, b"{}"))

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
            listener_check=_identity_check({"uid": 0, "pid": 1}, events),
            connection_factory=factory,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(len(factory.connections), 1)
        self.assertEqual(
            factory.connections[0].last_request[1], "/status"
        )

    def test_startup_incomplete_dry_run_fails_safe_without_agent_actions(
        self,
    ) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)
        events: list = []
        factory = _factory(events, _startup_incomplete_responder)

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
            listener_check=_identity_check({"uid": 0, "pid": 1}, events),
            connection_factory=factory,
        )

        self.assertEqual(rc, 0)
        # startup_incomplete 已被视为不健康；DRY_RUN 只记录，不连 Agent。
        self.assertEqual(
            [event[0] for event in events].count("request"), 1
        )
        self.assertEqual(factory.connections[0].last_request[1], "/status")
        self.assertFalse(
            any(
                connection.last_request
                and connection.last_request[1] == "/agent/exec"
                for connection in factory.connections
            )
        )

    def test_default_failure_threshold_exceeds_startup_retry_window(self) -> None:
        # N 次失败检查之间只有 N-1 个 sleep 间隔；阈值必须按真实间隔数
        # 计算，否则 13 × 5 实际只覆盖 12 × 5 = 60 秒，等于而非大于
        # startup_retry_max_s，正常 backoff 会被误判为挂死。
        window = (
            self.wd.DEFAULT_FAILURE_THRESHOLD - 1
        ) * self.wd.DEFAULT_INTERVAL_S
        self.assertGreater(window, 60)
        self.assertEqual(window, 65)

    def test_consecutive_failures_sleep_between_checks_only(self) -> None:
        """13 次失败检查只 sleep 12 次，总窗口必须按 12 × 5 = 60 秒计。"""

        events: list = []
        factory = _factory(events, lambda *args: (503, b"{}"))
        sleeps: list = []
        with mock.patch.object(
            self.wd.time, "sleep", side_effect=sleeps.append
        ):
            ok = self.wd.consecutive_control_plane_checks(
                "http://127.0.0.1:7870/status",
                "TOKEN",
                13,
                5,
                listener_check=_identity_check(
                    {"uid": 0, "pid": 1}, events
                ),
                connection_factory=factory,
            )

        self.assertFalse(ok)
        self.assertEqual(sleeps, [5] * 12)
        self.assertEqual(sum(sleeps), 60)

    def _run_real_watchdog(self, token: Path, responder, *, env=None):
        events: list = []
        factory = _factory(events, responder)
        rc = self.wd.main(
            self._watchdog_env(token, **(env or {})),
            listener_check=_identity_check({"uid": 0, "pid": 1}, events),
            connection_factory=factory,
        )
        return rc, factory, events

    def test_takeover_pending_never_stops_containers(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)

        rc, factory, events = self._run_real_watchdog(
            token, _status_responder("takeover_pending", False)
        )

        self.assertEqual(rc, 0)
        self.assertEqual(self._agent_requests(factory), [])
        # 连续失败检查 + 拿锁后复查，均为 /status。
        self.assertEqual([event[0] for event in events].count("request"), 2)

    def test_owner_verified_false_never_stops_containers(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)

        rc, factory, _events = self._run_real_watchdog(
            token, _status_responder("error", False)
        )

        self.assertEqual(rc, 0)
        self.assertEqual(self._agent_requests(factory), [])

    def test_unreadable_status_never_stops_containers(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)

        def responder(method, path, headers, body):
            if path == "/status":
                return 503, b"{}"
            return 200, b'{"ok": true}'

        rc, factory, _events = self._run_real_watchdog(token, responder)

        self.assertEqual(rc, 0)
        self.assertEqual(self._agent_requests(factory), [])

    def test_owner_verified_startup_incomplete_stops_after_threshold(
        self,
    ) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)

        rc, factory, _events = self._run_real_watchdog(
            token, _status_responder("startup_incomplete", True)
        )

        self.assertEqual(rc, 0)
        requests = self._agent_requests(factory)
        self.assertEqual(len(requests), 2)
        self.assertEqual(
            [json.loads(request[3].decode())["name"] for request in requests],
            ["v6-a", "vl-a"],
        )

    def test_owner_verified_recovery_after_lock_skips_stop(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)
        calls = {"count": 0}

        def responder(method, path, headers, body):
            if path == "/status":
                calls["count"] += 1
                state = "error" if calls["count"] == 1 else "ready"
                return 200, json.dumps(
                    {
                        "controller": "paddleocr-controller",
                        "state": state,
                        "owner_verified": True,
                    }
                ).encode()
            return 200, b'{"ok": true}'

        rc, factory, _events = self._run_real_watchdog(token, responder)

        self.assertEqual(rc, 0)
        self.assertEqual(self._agent_requests(factory), [])
        self.assertEqual(calls["count"], 2)

    def test_consecutive_check_recovers_on_later_success(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o600)
        calls = {"count": 0}

        def responder(method, path, headers, body):
            calls["count"] += 1
            state = "error" if calls["count"] == 1 else "ready"
            return 200, json.dumps(
                {
                    "controller": "paddleocr-controller",
                    "state": state,
                    "owner_verified": True,
                }
            ).encode()

        events: list = []
        factory = _factory(events, responder)
        with mock.patch.object(self.wd.time, "sleep"):
            rc = self.wd.main(
                self._watchdog_env(
                    token,
                    PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD="2",
                ),
                listener_check=_identity_check(
                    {"uid": 0, "pid": 1}, events
                ),
                connection_factory=factory,
            )

        self.assertEqual(rc, 0)
        self.assertEqual(calls["count"], 2)
        self.assertEqual(self._agent_requests(factory), [])

    def test_insecure_control_token_aborts_without_requests(self) -> None:
        token = self.tmp / "controller.token"
        token.write_text("SECRET-TOKEN\n", encoding="utf-8")
        os.chmod(token, 0o644)
        events: list = []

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
            listener_check=_identity_check({"uid": 0, "pid": 1}, events),
            connection_factory=_factory(
                events, lambda *args: (503, b"{}")
            ),
        )

        self.assertEqual(rc, 1)
        self.assertEqual(events, [])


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
        self.assertIn("asyncio.shield", source)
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
