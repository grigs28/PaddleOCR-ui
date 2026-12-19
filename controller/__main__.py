"""``python -m controller`` 单实例入口。

启动顺序：

1. 从 ``PADDLEOCR_CTRL_`` 环境变量构造配置，强制只监听 ``127.0.0.1:7870``；
2. ``flock`` 获取单实例锁（watchdog 复用同一锁文件做互斥）；
3. 起 aiohttp 回环控制面，显式执行 ``startup_reconcile()``；
4. 以 1 秒周期调用 ``tick()``（error 状态也持续重试）；
5. SIGTERM/SIGINT 触发优雅停止，顺序为 ``shutdown()`` → ``aclose()``。

token 只从受控文件读取，绝不写入日志/状态/响应。
"""

from __future__ import annotations

import asyncio
import fcntl
import ipaddress
import logging
import math
import os
import signal
import sys
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from aiohttp import web

from controller.agent import AgentClient
from controller.api import create_app
from controller.card_cleanup import CardCleaner, validate_cleanup_url
from controller.center_config import CenterConfigClient
from controller.config import ControllerSettings
from controller.engines import EngineManager, EngineSpec
from controller.front_proxy import FrontProxy
from controller.lease import LeaseClient
from controller.multicard import (
    AgentContainerBackend,
    DockerCliBackend,
    MultiCardService,
)
from controller.multicard_config import load_card_specs
from controller.pa_heartbeat import HeartbeatLoop
from controller.pa_ingress import PaIngress
from controller.recovery import RecoveryLock
from controller.secure_files import read_secure_secret
from controller.service import ControllerService, ServiceError
from controller.state import StateStore

LOGGER = logging.getLogger("paddleocr.controller")

LOOPBACK_HOST = "127.0.0.1"
CONTROL_PORT = 7870
TICK_INTERVAL_S = 1.0

DEFAULT_LOCK_FILE = "/run/paddleocr-controller/controller.lock"
DEFAULT_RECOVERY_LOCK_FILE = "/run/paddleocr-controller/recovery.lock"
DEFAULT_STATE_FILE = "/var/lib/paddleocr-controller/state.json"
DEFAULT_TAKEOVER_OK_FILE = "/etc/paddleocr/takeover.ok"
DEFAULT_TAKEOVER_PROBE_URL = "http://127.0.0.1:5562/health"
DEFAULT_VL_CONTAINERS = ("paddle-vlm-server", "paddle-vl18")
DEFAULT_VL_HEALTH_PORTS = (7862, 8118)
# 过渡期默认旧 v6；新容器/端口通过 PADDLEOCR_CTRL_V6_* 覆盖，不硬编码单一形态。
DEFAULT_V6_CONTAINERS = ("paddleocr-gpu",)
DEFAULT_V6_HEALTH_PORTS = (5561,)


class ConfigError(RuntimeError):
    """入口配置缺失或不安全。"""


class InstanceAlreadyRunning(ConfigError):
    """flock 已被另一个控制器实例持有。"""


def parse_listen(value: str) -> tuple[str, int]:
    """解析并强制 ``127.0.0.1:7870``；拒绝 0.0.0.0 与任何其他 host。"""

    if not isinstance(value, str) or ":" not in value:
        raise ConfigError("CONTROL_LISTEN 必须是 host:port")
    host, _, port_text = value.rpartition(":")
    host = host.strip()
    if not host:
        raise ConfigError("CONTROL_LISTEN 缺少 host")
    if host == "0.0.0.0":
        raise ConfigError("控制器不允许监听 0.0.0.0")
    if host != LOOPBACK_HOST:
        raise ConfigError(f"控制器只允许监听 {LOOPBACK_HOST}")
    try:
        port = int(port_text.strip())
    except ValueError as exc:
        raise ConfigError("CONTROL_LISTEN 端口必须是整数") from exc
    if port != CONTROL_PORT:
        raise ConfigError(f"控制器端口固定为 {CONTROL_PORT}")
    return host, port


def _env(environ, name: str, default: str = "") -> str:
    value = environ.get(name)
    return default if value is None else str(value).strip()


def _parse_csv(value: str, default: tuple[str, ...]) -> tuple[str, ...]:
    if not value:
        return default
    items = tuple(item.strip() for item in value.split(",") if item.strip())
    return items or default


