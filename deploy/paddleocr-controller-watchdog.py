#!/usr/bin/env python3
"""PaddleOCR 域控制器 watchdog。

systemd timer 周期调用本脚本。脚本只信任**带控制 token 的 ``/status``**：
先校验目标 URL 是精确回环地址，再用可注入的监听进程检查确认目标进程为预期
root 进程；只有确认后才发送 token 并解析状态。``error``/``lease_lost`` 视为
不健康。连续失败达到阈值后，才进入恢复动作。

恢复动作只做一件事：通过 71 Agent 的 ``/agent/exec`` 白名单 ``docker.stop``
**受管 VL/v6 容器**，绝不操作其它容器，也绝不发中心租约请求。Agent 目标同样
必须先通过回环 URL 与 root 进程检查，未确认前不发送 Agent token。

- ``ENABLED=1, DRY_RUN=0, TAKEOVER=1`` 时才可能真正执行容器 stop；
  P1/DRY_RUN 下只记录“将停止”，不连接 Agent、不执行任何变更。
- 恢复与控制器启动对账/释放阶段使用同一个 recovery flock 互斥；控制器正常
  持锁时 watchdog 直接放弃，控制器挂死（未持恢复锁）时 watchdog 才可处置。
"""

from __future__ import annotations

import json
import logging
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from controller.recovery import RecoveryLock
from controller.secure_files import read_secure_secret

LOGGER = logging.getLogger("paddleocr.controller.watchdog")

DEFAULT_STATUS_URL = "http://127.0.0.1:7870/status"
DEFAULT_RECOVERY_LOCK_FILE = "/run/paddleocr-controller/recovery.lock"
DEFAULT_FAILURE_THRESHOLD = 3
DEFAULT_INTERVAL_S = 5
DEFAULT_EXPECTED_UID = 0
DEFAULT_VL_CONTAINERS = ("paddle-vlm-server", "paddle-vl18")
DEFAULT_V6_CONTAINERS = ("paddleocr-gpu",)
BAD_STATES = frozenset({"error", "lease_lost"})
CONTROLLER_NAME = "paddleocr-controller"
CONTROL_TIMEOUT_S = 3.0
AGENT_TIMEOUT_S = 10.0
MAX_BODY_BYTES = 64 * 1024
AGENT_EXEC_PATH = "/agent/exec"


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """拒绝 3xx；避免被重定向到非预期地址。

    ``redirect_request`` 返回 ``None`` 时 urllib 会以 HTTPError 失败，调用方
    将其视为不可信/不健康。
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _env(environ, name: str, default: str = "") -> str:
    value = environ.get(name)
    return default if value is None else str(value).strip()


def _env_bool(environ, name: str, default: bool) -> bool:
    value = _env(environ, name)
    if not value:
        return default
    return value.lower() in {"1", "true", "yes", "on"}


def _env_int(
    environ, name: str, default: int, *, minimum: int = 1
) -> int:
    value = _env(environ, name)
    if not value:
        return default
    try:
        parsed = int(value)
    except ValueError:
        return default
    return parsed if parsed >= minimum else default


def _parse_csv(value: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not value:
        return default
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    return items or default


def parse_loopback_url(url: str, *, expected_path: str):
    """只接受 ``http://127.0.0.1:<port><expected_path>``，返回 (host, port)。"""

    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "http":
            return None
        if parts.hostname != "127.0.0.1":
            return None
        if parts.username is not None or parts.password is not None:
            return None
        if parts.query or parts.fragment:
            return None
        if parts.path != expected_path:
            return None
        port = parts.port
    except ValueError:
        return None
    if port is None or port < 1 or port > 65535:
        return None
    return parts.hostname, port


def parse_loopback_base_url(url: str):
    """接受 Agent base URL（可选尾斜杠或已带 ``/agent/exec``）。

    返回 ``(host, port, normalized_base)``；只允许精确回环 host，内部统一
    通过 :func:`agent_exec_url` 拼接一次路径，避免双 ``/agent/exec``。
    """

    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "http":
            return None
        if parts.hostname != "127.0.0.1":
            return None
        if parts.username is not None or parts.password is not None:
            return None
        if parts.query or parts.fragment:
            return None
        if parts.path not in ("", "/", AGENT_EXEC_PATH):
            return None
        port = parts.port
    except ValueError:
        return None
    if port is None or port < 1 or port > 65535:
        return None
    base = f"http://127.0.0.1:{port}"
    return parts.hostname, port, base


