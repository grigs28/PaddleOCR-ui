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
import re
import subprocess
import sys
import unittest
from pathlib import Path

from controller.__main__ import ConfigError, build_engine_specs, parse_listen
from controller.config import ControllerSettings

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
        ):
            with self.subTest(key=key):
                self.assertIn(key, source)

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

    def test_watchdog_units_are_independent_and_periodic(self) -> None:
        service = _read(WATCHDOG_SERVICE)
        timer = _read(WATCHDOG_TIMER)

        self.assertIn("EnvironmentFile=", service)
        self.assertIn(
            "/opt/paddleocr-controller/.venv/bin/python "
            "/opt/paddleocr-controller/deploy/paddleocr-controller-watchdog.py",
            service,
        )
        self.assertNotIn("docker compose", service)
        self.assertNotIn("PaddleOCR-ui", service)
        self.assertIn("OnUnitActiveSec=", timer)
        self.assertIn("Unit=paddleocr-controller-watchdog.service", timer)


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