def _parse_ports(value: str, default: tuple[int, ...]) -> tuple[int, ...]:
    if not value:
        return default
    ports: list[int] = []
    for item in value.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            port = int(item)
        except ValueError as exc:
            raise ConfigError(f"无效健康端口: {item!r}") from exc
        if port <= 0 or port > 65535:
            raise ConfigError(f"健康端口越界: {port}")
        ports.append(port)
    return tuple(ports) or default


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_base_url(url: str, label: str) -> tuple[str, object]:
    if not isinstance(url, str):
        raise ValueError(f"{label} 必须是字符串")
    text = url.strip()
    if not text:
        raise ValueError(f"{label} 不能为空")
    if any(
        ord(ch) < 0x20
        or ord(ch) == 0x7F
        or ch.isspace()
        or ch == "\\"
        for ch in text
    ):
        raise ValueError(f"{label} 含非法字符")
    parsed = urlsplit(text)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError(f"{label} 只支持 http/https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} 不得包含 userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError(f"{label} 不得包含 query/fragment")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError(f"{label} 缺少主机")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} 端口非法") from exc
    if parsed.path not in ("", "/"):
        raise ValueError(f"{label} 不得包含路径")
    return text.rstrip("/"), parsed


def validate_center_url(url: str) -> str:
    """校验中心地址：必须为合法 HTTPS 基址。"""

    text, parsed = _validate_base_url(url, "PADDLEOCR_CTRL_CENTER_URL")
    if parsed.scheme.lower() != "https":
        raise ValueError("PADDLEOCR_CTRL_CENTER_URL 必须使用 HTTPS")
    return text


def _parse_agent_allowed_hosts(environ) -> frozenset[str]:
    raw = _env(environ, "PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS")
    if not raw:
        # 兼容早期审查使用的单数键名；新部署统一用 ALLOWED_HOSTS。
        raw = _env(environ, "PADDLEOCR_CTRL_AGENT_ALLOWED_HOST")
    if not raw:
        return frozenset()
    hosts: set[str] = set()
    for item in raw.split(","):
        text = item.strip()
        if not text:
            continue
        try:
            ip = ipaddress.ip_address(text)
        except ValueError as exc:
            raise ConfigError(
                "PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS 必须是字面 IP"
            ) from exc
        if ip.is_unspecified or ip.is_multicast:
            raise ConfigError(
                "PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS 不能包含未指定或组播地址"
            )
        hosts.add(str(ip))
    return frozenset(hosts)


def validate_agent_url(
    url: str, *, allowed_hosts: frozenset[str] = frozenset()
) -> str:
    """校验 Agent 地址。

    HTTPS 允许任意合法主机；HTTP 只允许回环地址，或
    ``PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS`` 中显式允许的字面 IP。
    """

    text, parsed = _validate_base_url(url, "PADDLEOCR_CTRL_AGENT_URL")
    scheme = parsed.scheme.lower()
    if scheme == "https":
        return text
    host = parsed.hostname or ""
    if _is_loopback_host(host):
        return text
    if "%" in host:
        raise ValueError("PADDLEOCR_CTRL_AGENT_URL HTTP 主机非法")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError(
            "HTTP Agent 只允许回环或显式允许的字面 IP"
        ) from exc
    if ip.is_unspecified or ip.is_multicast:
        raise ValueError("HTTP Agent 主机不能是未指定或组播地址")
    canonical = str(ip)
    if canonical in allowed_hosts:
        return text
    raise ValueError("HTTP Agent 主机不在允许的字面 IP 列表")


def _load_credential(environ, name: str, *, required: bool) -> str | None:
    """按共享安全规则读取凭据；ENABLED 时缺失/不合规 fail-closed。"""

    raw = _env(environ, name)
    if not raw:
        if required:
            raise ConfigError(f"{name} 必须配置")
        return None
    secret = read_secure_secret(raw)
    if secret is None:
        if required:
            raise ConfigError(f"{name} 文件不可用或权限不是 0600")
        return None
    return secret


class RecoveryGuard:
    """把 :class:`RecoveryLock` 适配为 ControllerService 的守卫协议。

    每次 acquire 保存独立 token；release 只释放本次 token，重叠的
    startup/release 不会提前解锁对方。
    """

    def __init__(self, lock: RecoveryLock) -> None:
        self._lock = lock
        self._tokens: list[object] = []

    def acquire(self) -> None:
        token = self._lock.try_hold()
        if token is None:
            raise RuntimeError("recovery lock busy")
        self._tokens.append(token)

    def release(self) -> None:
        if not self._tokens:
            return
        token = self._tokens.pop()
        self._lock.drop(token)


