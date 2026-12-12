#!/usr/bin/env python3
"""PaddleOCR 域控制器 watchdog。

systemd timer 周期调用本脚本。脚本只信任**带控制 token 的 ``/status``**：
先校验目标 URL 是精确回环地址，再用可注入的监听进程检查确认目标进程为预期
root 进程；只有确认后才发送 token 并解析状态。``error``/``lease_lost``/
``startup_incomplete``/``takeover_pending`` 视为不健康（startup 未完成或
owner 尚未验证）。连续失败达到阈值后，才进入恢复动作。

恢复动作只做一件事：通过 71 Agent 的 ``/agent/exec`` 白名单 ``docker.stop``
**受管 VL/v6 容器**，绝不操作其它容器，也绝不发中心租约请求。Agent 目标同样
必须先通过回环 URL 与 root 进程检查，未确认前不发送 Agent token。

**破坏性动作额外门禁**：执行任何容器 stop 前，必须重新读取一次 ``/status``
并确认 ``owner_verified is true``。该标志由控制器在真实完成 takeover 探针、
owner 三字段与 ``takeover.ok`` 校验后设置；控制器重启/owner 失配时为 false。
因此 ``takeover_pending``、DRY_RUN 与 owner 未验证场景只记录、不动作，不能
仅依赖环境变量 ``TAKEOVER=1``。

- ``ENABLED=1, DRY_RUN=0, TAKEOVER=1`` 时才可能真正执行容器 stop；
  P1/DRY_RUN 下只记录“将停止”，不连接 Agent、不执行任何变更。
- 默认连续失败阈值为 14 次检查 × 5 秒间隔；N 次检查之间只有 N-1 个间隔，
  因此实际覆盖 13 × 5 = 65 秒，严格大于控制器 startup 退避上限（默认
  60 秒），避免 startup pending 的正常退避被误判为挂死。
- 恢复与控制器启动对账/释放阶段使用同一个 recovery flock 互斥；控制器正常
  持锁时 watchdog 直接放弃，控制器挂死（未持恢复锁）时 watchdog 才可处置。
"""

from __future__ import annotations

import http.client
import ipaddress
import json
import logging
import os
import socket
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

from controller.recovery import RecoveryLock
from controller.secure_files import read_secure_secret

LOGGER = logging.getLogger("paddleocr.controller.watchdog")

DEFAULT_STATUS_URL = "http://127.0.0.1:7870/status"
DEFAULT_RECOVERY_LOCK_FILE = "/run/paddleocr-controller/recovery.lock"
DEFAULT_FAILURE_THRESHOLD = 14
DEFAULT_INTERVAL_S = 5
DEFAULT_EXPECTED_UID = 0
DEFAULT_VL_CONTAINERS = ("paddle-vlm-server", "paddle-vl18")
DEFAULT_V6_CONTAINERS = ("paddleocr-gpu",)
# takeover_pending：owner 尚未验证，不作为健康状态；但真正 stop 前还有
# owner_verified 门禁，所以不会被误停。
# startup_incomplete：owner 已验证，但对账/GPU/续租暂时失败；超过失败阈值
# （默认 14 次检查 = 13 个间隔 = 65 秒 > startup_retry_max_s=60）才进入
# fail-safe。不要按 attempts * interval 估算，最后一次检查后不再 sleep。
BAD_STATES = frozenset(
    {"error", "lease_lost", "startup_incomplete", "takeover_pending"}
)
CONTROLLER_NAME = "paddleocr-controller"
CONTROL_TIMEOUT_S = 3.0
AGENT_TIMEOUT_S = 10.0
MAX_BODY_BYTES = 64 * 1024
AGENT_EXEC_PATH = "/agent/exec"
# 使用 http.client 显式连接：不跟随 redirect，3xx 由调用方按失败处理。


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


def _normalize_ip(value):
    try:
        return ipaddress.ip_address(str(value))
    except (ValueError, TypeError):
        return None