def agent_exec_url(base_url: str) -> str | None:
    """把 Agent base URL 规范化为唯一的 ``.../agent/exec``。"""

    parsed = parse_loopback_base_url(base_url)
    if parsed is None:
        return None
    return f"{parsed[2]}{AGENT_EXEC_PATH}"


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


def trusted_identity(identity, expected_uid: int) -> bool:
    """监听进程身份必须是预期 UID 的普通进程信息。"""

    if not isinstance(identity, dict):
        return False
    uid = identity.get("uid")
    return (
        isinstance(uid, int)
        and not isinstance(uid, bool)
        and uid == expected_uid
    )


def _listen_inodes(port: int) -> list[int]:
    """从 /proc/net/tcp 找到 127.0.0.1:port 的 LISTEN inode。"""

    target = f"0100007F:{port:04X}"
    inodes: list[int] = []
    try:
        with open("/proc/net/tcp", encoding="ascii", errors="ignore") as handle:
            next(handle, None)
            for line in handle:
                fields = line.split()
                if len(fields) < 10:
                    continue
                if fields[1] != target or fields[3] != "0A":
                    continue
                try:
                    inode = int(fields[9])
                except ValueError:
                    continue
                if inode > 0:
                    inodes.append(inode)
    except OSError:
        return []
    return inodes


def _pid_for_inode(inode: int) -> int | None:
    marker = f"socket:[{inode}]"
    try:
        candidates = os.listdir("/proc")
    except OSError:
        return None
    for name in candidates:
        if not name.isdigit():
            continue
        fd_dir = f"/proc/{name}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if os.readlink(f"{fd_dir}/{fd}") == marker:
                    return int(name)
            except OSError:
                continue
    return None