def build_engine_specs(
    settings: ControllerSettings, environ=None
) -> dict[str, EngineSpec]:
    environ = os.environ if environ is None else environ
    vl_spec = EngineSpec(
        name="vl",
        containers=_parse_csv(
            _env(environ, "PADDLEOCR_CTRL_VL_CONTAINERS"),
            DEFAULT_VL_CONTAINERS,
        ),
        health_ports=_parse_ports(
            _env(environ, "PADDLEOCR_CTRL_VL_HEALTH_PORTS"),
            DEFAULT_VL_HEALTH_PORTS,
        ),
        start_timeout_s=settings.vl_start_timeout_s,
    )
    v6_spec = EngineSpec(
        name="v6",
        containers=_parse_csv(
            _env(environ, "PADDLEOCR_CTRL_V6_CONTAINERS"),
            DEFAULT_V6_CONTAINERS,
        ),
        health_ports=_parse_ports(
            _env(environ, "PADDLEOCR_CTRL_V6_HEALTH_PORTS"),
            DEFAULT_V6_HEALTH_PORTS,
        ),
        start_timeout_s=settings.v6_start_timeout_s,
    )
    return {"vl": vl_spec, "v6": v6_spec}


@dataclass
class Runtime:
    """进程内单例资源；``service`` 先 shutdown 再 aclose。"""

    service: ControllerService | MultiCardService
    lease: LeaseClient | None
    agent: AgentClient | None
    engines: EngineManager | None
    probe: httpx.AsyncClient | None
    recovery_guard: RecoveryGuard | None
    center_config: CenterConfigClient | None = None
    front_proxy: FrontProxy | None = None
    heartbeat: HeartbeatLoop | None = None
    ingress: PaIngress | None = None
    multicard: bool = False

    async def aclose(self) -> None:
        if self.recovery_guard is not None:
            # 幂等兜底：service.aclose 取消 release 任务后应已释放。
            self.recovery_guard.release()
        for client in (
            self.ingress,
            self.heartbeat,
            self.front_proxy,
            self.center_config,
            self.probe,
            self.engines,
            self.agent,
            self.lease,
        ):
            if client is None:
                continue
            try:
                await client.aclose()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不覆盖主流程
                LOGGER.error("close resource failed: %s", type(exc).__name__)


def _cleanup_positive_float(
    settings: ControllerSettings,
    environ,
    env_name: str,
    attr: str,
) -> float:
    raw = _env(environ, env_name)
    if raw:
        try:
            value = float(raw)
        except ValueError as exc:
            raise ConfigError(f"{env_name} 必须是数字") from exc
        if not math.isfinite(value) or not (value > 0):
            raise ConfigError(f"{env_name} 必须大于 0")
        return value
    return float(getattr(settings, attr))


def _load_cleanup_token(
    settings: ControllerSettings, environ, *, required: bool
) -> str | None:
    raw = _env(environ, "PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE")
    path = raw or settings.card_cleanup_token_file
    if path is None or (isinstance(path, str) and not path):
        if required:
            raise ConfigError(
                "配置清卡 URL 时必须配置 PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE"
            )
        return None
    secret = read_secure_secret(path)
    if secret is None:
        if required:
            raise ConfigError(
                "PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE 文件不可用或权限不是 0600"
            )
        return None
    return secret


def _build_card_cleaner(
    settings: ControllerSettings, environ
) -> CardCleaner:
    url = _env(environ, "PADDLEOCR_CTRL_CARD_CLEANUP_URL")
    if not url:
        url = (settings.card_cleanup_url or "").strip()
    if not url:
        # 未配置清卡 URL 时忽略遗留的 CA/TIMEOUT/WAIT/TOKEN 配置，
        # 仅保留“GPU 占用即拒绝加载”的默认安全行为。
        return CardCleaner("", None)
    ca_file = _env(environ, "PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE")
    if not ca_file:
        ca_file = (settings.card_cleanup_ca_file or "").strip()
    timeout_s = _cleanup_positive_float(
        settings,
        environ,
        "PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S",
        "card_cleanup_timeout_s",
    )
    wait_s = _cleanup_positive_float(
        settings,
        environ,
        "PADDLEOCR_CTRL_CARD_CLEANUP_WAIT_S",
        "card_cleanup_wait_s",
    )
    token = _load_cleanup_token(
        settings, environ, required=bool(url)
    )
    try:
        if url:
            url = validate_cleanup_url(url)
        return CardCleaner(
            url,
            token,
            ca_file=ca_file,
            timeout_s=timeout_s,
            wait_s=wait_s,
        )
    except ValueError as exc:
        raise ConfigError(f"清卡配置非法: {exc}") from exc


