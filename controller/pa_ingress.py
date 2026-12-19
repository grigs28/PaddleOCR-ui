"""本机 PA 入口服务（替代旧 Aster 5562 网关）。

监听 ``PADDLEOCR_CTRL_INGRESS_LISTEN``（多卡模式 70/71 为 ``0.0.0.0:5562``）：

- ``POST /layout-parsing`` -> vl；``POST /ocr`` -> v6；
- 携带 ``X-Aster-Placement-Id`` 的请求走中心 placement adopt 路径：只向中心
  ``/api/cluster/lease/adopt`` 兑换租约（绝不 acquire），绑定指定卡片槽位、
  等待加载/容量，流式转发到该卡 upstream；
- 无 placement 头的直连请求保留兼容路径：调用本机控制器 ``/ensure``、
  ``/touch``，经前端代理选择实例并转发；
- ``GET /health`` 返回中心 BFF 观测所需字段，不泄漏租约/令牌/错误详情。

所有错误响应只返回稳定脱敏 error code；逐跳头不转发，禁止重定向与越界路径。
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import math
import re
import secrets
from typing import AsyncIterator
from urllib.parse import unquote, urlsplit

import aiohttp
from aiohttp import web
from yarl import URL

from controller import __version__ as CONTROLLER_VERSION
from controller.api import read_controller_token
from controller.center_config import placement_group_id
from controller.front_proxy import (
    CHUNK_SIZE,
    REQUEST_SKIP_HEADERS,
    RESPONSE_SKIP_HEADERS,
    _connection_tokens,
    _copy_headers,
    _is_loopback_host,
    build_upstream_target,
    parse_loopback_listen,
    validate_loopback_upstream,
    validate_request_path,
)
from controller.multicard import (
    PlacementError,
    PlacementNotAdmittedError,
)
from controller.service import (
    EngineLoadTimeoutError,
    EngineNotLoadedError,
    LeaseWaitTimeoutError,
    ReleaseConflictError,
    ServiceError,
)

LOGGER = logging.getLogger("paddleocr.controller.pa_ingress")

PLACEMENT_ID_RE = re.compile(r"plc_[A-Za-z0-9._:-]{1,127}")
GROUP_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
REQUEST_ID_HEADER_RE = re.compile(r"^[\x21-\x7e]{1,256}$")
HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
ERROR_CODE_RE = re.compile(r"^[a-z0-9_]{1,64}$")
INTERNAL_REQUEST_HEADER = "X-PA-Internal-Request-Id"
INTERNAL_REQUEST_HEADER_LOWER = INTERNAL_REQUEST_HEADER.lower()

PLACEMENT_HEADERS = {
    "placement_id": "x-aster-placement-id",
    "request_id": "x-aster-request-id",
    "attempt_id": "x-aster-attempt-id",
    "model": "x-aster-model",
    "group_id": "x-aster-group-id",
    "gpus": "x-aster-gpus",
    "workers": "x-aster-workers",
    "mem_budget_mb": "x-aster-mem-budget-mb",
}
ALL_PLACEMENT_HEADERS = frozenset(PLACEMENT_HEADERS.values())
ENGINE_BY_PATH = {"/layout-parsing": "vl", "/ocr": "v6"}
ENGINE_ORDER = ("vl", "v6")
DEFAULT_TIMEOUT_S = 3600.0
DEFAULT_ENSURE_WAIT_S = 180.0
DEFAULT_PLACEMENT_WAIT_S = 600.0
LEGACY_HEARTBEAT_INTERVAL_S = 30.0
CONTROL_TIMEOUT_S = 30.0


def parse_ingress_listen(value: str) -> tuple[str, int]:
    """解析入口监听地址；允许 0.0.0.0 / 回环 / 字面 IP 与合法主机名。"""

    if not isinstance(value, str):
        raise ValueError("ingress_listen 必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError("ingress_listen 不能为空")
    if any(
        ord(ch) < 0x20
        or ord(ch) == 0x7F
        or ch.isspace()
        or ch in "/\\?#@"
        for ch in text
    ):
        raise ValueError("ingress_listen 含非法字符")
    if text.startswith("["):
        host, sep, port_text = text[1:].partition("]:")
        if not sep:
            raise ValueError("ingress_listen 必须是 host:port")
        try:
            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ValueError("ingress_listen IPv6 地址非法") from exc
    else:
        host, sep, port_text = text.rpartition(":")
        if not sep or not host or ":" in host:
            raise ValueError("ingress_listen 必须是 host:port")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            if not HOSTNAME_RE.match(host):
                raise ValueError("ingress_listen 主机非法")
    if not port_text.isascii() or not port_text.isdigit():
        raise ValueError("ingress_listen 端口必须是整数")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError("ingress_listen 端口超出范围")
    return host, port


def _header_values(headers, name: str) -> list[str]:
    lowered = name.lower()
    getall = getattr(headers, "getall", None)
    if callable(getall):
        try:
            values = getall(name, [])
        except TypeError:
            try:
                values = getall(name)
            except KeyError:
                values = []
        if isinstance(values, (list, tuple)):
            return [str(item) for item in values]
        if values is None:
            return []
        return [str(values)]
    try:
        items = headers.items()
    except Exception:  # noqa: BLE001
        return []
    found: list[str] = []
    for key, val in items:
        if str(key).lower() == lowered:
            if isinstance(val, (list, tuple)):
                found.extend(str(item) for item in val)
            else:
                found.append(str(val))
    return found


def _single_header(headers, name: str) -> str | None:
    values = _header_values(headers, name)
    if not values:
        return None
    if len(values) != 1:
        raise ValueError("重复请求头")
    return values[0].strip()


def has_any_placement_header(headers) -> bool:
    for name in ALL_PLACEMENT_HEADERS:
        if _header_values(headers, name):
            return True
    return False


def parse_placement_headers(headers, *, engine: str, card_specs) -> dict | None:
    """解析受信 placement 头。

    无任何 placement 头返回 ``None``（兼容直连路径）；存在部分/缺失/非法头
    一律抛 ``ValueError``（fail-closed）。
    """

    if engine not in ENGINE_ORDER:
        raise ValueError("未知引擎")
    if not has_any_placement_header(headers):
        return None

    def require(name: str) -> str:
        try:
            value = _single_header(headers, PLACEMENT_HEADERS[name])
        except ValueError as exc:
            raise ValueError(f"{name} 请求头重复") from exc
        if value is None or value == "":
            raise ValueError(f"缺少 {name} 请求头")
        return value

    placement_id = require("placement_id")
    if not PLACEMENT_ID_RE.fullmatch(placement_id):
        raise ValueError("placement_id 非法")
    request_id = require("request_id")
    attempt_id = require("attempt_id")

    def valid_meta_text(value: str, label: str) -> None:
        if (
            not value
            or len(value) > 256
            or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
        ):
            raise ValueError(f"{label} 非法")

    valid_meta_text(request_id, "request_id")
    valid_meta_text(attempt_id, "attempt_id")
    model = require("model")
    if model != engine:
        raise ValueError("model 与路径引擎不匹配")
    raw_gpus = require("gpus")
    try:
        parsed_gpus = json.loads(raw_gpus)
    except (ValueError, TypeError) as exc:
        raise ValueError("gpus 非法") from exc
    if (
        not isinstance(parsed_gpus, list)
        or not parsed_gpus
        or len(parsed_gpus) > 64
    ):
        raise ValueError("gpus 非法")
    gpus: list[int] = []
    for item in parsed_gpus:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError("gpus 非法")
        if item in gpus:
            raise ValueError("gpus 非法")
        gpus.append(item)
    gpus.sort()
    if len(gpus) != 1:
        raise ValueError("gpus 必须是单卡")
    gpu = gpus[0]
    card = card_specs.cards.get(gpu)
    if card is None:
        raise ValueError("gpu 不在本机卡片配置中")
    group_id = require("group_id")
    if not GROUP_ID_RE.fullmatch(group_id):
        raise ValueError("group_id 非法")
    if group_id != placement_group_id([gpu]):
        raise ValueError("group_id 与中心规则不一致")

    def require_uint(name: str, *, minimum: int) -> int:
        raw = require(name)
        if not raw.isascii() or not raw.isdigit():
            raise ValueError(f"{name} 非法")
        if len(raw) > 1 and raw.startswith("0"):
            raise ValueError(f"{name} 非法")
        value = int(raw)
        if value < minimum:
            raise ValueError(f"{name} 非法")
        return value

    workers = require_uint("workers", minimum=1)
    try:
        raw_mem = _single_header(
            headers, PLACEMENT_HEADERS["mem_budget_mb"]
        )
    except ValueError as exc:
        raise ValueError("mem_budget_mb 请求头重复") from exc
    if raw_mem is None or raw_mem == "":
        mem = 0
    else:
        if not raw_mem.isascii() or not raw_mem.isdigit():
            raise ValueError("mem_budget_mb 非法")
        if len(raw_mem) > 1 and raw_mem.startswith("0"):
            raise ValueError("mem_budget_mb 非法")
        mem = int(raw_mem)
        if mem < 0:
            raise ValueError("mem_budget_mb 非法")
    return {
        "placement_id": placement_id,
        "request_id": request_id,
        "attempt_id": attempt_id,
        "domain": "PADDLEOCR",
        "model": model,
        "group_id": group_id,
        "gpus": [gpu],
        "workers": workers,
        "mem_budget_mb": mem,
    }


def validate_host_header(headers) -> None:
    """校验唯一且语法合法的 Host 头（禁止 userinfo/空白/控制字符/非法端口）。"""

    values = _header_values(headers, "host")
    if len(values) != 1:
        raise ValueError("Host 缺失或重复")
    host = values[0]
    if not host or host != host.strip() or len(host) > 255:
        raise ValueError("Host 非法")
    if any(
        ord(ch) <= 0x20
        or ord(ch) == 0x7F
        or ch in "/\\?#@,"
        for ch in host
    ):
        raise ValueError("Host 非法")
    if host.startswith("["):
        hostpart, sep, rest = host[1:].partition("]")
        if not sep or not hostpart:
            raise ValueError("Host 非法")
        try:
            ipaddress.IPv6Address(hostpart)
        except ValueError as exc:
            raise ValueError("Host 非法") from exc
        if rest:
            if not rest.startswith(":"):
                raise ValueError("Host 非法")
            port_text = rest[1:]
            if (
                not port_text
                or not port_text.isascii()
                or not port_text.isdigit()
                or not 1 <= int(port_text) <= 65535
            ):
                raise ValueError("Host 端口非法")
        return
    if host.count(":") > 1:
        raise ValueError("Host 非法")
    hostpart, sep, port_text = host.partition(":")
    if sep:
        if (
            not port_text
            or not port_text.isascii()
            or not port_text.isdigit()
            or not 1 <= int(port_text) <= 65535
        ):
            raise ValueError("Host 端口非法")
    if not hostpart:
        raise ValueError("Host 非法")
    try:
        ipaddress.ip_address(hostpart)
        return
    except ValueError:
        pass
    if not HOSTNAME_RE.match(hostpart):
        raise ValueError("Host 非法")


def validate_ingress_path(raw_path) -> str:
    """只接受 origin-form 且无越界段/编码穿越的请求路径。"""

    validate_request_path(raw_path)
    path_only = raw_path.split("?", 1)[0]
    decoded = unquote(path_only)
    if not decoded.startswith("/") or decoded.startswith("//"):
        raise ValueError("请求路径非法")
    if "\\" in decoded or "#" in decoded:
        raise ValueError("请求路径非法")
    for ch in decoded:
        if ord(ch) < 0x20 or ord(ch) == 0x7F:
            raise ValueError("请求路径非法")
    if any(segment in ("..", ".") for segment in decoded.split("/")):
        raise ValueError("请求路径越界")
    return raw_path


def _default_client_factory(timeout: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout),
        auto_decompress=False,
        skip_auto_headers={"Accept-Encoding"},
    )


async def _iter_request_body(request: web.Request) -> AsyncIterator[bytes]:
    while True:
        chunk = await request.content.read(CHUNK_SIZE)
        if not chunk:
            return
        yield chunk


def _error_response(status: int, code: str) -> web.Response:
    if not isinstance(code, str) or not ERROR_CODE_RE.match(code):
        code = "internal_error"
    return web.json_response({"error": code}, status=status)


def _not_admitted_response(
    status: int, placement_id: str, retryable: bool
) -> web.Response:
    """节点/中心 placement not_admitted 严格外部契约。"""

    if status not in (400, 429, 503):
        status = 400
    pid = placement_id if isinstance(placement_id, str) else ""
    return web.json_response(
        {
            "error": "not_admitted",
            "executed": False,
            "placement_id": pid[:256],
        },
        status=status,
        headers={
            "X-Aster-Not-Admitted-Retryable": "1" if retryable else "0"
        },
    )


def placement_id_hint(headers) -> str:
    """尽力从请求头提取 placement_id（校验失败时用于 not_admitted 响应）。"""

    try:
        values = _header_values(headers, PLACEMENT_HEADERS["placement_id"])
    except Exception:  # noqa: BLE001
        return ""
    if not values:
        return ""
    return str(values[0]).strip()[:256]


@web.middleware
async def _security_middleware(request, handler):
    try:
        validate_ingress_path(request.raw_path)
        validate_host_header(request.headers)
    except ValueError:
        return _error_response(400, "bad_request")
    return await handler(request)


class PaIngress:
    """本机 PA placement 入口（5562）与直连兼容路径。"""

    def __init__(
        self,
        service,
        card_specs,
        settings,
        *,
        listen: str | None = None,
        timeout: float | None = None,
        placement_wait_s: float | None = None,
        controller_url: str | None = None,
        controller_token: str | None = None,
        client_factory=None,
        ensure_wait_s: float = DEFAULT_ENSURE_WAIT_S,
        heartbeat_interval_s: float = LEGACY_HEARTBEAT_INTERVAL_S,
    ) -> None:
        self._service = service
        self._card_specs = card_specs
        self._settings = settings
        if listen is None:
            listen = getattr(settings, "ingress_listen", "")
        if not isinstance(listen, str):
            raise ValueError("ingress_listen 必须是字符串")
        self._listen_text = listen.strip()
        if self._listen_text:
            self._listen_host, self._listen_port = parse_ingress_listen(
                self._listen_text
            )
        else:
            self._listen_host = None
            self._listen_port = None
        if timeout is None:
            timeout = float(
                getattr(settings, "ingress_timeout_s", DEFAULT_TIMEOUT_S)
            )
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not (float(timeout) > 0)
        ):
            raise ValueError("timeout 必须是正数")
        self._timeout = float(timeout)
        if placement_wait_s is None:
            placement_wait_s = float(
                getattr(
                    settings,
                    "placement_wait_s",
                    DEFAULT_PLACEMENT_WAIT_S,
                )
            )
        if (
            isinstance(placement_wait_s, bool)
            or not isinstance(placement_wait_s, (int, float))
            or not (float(placement_wait_s) > 0)
        ):
            raise ValueError("placement_wait_s 必须是正数")
        self._placement_wait_s = float(placement_wait_s)
        if (
            isinstance(ensure_wait_s, bool)
            or not isinstance(ensure_wait_s, (int, float))
            or not (float(ensure_wait_s) > 0)
        ):
            raise ValueError("ensure_wait_s 必须是正数")
        self._ensure_wait_s = float(ensure_wait_s)
        if (
            isinstance(heartbeat_interval_s, bool)
            or not isinstance(heartbeat_interval_s, (int, float))
            or not (float(heartbeat_interval_s) > 0)
        ):
            raise ValueError("heartbeat_interval_s 必须是正数")
        self._legacy_hb_interval_s = float(heartbeat_interval_s)
        self._controller_url = self._normalize_controller_url(
            controller_url, settings
        )
        self._controller_token = controller_token
        self._client_factory = client_factory or _default_client_factory
        self._client = None
        self._runners: list[web.AppRunner] = []
        self._address: tuple[str, int] | None = None
        self._started = False

    @staticmethod
    def _normalize_controller_url(controller_url, settings) -> str:
        raw = controller_url
        if raw is None:
            listen = str(getattr(settings, "control_listen", "") or "").strip()
            if not listen:
                return ""
            raw = (
                listen
                if listen.startswith(("http://", "https://"))
                else f"http://{listen}"
            )
        if not isinstance(raw, str):
            raise ValueError("controller_url 必须是字符串")
        text = raw.strip()
        if not text:
            return ""
        parsed = urlsplit(text)
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError("controller_url 只支持 http/https")
        if (
            parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or parsed.path not in ("", "/")
            or not parsed.hostname
        ):
            raise ValueError("controller_url 非法")
        return text.rstrip("/")

    @property
    def started(self) -> bool:
        return self._started

    @property
    def address(self) -> tuple[str, int] | None:
        return self._address

    @property
    def addresses(self) -> dict[str, tuple[str, int]]:
        return {"ingress": self._address} if self._address else {}

    @property
    def listen(self) -> tuple[str, int | None] | None:
        if self._listen_host is None:
            return None
        return self._listen_host, self._listen_port

    @property
    def host(self) -> str | None:
        return self._listen_host

    @property
    def port(self) -> int | None:
        return self._listen_port

    async def start(self) -> None:
        if self._started:
            return
        if self._listen_host is None or self._listen_port is None:
            LOGGER.info("pa ingress disabled (empty ingress_listen)")
            return
        client = self._client_factory(self._timeout)
        if inspect.isawaitable(client):
            client = await client
        self._client = client
        app = web.Application(
            client_max_size=0, middlewares=[_security_middleware]
        )
        app.router.add_get("/health", self._handle_health)
        app.router.add_post(
            "/layout-parsing", self._make_inference_handler("vl")
        )
        app.router.add_post("/ocr", self._make_inference_handler("v6"))
        app.router.add_route("*", "/{tail:.*}", self._handle_not_found)
        runner = web.AppRunner(app, access_log=None)
        try:
            await runner.setup()
            site = web.TCPSite(
                runner, host=self._listen_host, port=self._listen_port
            )
            await site.start()
        except BaseException as exc:
            try:
                await runner.cleanup()
            except Exception:  # noqa: BLE001
                pass
            self._client = None
            await self._close_client(client)
            LOGGER.error(
                "pa ingress bind/start failed on %s:%s: %s",
                self._listen_host,
                self._listen_port,
                type(exc).__name__,
            )
            raise
        bound = (
            runner.addresses[0]
            if runner.addresses
            else (self._listen_host, self._listen_port)
        )
        self._runners = [runner]
        self._address = (str(bound[0]), int(bound[1]))
        self._started = True
        LOGGER.info(
            "pa ingress listening on %s:%s",
            self._address[0],
            self._address[1],
        )

    async def aclose(self) -> None:
        runners = self._runners
        client = self._client
        self._runners = []
        self._address = None
        self._client = None
        self._started = False
        for runner in reversed(runners):
            try:
                await runner.cleanup()
            except Exception as exc:  # noqa: BLE001
                LOGGER.warning(
                    "pa ingress runner cleanup failed: %s",
                    type(exc).__name__,
                )
        await self._close_client(client)

    async def _close_client(self, client) -> None:
        if client is None:
            return
        close = getattr(client, "close", None)
        if close is None:
            return
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as exc:  # noqa: BLE001
            LOGGER.warning(
                "pa ingress client close failed: %s", type(exc).__name__
            )

    async def _handle_not_found(
        self, request: web.Request
    ) -> web.StreamResponse:
        if request.path in ENGINE_BY_PATH and request.method != "POST":
            return _error_response(405, "method_not_allowed")
        if request.path == "/health" and request.method != "GET":
            return _error_response(405, "method_not_allowed")
        return _error_response(404, "not_found")

    @staticmethod
    def _normalize_health_payload(raw: dict) -> dict:
        raw = raw if isinstance(raw, dict) else {}
        raw_controller = raw.get("controller")
        raw_controller = (
            raw_controller if isinstance(raw_controller, dict) else {}
        )
        controller_state = raw_controller.get("state")
        if not isinstance(controller_state, str) or not controller_state:
            controller_state = "disabled"
        raw_engines = raw.get("engines")
        raw_engines = raw_engines if isinstance(raw_engines, dict) else {}
        engines = {}
        for engine in ENGINE_ORDER:
            node = raw_engines.get(engine)
            node = node if isinstance(node, dict) else {}
            ready = node.get("ready")
            state = node.get("state")
            engines[engine] = {
                "ready": bool(ready) if isinstance(ready, bool) else False,
                "state": (
                    str(state)
                    if isinstance(state, str) and state
                    else "idle"
                ),
            }
        serving = raw.get("serving", 0)
        waiting = raw.get("waiting", 0)
        if isinstance(serving, bool) or not isinstance(serving, int) or serving < 0:
            serving = 0
        if isinstance(waiting, bool) or not isinstance(waiting, int) or waiting < 0:
            waiting = 0
        oldest = raw.get("oldest_wait_s", 0.0)
        try:
            if (
                isinstance(oldest, bool)
                or not isinstance(oldest, (int, float))
                or not math.isfinite(float(oldest))
                or float(oldest) < 0
            ):
                oldest = 0.0
            else:
                oldest = float(oldest)
        except (TypeError, ValueError, OverflowError):
            oldest = 0.0
        if waiting == 0:
            oldest = 0.0
        gateway = raw.get("gateway")
        if not isinstance(gateway, str) or not gateway:
            gateway = CONTROLLER_VERSION
        return {
            "ok": True,
            "gateway": gateway,
            "domain": "PADDLEOCR",
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
            "controller": {
                "ok": True,
                "state": controller_state,
            },
            "engines": engines,
            "engines_state": "known",
            "serving": int(serving),
            "waiting": int(waiting),
            "oldest_wait_s": float(oldest),
        }

    async def _handle_health(self, request: web.Request) -> web.Response:
        try:
            builder = getattr(self._service, "pa_health_snapshot", None)
            if callable(builder):
                payload = builder()
            else:
                payload = self._fallback_health()
            payload = self._normalize_health_payload(payload)
        except Exception as exc:  # noqa: BLE001 - 健康检查不得泄露内部异常
            LOGGER.error("pa health failed: %s", type(exc).__name__)
            return web.json_response(
                {
                    "ok": False,
                    "gateway": CONTROLLER_VERSION,
                    "domain": "PADDLEOCR",
                    "lifecycle_owner": "paddleocr-controller",
                    "lease_management": False,
                    "container_management": False,
                    "controller": {"ok": False, "state": "unknown"},
                    "engines_state": "unknown",
                    "engines": {
                        "vl": {"ready": False, "state": "unknown"},
                        "v6": {"ready": False, "state": "unknown"},
                    },
                    "serving": 0,
                    "waiting": 0,
                    "oldest_wait_s": 0.0,
                },
                status=503,
            )
        return web.json_response(payload)

    def _fallback_health(self) -> dict:
        snapshot = self._service.health_snapshot()
        engines_src = snapshot.get("engines") or {}
        inflight = snapshot.get("inflight") or {}
        engines = {}
        for engine in ENGINE_ORDER:
            item = engines_src.get(engine) or {}
            loaded = bool(item.get("loaded"))
            engines[engine] = {
                "ready": loaded,
                "state": str(item.get("state") or "idle"),
            }
        serving = int(inflight.get("total", 0) or 0)
        waiting = int(snapshot.get("ensure_waiters", 0) or 0)
        return {
            "ok": True,
            "gateway": CONTROLLER_VERSION,
            "domain": "PADDLEOCR",
            "lifecycle_owner": "paddleocr-controller",
            "lease_management": False,
            "container_management": False,
            "controller": {
                "ok": True,
                "state": str(snapshot.get("state") or "idle"),
            },
            "engines_state": "known",
            "engines": engines,
            "serving": max(0, serving),
            "waiting": max(0, waiting),
            "oldest_wait_s": 0.0,
        }

    def _make_inference_handler(self, engine: str):
        async def handler(request: web.Request) -> web.StreamResponse:
            return await self._handle_inference(engine, request)

        return handler

    async def _handle_inference(
        self, engine: str, request: web.Request
    ) -> web.StreamResponse:
        try:
            placement = parse_placement_headers(
                request.headers, engine=engine, card_specs=self._card_specs
            )
        except ValueError:
            return _not_admitted_response(
                400, placement_id_hint(request.headers), False
            )
        if placement is not None:
            return await self._handle_placement(engine, request, placement)
        return await self._handle_direct(engine, request)

    async def _handle_placement(
        self,
        engine: str,
        request: web.Request,
        placement: dict,
    ) -> web.StreamResponse:
        pid = placement.get("placement_id", "")
        try:
            adopt = getattr(self._service, "adopt_placement", None)
            if not callable(adopt):
                return _not_admitted_response(503, pid, True)
            reservation = await adopt(
                placement, wait_s=self._placement_wait_s
            )
        except asyncio.CancelledError:
            raise
        except PlacementNotAdmittedError as exc:
            return _not_admitted_response(
                getattr(exc, "http_status", 400),
                getattr(exc, "placement_id", "") or pid,
                bool(getattr(exc, "retryable", False)),
            )
        except ValueError:
            return _not_admitted_response(400, pid, False)
        except PlacementError as exc:
            return _error_response(
                getattr(exc, "http_status", 503), exc.code
            )
        except ServiceError as exc:
            return self._service_error_response(exc)
        except Exception as exc:  # noqa: BLE001 - 脱敏
            LOGGER.error("placement adopt failed: %s", type(exc).__name__)
            return _error_response(503, "placement_unavailable")

        try:
            try:
                upstream = validate_loopback_upstream(
                    self._service.instance_upstream(engine, reservation.gpu)
                )
            except Exception as exc:  # noqa: BLE001 - 配置问题不泄漏细节
                LOGGER.warning(
                    "pa ingress invalid upstream engine=%s gpu=%s: %s",
                    engine,
                    getattr(reservation, "gpu", "?"),
                    type(exc).__name__,
                )
                return _error_response(502, "invalid_upstream")
            try:
                target = build_upstream_target(
                    upstream, request.raw_path
                )
            except ValueError:
                return _error_response(400, "bad_request")
            return await self._forward_stream(request, target)
        finally:
            await self._release_placement(reservation)

    def _service_error_response(self, exc: ServiceError) -> web.Response:
        http_status = getattr(exc, "http_status", None)
        if isinstance(http_status, int) and not isinstance(
            http_status, bool
        ) and 400 <= http_status <= 599:
            return _error_response(http_status, exc.code)
        if isinstance(
            exc,
            (
                LeaseWaitTimeoutError,
                EngineLoadTimeoutError,
            ),
        ):
            return _error_response(504, exc.code)
        if exc.code in ("lease_wait_timeout", "engine_load_timeout"):
            return _error_response(504, exc.code)
        if isinstance(exc, (EngineNotLoadedError, ReleaseConflictError)):
            return _error_response(409, exc.code)
        if exc.code in ("release_conflict", "engine_not_loaded"):
            return _error_response(409, exc.code)
        return _error_response(503, exc.code)

    async def _release_placement(self, reservation) -> None:
        sync_release = getattr(
            self._service, "release_placement_selection", None
        )
        if callable(sync_release):
            try:
                result = sync_release(reservation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                LOGGER.error(
                    "pa ingress release failed: %s", type(exc).__name__
                )
                return
            if inspect.isawaitable(result):
                await self._await_release(result)
            return
        release = getattr(self._service, "release_placement", None)
        if callable(release):
            try:
                result = release(reservation)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                LOGGER.error(
                    "pa ingress release failed: %s", type(exc).__name__
                )
                return
            if inspect.isawaitable(result):
                await self._await_release(result)

    async def _await_release(self, result) -> None:
        task = asyncio.ensure_future(result)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            try:
                await task
            except BaseException as exc:  # noqa: BLE001
                if not isinstance(exc, asyncio.CancelledError):
                    LOGGER.error(
                        "pa ingress release failed: %s",
                        type(exc).__name__,
                    )
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.error(
                "pa ingress release failed: %s", type(exc).__name__
            )

    def _read_controller_token(self) -> str | None:
        if self._controller_token:
            return self._controller_token
        try:
            return read_controller_token(self._settings)
        except Exception as exc:  # noqa: BLE001
            LOGGER.error(
                "read controller token failed: %s", type(exc).__name__
            )
            return None

    async def _handle_direct(
        self, engine: str, request: web.Request
    ) -> web.StreamResponse:
        try:
            front_listen = self._card_specs.front[engine]["listen"]
            host, port = parse_loopback_listen(front_listen)
            base = f"http://{host}:{port}"
            target = build_upstream_target(base, request.raw_path)
        except Exception as exc:  # noqa: BLE001
            LOGGER.error(
                "pa ingress invalid front listen engine=%s: %s",
                engine,
                type(exc).__name__,
            )
            return _error_response(502, "invalid_upstream")
        token = self._read_controller_token()
        if not token or not self._controller_url:
            return _error_response(503, "controller_unavailable")
        request_id = "gw-" + secrets.token_hex(12)
        status = await self._control_post(
            "/ensure",
            {
                "engine": engine,
                "request_id": request_id,
                "wait_s": int(self._ensure_wait_s),
            },
            token,
            timeout=aiohttp.ClientTimeout(
                total=self._ensure_wait_s + 30.0
            ),
        )
        if status is None:
            return _error_response(503, "controller_unavailable")
        if status != 200:
            return self._control_error_response(status)
        touch_status = await self._control_post(
            "/touch",
            {
                "engine": engine,
                "request_id": request_id,
                "phase": "start",
            },
            token,
        )
        if touch_status != 200:
            await self._control_post(
                "/touch",
                {
                    "engine": engine,
                    "request_id": request_id,
                    "phase": "end",
                },
                token,
            )
            if touch_status is None:
                return _error_response(503, "controller_unavailable")
            return self._control_error_response(touch_status)

        hb_task = asyncio.create_task(
            self._legacy_heartbeat(engine, request_id, token),
            name="pa-ingress-legacy-heartbeat",
        )
        try:
            return await self._forward_stream(
                request, target, internal_request_id=request_id
            )
        finally:
            hb_task.cancel()
            try:
                await hb_task
            except (asyncio.CancelledError, Exception):
                pass
            await self._best_effort_touch_end(engine, request_id, token)

    async def _legacy_heartbeat(
        self, engine: str, request_id: str, token: str
    ) -> None:
        while True:
            await asyncio.sleep(self._legacy_hb_interval_s)
            status = await self._control_post(
                "/touch",
                {
                    "engine": engine,
                    "request_id": request_id,
                    "phase": "heartbeat",
                },
                token,
            )
            if status is None:
                LOGGER.debug("legacy heartbeat transport error")

    async def _best_effort_touch_end(
        self, engine: str, request_id: str, token: str
    ) -> None:
        try:
            await self._control_post(
                "/touch",
                {
                    "engine": engine,
                    "request_id": request_id,
                    "phase": "end",
                },
                token,
                timeout=aiohttp.ClientTimeout(total=5.0),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            LOGGER.debug(
                "legacy touch end failed: %s", type(exc).__name__
            )

    def _control_error_response(self, status: int) -> web.Response:
        if status == 504:
            return _error_response(504, "engine_load_timeout")
        if status == 409:
            return _error_response(409, "engine_not_loaded")
        if status == 400:
            return _error_response(400, "bad_request")
        return _error_response(503, "controller_unavailable")

    async def _control_post(
        self,
        path: str,
        body: dict,
        token: str,
        *,
        timeout=None,
    ) -> int | None:
        client = self._client
        if client is None or not self._controller_url:
            return None
        headers = {
            "X-Controller-Token": token,
            "Accept-Encoding": "identity",
        }
        kwargs = {
            "json": body,
            "headers": headers,
            "allow_redirects": False,
        }
        if timeout is not None:
            kwargs["timeout"] = timeout
            if hasattr(timeout, "total") and timeout.total is not None:
                kwargs["timeout"] = aiohttp.ClientTimeout(total=timeout.total)
            else:
                kwargs["timeout"] = timeout
        try:
            async with client.post(
                f"{self._controller_url}{path}", **kwargs
            ) as response:
                return int(response.status)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 不泄漏令牌/正文
            LOGGER.warning(
                "pa ingress controller %s failed: %s",
                path,
                type(exc).__name__,
            )
            return None

    async def _forward_stream(
        self,
        request: web.Request,
        target: str,
        *,
        timeout=None,
        internal_request_id: str | None = None,
    ) -> web.StreamResponse:
        client = self._client
        if client is None:
            return _error_response(503, "ingress_not_started")
        # 转发前再次校验目标 origin（防越界/非回环）。
        try:
            parsed = URL(target)
            if parsed.scheme != "http" or parsed.host is None:
                raise ValueError("target invalid")
            if parsed.user is not None or parsed.password is not None:
                raise ValueError("target userinfo invalid")
            if not _is_loopback_host(parsed.host):
                raise ValueError("target must be loopback")
            if parsed.port is not None and not 1 <= int(parsed.port) <= 65535:
                raise ValueError("target port invalid")
        except Exception:
            return _error_response(400, "bad_request")
        skip_headers = REQUEST_SKIP_HEADERS | frozenset(
            {INTERNAL_REQUEST_HEADER_LOWER}
        )
        headers = _copy_headers(request.headers, skip_headers)
        if internal_request_id:
            headers[INTERNAL_REQUEST_HEADER] = internal_request_id
        data = (
            _iter_request_body(request) if request.can_read_body else None
        )
        prepared = False
        response: web.StreamResponse | None = None
        try:
            kwargs = {
                "headers": headers,
                "data": data,
                "allow_redirects": False,
            }
            if timeout is not None:
                kwargs["timeout"] = timeout
            async with client.request(
                request.method, target, **kwargs
            ) as upstream_resp:
                response_headers = _copy_headers(
                    upstream_resp.headers, RESPONSE_SKIP_HEADERS
                )
                resp_kwargs = {
                    "status": upstream_resp.status,
                    "headers": response_headers,
                }
                if upstream_resp.reason:
                    resp_kwargs["reason"] = upstream_resp.reason
                response = web.StreamResponse(**resp_kwargs)
                await response.prepare(request)
                prepared = True
                async for chunk in upstream_resp.content.iter_any():
                    if chunk:
                        await response.write(chunk)
                await response.write_eof()
                return response
        except asyncio.CancelledError:
            raise
        except (
            aiohttp.ClientError,
            asyncio.TimeoutError,
            OSError,
            ValueError,
        ) as exc:
            LOGGER.warning(
                "pa ingress upstream failed: %s", type(exc).__name__
            )
            if prepared and response is not None:
                return response
            return _error_response(502, "upstream_error")


PlacementIngress = PaIngress