def local_interface_ips() -> frozenset[str]:
    """枚举本机接口字面 IP（getaddrinfo + ``ip -o addr show``）。"""

    addresses: set[str] = set()
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None)
    except OSError:
        infos = ()
    for info in infos:
        sockaddr = info[4] if len(info) > 4 else None
        if not sockaddr:
            continue
        candidate = str(sockaddr[0]).split("%", 1)[0]
        ip = _normalize_ip(candidate)
        if ip is not None:
            addresses.add(str(ip))

    try:
        result = subprocess.run(
            ["ip", "-o", "addr", "show"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0:
        for line in result.stdout.splitlines():
            for token in line.split():
                if token in ("inet", "inet6"):
                    continue
                candidate = token.split("/", 1)[0].split("%", 1)[0]
                ip = _normalize_ip(candidate)
                if ip is not None:
                    addresses.add(str(ip))
    return frozenset(addresses)


def is_local_interface_ip(address, *, local_ips=None) -> bool:
    """字面 IP 必须属于本机接口；loopback 恒允许，hostname 一律拒绝。"""

    ip = _normalize_ip(address)
    if ip is None:
        return False
    if ip.is_loopback:
        return True
    candidates = local_interface_ips() if local_ips is None else local_ips
    for item in candidates:
        other = _normalize_ip(item)
        if other is not None and other == ip:
            return True
    return False


def parse_loopback_base_url(url: str, *, local_ips=None):
    """接受 Agent base URL：字面 IP 且必须属于本机接口。

    可选尾斜杠或已带 ``/agent/exec``；hostname/远程 IP 一律拒绝。返回
    ``(host, port, normalized_base)``，内部统一通过 :func:`agent_exec_url`
    拼接一次路径，避免双 ``/agent/exec``。
    """

    if not isinstance(url, str) or not url:
        return None
    try:
        parts = urllib.parse.urlsplit(url)
        if parts.scheme != "http":
            return None
        host = _normalize_ip(parts.hostname or "")
        if host is None or not is_local_interface_ip(
            host, local_ips=local_ips
        ):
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
    host_text = str(host)
    if host.version == 6:
        base = f"http://[{host_text}]:{port}"
    else:
        base = f"http://{host_text}:{port}"
    return host_text, port, base


def agent_exec_url(base_url: str, *, local_ips=None) -> str | None:
    """把 Agent base URL 规范化为唯一的 ``.../agent/exec``。"""

    parsed = parse_loopback_base_url(base_url, local_ips=local_ips)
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


def _proc_address_key(address: str):
    """把 IPv4/IPv6 地址转成 /proc/net/tcp{,6} 的 hex 形式。

    返回 ``(socket.AF_INET|AF_INET6, hex)``；未知地址返回 ``None``。
    IPv6 在 /proc 中按 32-bit word 的小端顺序展示。
    """

    try:
        packed4 = socket.inet_pton(socket.AF_INET, address)
    except (OSError, ValueError):
        packed4 = None
    if packed4 is not None:
        return socket.AF_INET, packed4[::-1].hex().upper()

    try:
        packed6 = socket.inet_pton(socket.AF_INET6, address)
    except (OSError, ValueError):
        return None
    words = [packed6[index : index + 4] for index in range(0, 16, 4)]
    return socket.AF_INET6, b"".join(word[::-1] for word in words).hex().upper()


def _connection_inodes(server_address, client_address) -> list[int]:
    """按**服务端视角**匹配 accepted socket：local=服务端, remote=客户端。"""

    if not server_address or not client_address:
        return []
    server_key = _proc_address_key(str(server_address[0]))
    client_key = _proc_address_key(str(client_address[0]))
    if server_key is None or client_key is None:
        return []
    server_family, server_ip = server_key
    client_family, client_ip = client_key
    if server_family != client_family:
        return []
    try:
        server_port = int(server_address[1])
        client_port = int(client_address[1])
    except (IndexError, TypeError, ValueError):
        return []
    local_key = f"{server_ip}:{server_port:04X}"
    remote_key = f"{client_ip}:{client_port:04X}"
    path = (
        "/proc/net/tcp"
        if server_family == socket.AF_INET
        else "/proc/net/tcp6"
    )
    inodes: list[int] = []
    try:
        with open(path, encoding="ascii", errors="ignore") as handle:
            next(handle, None)
            for line in handle:
                fields = line.split()
                if len(fields) < 10:
                    continue
                if fields[1] != local_key or fields[2] != remote_key:
                    continue
                if fields[3] not in ("01", "08"):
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


def inspect_peer_connection(
    host, port, *, local_address, peer_address, local_ips=None
):
    """生产连接验证：按服务端 accepted socket 四元组解析对端进程/UID。

    ``host`` 必须是本机字面 IP（loopback 或接口地址）；``local_address`` 是
    本地客户端地址，``peer_address`` 是服务端地址；/proc 匹配使用服务端视角
    ``local=peer``、``remote=local``。任何信息缺失、非本机地址、非预期端口都
    返回 ``None``，调用方不得发送 token。该检查发生在 **connect 之后、写入任何
    HTTP 字节之前**。
    """

    host_ip = _normalize_ip(host)
    if host_ip is None or not is_local_interface_ip(
        host_ip, local_ips=local_ips
    ):
        return None
    if not local_address or not peer_address:
        return None
    local_ip = _normalize_ip(local_address[0])
    peer_ip = _normalize_ip(peer_address[0])
    if local_ip is None or peer_ip is None:
        return None
    if peer_ip != host_ip:
        return None
    if not is_local_interface_ip(
        local_ip, local_ips=local_ips
    ) or not is_local_interface_ip(peer_ip, local_ips=local_ips):
        return None
    try:
        if int(peer_address[1]) != int(port):
            return None
    except (IndexError, TypeError, ValueError):
        return None
    for inode in _connection_inodes(peer_address, local_address):
        pid = _pid_for_inode(inode)
        if pid is None:
            continue
        uid = _process_uid(pid)
        if uid is None:
            continue
        return {"uid": uid, "pid": pid}
    return None


def _check_peer(
    listener_check, host, port, local_address, peer_address
):
    """调用连接级检查器；签名不兼容由调用方 fail-closed。"""

    return listener_check(
        host,
        port,
        local_address=local_address,
        peer_address=peer_address,
    )


def secure_http_request(
    host,
    port,
    method,
    path,
    *,
    headers,
    body,
    timeout_s,
    listener_check,
    expected_uid,
    connection_factory=None,
):
    """显式连接 → 在实际 socket 上验证对端 → 通过后才写 HTTP/token。

    返回 ``(status, body)``；连接/验证/超时失败返回 ``None``。
    """

    factory = connection_factory or (
        lambda h, p, t: http.client.HTTPConnection(h, p, timeout=t)
    )
    try:
        connection = factory(host, port, timeout_s)
    except (OSError, ValueError) as exc:
        LOGGER.error("connect failed: %s", type(exc).__name__)
        return None
    try:
        try:
            connection.connect()
        except (OSError, http.client.HTTPException, ValueError) as exc:
            LOGGER.error("connect failed: %s", type(exc).__name__)
            return None
        sock = getattr(connection, "sock", None)
        if sock is None:
            LOGGER.error("peer verification failed: no socket")
            return None
        try:
            local_address = sock.getsockname()
            peer_address = sock.getpeername()
        except (OSError, ValueError):
            LOGGER.error("peer verification failed: no address")
            return None
        try:
            identity = _check_peer(
                listener_check, host, port, local_address, peer_address
            )
        except Exception as exc:  # noqa: BLE001 - 校验不可用则不发 token
            LOGGER.error(
                "peer verification failed: %s", type(exc).__name__
            )
            return None
        if not trusted_identity(identity, expected_uid):
            LOGGER.error(
                "refusing token: connected peer is not expected root process"
            )
            return None
        try:
            connection.request(
                method, path, body=body, headers=dict(headers)
            )
            response = connection.getresponse()
            status = int(response.status)
            raw = response.read(MAX_BODY_BYTES + 1)
        except (OSError, http.client.HTTPException, ValueError) as exc:
            LOGGER.error("request failed: %s", type(exc).__name__)
            return None
        return status, raw
    finally:
        try:
            connection.close()
        except (OSError, http.client.HTTPException):
            pass



def read_status_payload(
    status_url: str,
    token: str | None,
    *,
    listener_check,
    connection_factory=None,
    expected_uid: int = DEFAULT_EXPECTED_UID,
) -> dict | None:
    """带 token 的 ``/status``；只在已连接的 socket 验证通过后写 token。

    返回已通过传输/身份/controller 名校验的 JSON 对象；任何失败返回 None。
    """

    target = parse_loopback_url(status_url, expected_path="/status")
    if target is None:
        return None
    if not isinstance(token, str) or not token:
        return None
    host, port = target

    result = secure_http_request(
        host,
        port,
        "GET",
        "/status",
        headers={"X-Controller-Token": token},
        body=None,
        timeout_s=CONTROL_TIMEOUT_S,
        listener_check=listener_check,
        expected_uid=expected_uid,
        connection_factory=connection_factory,
    )
    if result is None:
        return None
    status, raw = result
    if status != 200 or len(raw) > MAX_BODY_BYTES:
        return None
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("controller") != CONTROLLER_NAME:
        return None
    return payload


def control_plane_ok(
    status_url: str,
    token: str | None,
    *,
    listener_check,
    connection_factory=None,
    expected_uid: int = DEFAULT_EXPECTED_UID,
) -> bool:
    """控制面存活检查；坏状态或不可读状态返回 False。"""

    payload = read_status_payload(
        status_url,
        token,
        listener_check=listener_check,
        connection_factory=connection_factory,
        expected_uid=expected_uid,
    )
    if payload is None:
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
    connection_factory=None,
    expected_uid: int = DEFAULT_EXPECTED_UID,
) -> bool:
    """连续探测；任一成功立即返回 True（控制面存活）。"""

    for attempt in range(attempts):
        if control_plane_ok(
            status_url,
            token,
            listener_check=listener_check,
            connection_factory=connection_factory,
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
    connection_factory=None,
    expected_uid: int = DEFAULT_EXPECTED_UID,
) -> bool:
    """确认实际连接的 Agent 对端后才发送 token 并停止受管容器。"""

    target = parse_loopback_base_url(agent_url)
    if target is None:
        LOGGER.error("agent URL is not an exact loopback base URL")
        return False
    host, port, _base = target

    body = json.dumps(
        {"op": "docker.stop", "name": container}
    ).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if agent_token:
        headers["X-Agent-Token"] = agent_token
    result = secure_http_request(
        host,
        port,
        "POST",
        AGENT_EXEC_PATH,
        headers=headers,
        body=body,
        timeout_s=AGENT_TIMEOUT_S,
        listener_check=listener_check,
        expected_uid=expected_uid,
        connection_factory=connection_factory,
    )
    if result is None:
        LOGGER.error("stop %s failed before verified request", container)
        return False
    status, raw = result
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


def main(
    environ=None, *, listener_check=None, connection_factory=None
) -> int:
    environ = os.environ if environ is None else environ
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    listener_check = (
        inspect_peer_connection if listener_check is None else listener_check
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
        connection_factory=connection_factory,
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
    lock_token = lock.try_hold()
    if lock_token is None:
        if lock.last_error == "busy":
            LOGGER.warning("controller holds recovery lock; skip container stop")
            return 0
        LOGGER.error(
            "recovery lock path unavailable; refuse container stop"
        )
        return 1
    try:
        # 拿锁后再确认一次，避免控制器刚恢复时误停；同时必须重新确认
        # owner_verified=true——这是控制器真实完成 takeover 校验的结果，
        # 不能仅凭环境变量 TAKEOVER=1 推断，也不是依据状态字符串。
        status_payload = read_status_payload(
            status_url,
            token,
            listener_check=listener_check,
            connection_factory=connection_factory,
            expected_uid=expected_uid,
        )
        if status_payload is not None:
            state = status_payload.get("state")
            if isinstance(state, str) and state not in BAD_STATES:
                LOGGER.info(
                    "controller recovered while waiting for recovery lock"
                )
                return 0
        if (
            status_payload is None
            or status_payload.get("owner_verified") is not True
        ):
            LOGGER.warning(
                "controller owner not verified; refuse destructive container stop"
            )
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
                connection_factory=connection_factory,
                expected_uid=expected_uid,
            ):
                failures += 1
        return 1 if failures else 0
    finally:
        lock.drop(lock_token)


if __name__ == "__main__":
    raise SystemExit(main())