def _build_multicard_runtime(
    settings: ControllerSettings, environ
) -> Runtime:
    """构造多卡模式运行时；cards/中心/Agent 配置缺失时 fail-closed。"""

    card_specs_file = settings.card_specs_file
    if card_specs_file is None:
        raise ConfigError(
            "MULTICARD=1 时必须配置 PADDLEOCR_CTRL_CARD_SPECS_FILE"
        )
    try:
        card_specs = load_card_specs(card_specs_file)
    except OSError as exc:
        raise ConfigError("card specs 文件不可读") from exc
    except ValueError as exc:
        raise ConfigError(f"card specs 文件非法: {exc}") from exc

    center_url = _env(environ, "PADDLEOCR_CTRL_CENTER_URL")
    agent_url = _env(environ, "PADDLEOCR_CTRL_AGENT_URL")
    if not center_url:
        raise ConfigError(
            "MULTICARD=1 时必须配置 PADDLEOCR_CTRL_CENTER_URL"
        )
    if not agent_url:
        raise ConfigError(
            "MULTICARD=1 时必须配置 PADDLEOCR_CTRL_AGENT_URL"
        )
    allowed_agent_hosts = _parse_agent_allowed_hosts(environ)
    try:
        center_url = validate_center_url(center_url)
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    try:
        agent_url = validate_agent_url(
            agent_url, allowed_hosts=allowed_agent_hosts
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc
    center_token = _load_credential(
        environ, "PADDLEOCR_CTRL_CENTER_TOKEN_FILE", required=settings.enabled
    )
    agent_token = _load_credential(
        environ, "PADDLEOCR_CTRL_AGENT_TOKEN_FILE", required=settings.enabled
    )
    ca_file = _env(environ, "PADDLEOCR_CTRL_CENTER_CA_FILE") or None

    center_config = CenterConfigClient(
        center_url,
        center_token,
        ca_file,
        card_specs,
    )
    lease = LeaseClient(
        settings,
        center_url,
        token=center_token,
        ca_file=ca_file,
    )
    agent = AgentClient(settings, agent_url, token=agent_token)
    if settings.container_backend == "docker":
        backend = DockerCliBackend()
    else:
        backend = AgentContainerBackend(agent)
    takeover_ok_path = _env(
        environ,
        "PADDLEOCR_CTRL_TAKEOVER_OK_FILE",
        DEFAULT_TAKEOVER_OK_FILE,
    )
    card_cleaner = _build_card_cleaner(settings, environ)
    service = MultiCardService(
        settings,
        card_specs,
        lease,
        agent,
        backend,
        center_config,
        takeover_ok_path=takeover_ok_path,
        card_cleaner=card_cleaner,
    )
    front_proxy = FrontProxy(service, card_specs)
    heartbeat = HeartbeatLoop(
        service,
        lease,
        interval_s=float(settings.heartbeat_interval_s),
    )
    ingress = None
    if settings.ingress_listen:
        try:
            ingress = PaIngress(
                service,
                card_specs,
                settings,
                timeout=float(settings.ingress_timeout_s),
                placement_wait_s=float(settings.placement_wait_s),
            )
        except ValueError as exc:
            raise ConfigError(f"PA 入口配置非法: {exc}") from exc
    return Runtime(
        service=service,
        lease=lease,
        agent=agent,
        engines=None,
        probe=None,
        recovery_guard=None,
        center_config=center_config,
        front_proxy=front_proxy,
        heartbeat=heartbeat,
        ingress=ingress,
        multicard=True,
    )


def build_runtime(settings: ControllerSettings, environ=None) -> Runtime:
    """构造真实客户端；配置缺失时 fail-closed。"""

    environ = os.environ if environ is None else environ
    if settings.multicard:
        return _build_multicard_runtime(settings, environ)
    center_url = _env(environ, "PADDLEOCR_CTRL_CENTER_URL")
    agent_url = _env(environ, "PADDLEOCR_CTRL_AGENT_URL")
    # ENABLED 启动前先校验凭据，避免带着不可用 token 进入真实动作路径。
    center_token = _load_credential(
        environ, "PADDLEOCR_CTRL_CENTER_TOKEN_FILE", required=settings.enabled
    )
    agent_token = _load_credential(
        environ, "PADDLEOCR_CTRL_AGENT_TOKEN_FILE", required=settings.enabled
    )
    if settings.enabled:
        if not center_url:
            raise ConfigError("ENABLED=1 时必须配置 PADDLEOCR_CTRL_CENTER_URL")
        if not agent_url:
            raise ConfigError("ENABLED=1 时必须配置 PADDLEOCR_CTRL_AGENT_URL")

    lease = None
    if center_url:
        lease = LeaseClient(
            settings,
            center_url,
            token=center_token,
            ca_file=_env(environ, "PADDLEOCR_CTRL_CENTER_CA_FILE") or None,
        )

    agent = None
    if agent_url:
        agent = AgentClient(settings, agent_url, token=agent_token)

    specs = build_engine_specs(settings, environ)
    engines = EngineManager(
        agent, settings, vl_spec=specs["vl"], v6_spec=specs["v6"]
    )

    probe_url = _env(
        environ, "PADDLEOCR_CTRL_TAKEOVER_PROBE_URL", DEFAULT_TAKEOVER_PROBE_URL
    )
    probe_client = httpx.AsyncClient(follow_redirects=False, timeout=5.0)

    async def takeover_probe() -> dict:
        response = await probe_client.get(probe_url)
        if response.status_code != 200:
            raise RuntimeError(f"probe HTTP {response.status_code}")
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("probe payload is not a dict")
        return payload

    state_file = _env(
        environ, "PADDLEOCR_CTRL_STATE_FILE", DEFAULT_STATE_FILE
    )
    takeover_ok_path = _env(
        environ,
        "PADDLEOCR_CTRL_TAKEOVER_OK_FILE",
        DEFAULT_TAKEOVER_OK_FILE,
    )
    recovery_lock_path = _env(
        environ,
        "PADDLEOCR_CTRL_RECOVERY_LOCK_FILE",
        DEFAULT_RECOVERY_LOCK_FILE,
    )
    recovery_guard = RecoveryGuard(RecoveryLock(recovery_lock_path))
    card_cleaner = _build_card_cleaner(settings, environ)
    service = ControllerService(
        settings,
        lease=lease,
        engines=engines,
        agent=agent,
        state_store=StateStore(state_file),
        takeover_probe=takeover_probe,
        takeover_ok_path=takeover_ok_path,
        containers_by_engine={
            "vl": specs["vl"].containers,
            "v6": specs["v6"].containers,
        },
        owner_recheck_s=settings.owner_recheck_s,
        stop_retry_base_s=settings.stop_retry_base_s,
        release_retry_base_s=settings.release_retry_base_s,
        recovery_guard=recovery_guard,
        card_cleaner=card_cleaner,
    )
    return Runtime(
        service=service,
        lease=lease,
        agent=agent,
        engines=engines,
        probe=probe_client,
        recovery_guard=recovery_guard,
    )


def acquire_instance_lock(path: str | os.PathLike[str]) -> int:
    """获取非阻塞 flock 单实例锁；失败抛 :class:`InstanceAlreadyRunning`。"""

    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    fd = os.open(
        lock_path,
        os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0),
        0o600,
    )
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise InstanceAlreadyRunning("控制器单实例锁已被占用") from exc
    try:
        os.ftruncate(fd, 0)
        os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        # pid 仅用于排障，写失败不影响锁本身。
        pass
    return fd