def _process_uid(pid: int) -> int | None:
    try:
        with open(f"/proc/{pid}/status", encoding="ascii", errors="ignore") as fh:
            for line in fh:
                if line.startswith("Uid:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        return None
    return None


def inspect_loopback_listener(host: str, port: int):
    """生产监听进程检查；任何信息缺失/不可读都返回 ``None``。"""

    if host != "127.0.0.1":
        return None
    for inode in _listen_inodes(port):
        pid = _pid_for_inode(inode)
        if pid is None:
            continue
        uid = _process_uid(pid)
        if uid is None:
            continue
        return {"uid": uid, "pid": pid}
    return None


def _default_open(request, timeout_s: float):
    """无重定向的 HTTP 请求，返回 ``(status, body)``。"""

    with _OPENER.open(request, timeout=timeout_s) as response:
        return int(response.status), response.read(MAX_BODY_BYTES + 1)


def control_plane_ok(
    status_url: str,
    token: str | None,
    *,
    listener_check,
    open_request=None,
    expected_uid: int = DEFAULT_EXPECTED_UID,
) -> bool:
    """带 token 的 ``/status`` 检查；未确认监听进程前绝不发送 token。"""

    target = parse_loopback_url(status_url, expected_path="/status")
    if target is None:
        return False
    if not isinstance(token, str) or not token:
        return False
    host, port = target
    identity = listener_check(host, port)
    if not trusted_identity(identity, expected_uid):
        LOGGER.error(
            "refusing controller token: listener identity not expected root"
        )
        return False

    request = urllib.request.Request(
        status_url,
        headers={"X-Controller-Token": token},
        method="GET",
    )
    opener = _default_open if open_request is None else open_request
    try:
        if open_request is None:
            status, raw = opener(request, CONTROL_TIMEOUT_S)
        else:
            status, raw = opener(request)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        LOGGER.error("controller status failed: %s", type(exc).__name__)
        return False
    if status != 200 or len(raw) > MAX_BODY_BYTES:
        return False
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get("controller") != CONTROLLER_NAME:
        return False
    state = payload.get("state")
    if not isinstance(state, str) or state in BAD_STATES:
        return False
    return True


def consecutive_control_plane_checks(
    status_url: str,
    token: str | None,
    attempts: int,
    interval_s: float,
    *,
    listener_check,
    open_request=None,
    expected_uid: int = DEFAULT_EXPECTED_UID,
) -> bool:
    """连续探测；任一成功立即返回 True（控制面存活）。"""

    for attempt in range(attempts):
        if control_plane_ok(
            status_url,
            token,
            listener_check=listener_check,
            open_request=open_request,
            expected_uid=expected_uid,
        ):
            return True
        if attempt + 1 < attempts:
            time.sleep(interval_s)
    return False


def stop_managed_container(
    agent_url: str,
    agent_token: str | None,
    container: str,
    *,
    listener_check,
    open_request=None,
    expected_uid: int = DEFAULT_EXPECTED_UID,
) -> bool:
    """确认 Agent 监听进程后才发送 token 并停止单个受管容器。"""

    target = parse_loopback_base_url(agent_url)
    if target is None:
        LOGGER.error("agent URL is not an exact loopback base URL")
        return False
    host, port, _base = target
    identity = listener_check(host, port)
    if not trusted_identity(identity, expected_uid):
        LOGGER.error("refusing agent token: listener identity not expected root")
        return False

    request_url = agent_exec_url(agent_url)
    if request_url is None:
        LOGGER.error("agent URL cannot be normalized to /agent/exec")
        return False
    body = json.dumps(
        {"op": "docker.stop", "container": container}
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if agent_token:
        headers["X-Agent-Token"] = agent_token
    request = urllib.request.Request(
        request_url, data=body, headers=headers, method="POST"
    )
    opener = _default_open if open_request is None else open_request
    try:
        if open_request is None:
            status, raw = opener(request, AGENT_TIMEOUT_S)
        else:
            status, raw = opener(request)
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


def main(environ=None, *, listener_check=None, open_request=None) -> int:
    environ = os.environ if environ is None else environ
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    listener_check = (
        inspect_loopback_listener if listener_check is None else listener_check
    )

    status_url = _env(
        environ, "PADDLEOCR_CTRL_WATCHDOG_STATUS_URL", DEFAULT_STATUS_URL
    )
    if parse_loopback_url(status_url, expected_path="/status") is None:
        LOGGER.error("watchdog status URL must be exact loopback /status")
        return 1

    token_path = _env(environ, "PADDLEOCR_CTRL_CONTROLLER_TOKEN_FILE")
    token = read_secure_secret(token_path)
    if token is None:
        LOGGER.error(
            "controller token file missing/unavailable or not 0600; refuse"
        )
        return 1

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
    expected_uid = _env_int(
        environ,
        "PADDLEOCR_CTRL_WATCHDOG_EXPECTED_UID",
        DEFAULT_EXPECTED_UID,
        minimum=0,
    )
    recovery_lock_path = _env(
        environ,
        "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE",
        DEFAULT_RECOVERY_LOCK_FILE,
    )

    if consecutive_control_plane_checks(
        status_url,
        token,
        attempts,
        interval_s,
        listener_check=listener_check,
        open_request=open_request,
        expected_uid=expected_uid,
    ):
        LOGGER.info("controller status OK")
        return 0

    LOGGER.error("controller status failed %s consecutive checks", attempts)
    if not real_actions_allowed(environ):
        LOGGER.warning(
            "dry-run/disabled: would stop managed containers only; no action"
        )
        return 0

    lock = RecoveryLock(recovery_lock_path)
    if not lock.try_hold():
        if lock.last_error == "busy":
            LOGGER.warning("controller holds recovery lock; skip container stop")
            return 0
        LOGGER.error(
            "recovery lock path unavailable; refuse container stop"
        )
        return 1
    try:
        # 拿锁后再确认一次，避免控制器刚恢复时误停。
        if control_plane_ok(
            status_url,
            token,
            listener_check=listener_check,
            open_request=open_request,
            expected_uid=expected_uid,
        ):
            LOGGER.info("controller recovered while waiting for recovery lock")
            return 0
        agent_url = _env(environ, "PADDLEOCR_CTRL_AGENT_URL")
        if parse_loopback_base_url(agent_url) is None:
            LOGGER.error(
                "AGENT_URL missing or not exact loopback base URL"
            )
            return 1
        agent_token_path = _env(
            environ, "PADDLEOCR_CTRL_AGENT_TOKEN_FILE"
        )
        if agent_token_path:
            agent_token = read_secure_secret(agent_token_path)
            if agent_token is None:
                LOGGER.error(
                    "agent token file unavailable or not 0600; refuse"
                )
                return 1
        else:
            agent_token = None
        failures = 0
        for container in managed_containers(environ):
            if not stop_managed_container(
                agent_url,
                agent_token,
                container,
                listener_check=listener_check,
                open_request=open_request,
                expected_uid=expected_uid,
            ):
                failures += 1
        return 1 if failures else 0
    finally:
        lock.drop()


if __name__ == "__main__":
    raise SystemExit(main())
