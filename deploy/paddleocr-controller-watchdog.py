#!/usr/bin/env python3
"""PaddleOCR 域控制器 watchdog。

systemd timer 周期调用本脚本。脚本先连续探测回环 ``/health``；只有连续失败
达到阈值后才进入恢复动作。恢复动作只做一件事：通过 71 Agent 的
``/agent/exec`` 白名单 ``docker.stop`` **受管 VL/v6 容器**，绝不操作其它容器，
也绝不发中心租约请求。

- ``ENABLED=1, DRY_RUN=0, TAKEOVER=1`` 时才可能真正执行容器 stop；
  P1/DRY_RUN 下只记录“将停止”，不连接 Agent、不执行任何变更。
- 恢复与控制器使用同一个 flock 锁文件互斥：控制器进程持锁时 watchdog 直接
  放弃，避免双方同时启停。
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

LOGGER = logging.getLogger("paddleocr.controller.watchdog")

DEFAULT_HEALTH_URL = "http://127.0.0.1:7870/health"
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_INTERVAL_S = 5
DEFAULT_LOCK_FILE = "/run/paddleocr-controller/controller.lock"
DEFAULT_VL_CONTAINERS = ("paddle-vlm-server", "paddle-vl18")
DEFAULT_V6_CONTAINERS = ("paddleocr-gpu",)
HEALTH_TIMEOUT_S = 3.0
AGENT_TIMEOUT_S = 10.0
MAX_BODY_BYTES = 64 * 1024


def _env(environ, name: str, default: str = "") -> str:
    value = environ.get(name)
    return default if value is None else str(value).strip()


def _env_bool(environ, name: str, default: bool) -> bool:
    value = _env(environ, name)
    if not value:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _env_int(environ, name: str, default: int) -> int:
    value = _env(environ, name)
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _parse_csv(value: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not value:
        return default
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    return items or default


def real_actions_allowed(environ) -> bool:
    """与控制器一致的三重闸门；任一不满足都只记录不动作。"""

    return (
        _env_bool(environ, "PADDLEOCR_CTRL_ENABLED", False)
        and not _env_bool(environ, "PADDLEOCR_CTRL_DRY_RUN", True)
        and _env_bool(environ, "PADDLEOCR_CTRL_TAKEOVER", False)
    )


def managed_containers(environ) -> tuple[str, ...]:
    """按停止顺序返回受管容器：v6 反序，再 vl 反序。"""

    vl = _parse_csv(
        _env(environ, "PADDLEOCR_CTRL_VL_CONTAINERS"), DEFAULT_VL_CONTAINERS
    )
    v6 = _parse_csv(
        _env(environ, "PADDLEOCR_CTRL_V6_CONTAINERS"), DEFAULT_V6_CONTAINERS
    )
    return tuple(reversed(v6)) + tuple(reversed(vl))


def _read_secret(path_value: str) -> str | None:
    if not path_value:
        return None
    try:
        token = Path(path_value).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None


def health_ok(url: str) -> bool:
    """严格判定控制面 health：200 + 控制器标识 + 可解析 state。"""

    try:
        with urllib.request.urlopen(url, timeout=HEALTH_TIMEOUT_S) as response:
            if response.status != 200:
                return False
            raw = response.read(MAX_BODY_BYTES + 1)
    except (urllib.error.URLError, OSError, ValueError):
        return False
    if len(raw) > MAX_BODY_BYTES:
        return False
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    return (
        isinstance(payload, dict)
        and payload.get("controller") == "paddleocr-controller"
        and isinstance(payload.get("state"), str)
    )


def consecutive_health_failures(
    url: str, attempts: int, interval_s: float
) -> bool:
    """连续探测；任一成功立即返回 True（控制面存活）。"""

    for attempt in range(attempts):
        if health_ok(url):
            return True
        if attempt + 1 < attempts:
            time.sleep(interval_s)
    return False


def try_recovery_lock(path: str) -> int | None:
    """尝试与控制器互斥的 flock；被占用返回 ``None``。"""

    lock_path = Path(path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    except OSError:
        return None
    try:
        fd = os.open(
            lock_path,
            os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0),
            0o600,
        )
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None
    return fd


def _close_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def stop_managed_container(
    agent_url: str, agent_token: str | None, container: str
) -> bool:
    """通过 Agent 白名单停止单个受管容器；失败只记录类型/状态。"""

    body = json.dumps(
        {"op": "docker.stop", "container": container}
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if agent_token:
        headers["X-Agent-Token"] = agent_token
    request = urllib.request.Request(
        f"{agent_url.rstrip('/')}/agent/exec",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request, timeout=AGENT_TIMEOUT_S
        ) as response:
            raw = response.read(MAX_BODY_BYTES + 1)
            status = response.status
    except (urllib.error.URLError, OSError, ValueError) as exc:
        LOGGER.error(
            "stop %s failed: %s", container, type(exc).__name__
        )
        return False
    if status < 200 or status >= 300 or len(raw) > MAX_BODY_BYTES:
        LOGGER.error("stop %s failed: HTTP %s", container, status)
        return False
    try:
        payload = json.loads(raw.decode("utf-8") or "{}")
    except (ValueError, UnicodeDecodeError):
        LOGGER.error("stop %s failed: invalid response", container)
        return False
    if not isinstance(payload, dict) or payload.get("ok") is not True:
        LOGGER.error("stop %s failed: Agent ok!=true", container)
        return False
    LOGGER.info("stopped managed container %s", container)
    return True


def main(environ=None) -> int:
    environ = os.environ if environ is None else environ
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    health_url = _env(
        environ, "PADDLEOCR_CTRL_WATCHDOG_HEALTH_URL", DEFAULT_HEALTH_URL
    )
    attempts = _env_int(
        environ,
        "PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD",
        DEFAULT_FAILURE_THRESHOLD,
    )
    interval_s = _env_int(
        environ,
        "PADDLEOCR_CTRL_WATCHDOG_INTERVAL_S",
        DEFAULT_INTERVAL_S,
    )
    lock_file = _env(
        environ,
        "PADDLEOCR_CTRL_WATCHDOG_LOCK_FILE",
        DEFAULT_LOCK_FILE,
    )

    if consecutive_health_failures(health_url, attempts, interval_s):
        LOGGER.info("controller health OK")
        return 0

    LOGGER.error(
        "controller health failed %s consecutive checks", attempts
    )
    if not real_actions_allowed(environ):
        LOGGER.warning(
            "dry-run/disabled: would stop managed containers only; no action"
        )
        return 0

    lock_fd = try_recovery_lock(lock_file)
    if lock_fd is None:
        LOGGER.warning("controller holds recovery lock; skip container stop")
        return 0
    try:
        # 拿锁后再确认一次，避免控制器刚恢复时误停。
        if health_ok(health_url):
            LOGGER.info("controller recovered while waiting for lock")
            return 0
        agent_url = _env(environ, "PADDLEOCR_CTRL_AGENT_URL")
        if not agent_url:
            LOGGER.error("AGENT_URL missing; cannot stop managed containers")
            return 1
        agent_token = _read_secret(
            _env(environ, "PADDLEOCR_CTRL_AGENT_TOKEN_FILE")
        )
        failures = 0
        for container in managed_containers(environ):
            if not stop_managed_container(agent_url, agent_token, container):
                failures += 1
        return 1 if failures else 0
    finally:
        _close_lock(lock_fd)


if __name__ == "__main__":
    raise SystemExit(main())