def release_instance_lock(fd: int) -> None:
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


async def _tick_loop(
    service: ControllerService,
    stop_event: asyncio.Event,
    interval_s: float = TICK_INTERVAL_S,
) -> None:
    """每 ``interval_s`` 调一次 tick；异常只记录类型，下一轮继续。"""

    while not stop_event.is_set():
        try:
            await service.tick()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - error 状态也必须继续重试
            LOGGER.error("tick failed: %s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval_s)
        except asyncio.TimeoutError:
            continue


async def serve(settings: ControllerSettings, *, environ=None) -> None:
    """启动回环控制面、周期 tick 与优雅停止。"""

    host, port = parse_listen(settings.control_listen)
    runtime = build_runtime(settings, environ)
    runner: web.AppRunner | None = None
    tick_task: asyncio.Task | None = None
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError):
            signal.signal(sig, lambda *_: stop_event.set())

    try:
        app = create_app(settings, runtime.service)
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host=host, port=port)
        await site.start()
        LOGGER.info(
            "controller listening on %s:%s enabled=%s dry_run=%s takeover=%s",
            host,
            port,
            settings.enabled,
            settings.dry_run,
            settings.takeover,
        )

        if runtime.multicard:
            try:
                await runtime.service.startup()
            except ServiceError as exc:
                # 启动对账失败不得进入可写状态：进程退出等待运维处理。
                LOGGER.error("multicard startup failed: %s", exc.code)
                raise
            except Exception as exc:  # noqa: BLE001
                LOGGER.error(
                    "multicard startup failed: %s", type(exc).__name__
                )
                raise
            if runtime.front_proxy is not None:
                await runtime.front_proxy.start()
            if runtime.ingress is not None:
                try:
                    await runtime.ingress.start()
                except Exception as exc:  # noqa: BLE001 - 端口 bind 失败 fail-closed
                    LOGGER.error(
                        "pa ingress start failed on %s: %s",
                        settings.ingress_listen,
                        type(exc).__name__,
                    )
                    raise ConfigError(
                        f"PA 入口端口绑定失败: {settings.ingress_listen}"
                    ) from exc
            if runtime.heartbeat is not None:
                await runtime.heartbeat.start()
        else:
            # 通过 start_startup() 统一创建 startup_reconcile 任务，避免入口与
            # 并发 ensure 各自启动一次对账。
            startup_task = runtime.service.start_startup()
            try:
                await asyncio.shield(startup_task)
            except ServiceError as exc:
                # 状态机已进入 fail-closed 状态；继续提供 health 供运维观测。
                LOGGER.error("startup reconcile failed: %s", exc.code)
            except Exception as exc:  # noqa: BLE001
                LOGGER.error(
                    "startup reconcile failed: %s", type(exc).__name__
                )

        tick_task = asyncio.create_task(
            _tick_loop(runtime.service, stop_event), name="controller-tick"
        )
        await stop_event.wait()
    finally:
        if tick_task is not None:
            tick_task.cancel()
            with suppress(asyncio.CancelledError):
                await tick_task
        if runtime.heartbeat is not None:
            try:
                await runtime.heartbeat.stop()
            except Exception as exc:  # noqa: BLE001 - 停止路径尽力而为
                LOGGER.error(
                    "heartbeat stop failed: %s", type(exc).__name__
                )
        if runtime.ingress is not None:
            try:
                await runtime.ingress.aclose()
            except Exception as exc:  # noqa: BLE001 - 停止路径尽力而为
                LOGGER.error(
                    "pa ingress close failed: %s", type(exc).__name__
                )
        if runtime.front_proxy is not None:
            try:
                await runtime.front_proxy.aclose()
            except Exception as exc:  # noqa: BLE001 - 停止路径尽力而为
                LOGGER.error(
                    "front proxy close failed: %s", type(exc).__name__
                )
        try:
            await runtime.service.shutdown()
        except Exception as exc:  # noqa: BLE001 - 停止路径尽力而为
            LOGGER.error("shutdown failed: %s", type(exc).__name__)
        await runtime.service.aclose()
        await runtime.aclose()
        if runner is not None:
            await runner.cleanup()


def _configure_logging() -> None:
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )


def main() -> int:
    _configure_logging()
    environ = os.environ
    try:
        settings = ControllerSettings.from_env()
        parse_listen(settings.control_listen)
    except (ConfigError, ValueError) as exc:
        LOGGER.error("invalid controller configuration: %s", exc)
        return 2

    lock_path = _env(environ, "PADDLEOCR_CTRL_LOCK_FILE", DEFAULT_LOCK_FILE)
    try:
        lock_fd = acquire_instance_lock(lock_path)
    except InstanceAlreadyRunning:
        LOGGER.error("another controller instance is already running")
        return 1
    except OSError as exc:
        LOGGER.error("cannot acquire instance lock: %s", type(exc).__name__)
        return 1

    try:
        asyncio.run(serve(settings))
    except ConfigError as exc:
        LOGGER.error("controller configuration error: %s", exc)
        return 2
    except ServiceError as exc:
        LOGGER.error("controller startup failed: %s", exc.code)
        return 1
    except KeyboardInterrupt:
        return 0
    finally:
        release_instance_lock(lock_fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
