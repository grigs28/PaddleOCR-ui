"""多卡模式本地 HTTP 前端代理。

监听 ``cards.json`` 中 ``front.vl`` / ``front.v6`` 的回环地址，按引擎向
:class:`controller.multicard.MultiCardService` 申请一个已加载且未满容量的
实例（最少 active 优先），把 ``method/path/query/headers/body`` 流式转发到该
实例的 upstream，并在 ``finally`` 中释放代理占用。

无可用实例时最多等待 ``NO_INSTANCE_WAIT_S``（5 秒），超时返回 503
``{"error": "engine_not_loaded"}``；upstream 只允许 ``http://`` 回环地址。
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import logging
import re
from typing import AsyncIterator
from urllib.parse import urlsplit

import aiohttp
from aiohttp import web
from multidict import CIMultiDict
from yarl import URL

LOGGER = logging.getLogger("paddleocr.controller.front_proxy")

ENGINES = ("vl", "v6")
NO_INSTANCE_WAIT_S = 5.0
DEFAULT_TIMEOUT_S = 3600.0
CHUNK_SIZE = 64 * 1024

# RFC 7230 逐跳头；不得跨代理转发。
HOP_BY_HOP_HEADERS = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "proxy-connection",
        "te",
        "trailer",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
INTERNAL_REQUEST_HEADER = "X-PA-Internal-Request-Id"
INTERNAL_REQUEST_HEADER_LOWER = INTERNAL_REQUEST_HEADER.lower()
REQUEST_SKIP_HEADERS = HOP_BY_HOP_HEADERS | frozenset(
    {"host", INTERNAL_REQUEST_HEADER_LOWER}
)
RESPONSE_SKIP_HEADERS = HOP_BY_HOP_HEADERS
INTERNAL_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def parse_loopback_listen(value) -> tuple[str, int]:
    """解析 ``host:port`` / ``[::1]:port`` 回环监听地址。"""

    if not isinstance(value, str):
        raise ValueError("前端监听地址必须是字符串")
    text = value.strip()
    if not text:
        raise ValueError("前端监听地址不能为空")
    if text.startswith("["):
        host, sep, port_text = text[1:].partition("]:")
        if not sep:
            raise ValueError("前端监听地址必须是 host:port")
    else:
        host, sep, port_text = text.rpartition(":")
        if not sep or ":" in host:
            raise ValueError("前端监听地址必须是 host:port")
    if not _is_loopback_host(host):
        raise ValueError("前端监听地址必须是回环地址")
    if not port_text.isascii() or not port_text.isdigit():
        raise ValueError("前端监听端口必须是整数")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError("前端监听端口超出范围")
    return host, port


def validate_loopback_upstream(url) -> str:
    """校验实例 upstream 必须是合法 ``http://`` 回环地址，返回去掉尾部斜杠的基址。"""

    if not isinstance(url, str):
        raise ValueError("upstream 必须是字符串")
    text = url.strip()
    if not text:
        raise ValueError("upstream 不能为空")
    parsed = urlsplit(text)
    if parsed.scheme.lower() != "http":
        raise ValueError("upstream 必须是 http 回环地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("upstream 不得包含凭据")
    if parsed.query or parsed.fragment:
        raise ValueError("upstream 不能包含查询串或片段")
    if not parsed.netloc or not _is_loopback_host(parsed.hostname):
        raise ValueError("upstream 必须是 http 回环地址")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("upstream 端口非法") from exc
    if parsed.path not in ("", "/"):
        raise ValueError("upstream 不能包含路径")
    return text.rstrip("/")


def validate_request_path(raw_path) -> str:
    """只接受 origin-form 请求路径，拒绝绝对形式、``//``、控制字符与反斜杠。"""

    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("请求路径不能为空")
    if not raw_path.startswith("/") or raw_path.startswith("//"):
        raise ValueError("请求路径必须是 origin-form")
    if "#" in raw_path:
        raise ValueError("请求路径不能包含 fragment")
    for ch in raw_path:
        if (
            ord(ch) < 0x20
            or ord(ch) == 0x7F
            or ch.isspace()
            or ch == "\\"
        ):
            raise ValueError("请求路径含非法字符")
    return raw_path


def build_upstream_target(upstream: str, raw_path: str) -> str:
    """基于已验证 upstream 构造目标 URL，并断言 scheme/host/port 未变化。"""

    base = URL(upstream)
    if (
        base.scheme != "http"
        or base.host is None
        or not _is_loopback_host(base.host)
        or base.user is not None
        or base.password is not None
        or base.query_string
        or base.fragment
        or base.raw_path not in ("", "/")
    ):
        raise ValueError("upstream 必须是 http 回环 origin")
    path = validate_request_path(raw_path)
    try:
        target = base.join(URL(path))
    except Exception as exc:  # noqa: BLE001 - yarl 解析失败视为非法路径
        raise ValueError("目标地址构造失败") from exc
    if (
        target.scheme != base.scheme
        or target.host != base.host
        or target.port != base.port
        or target.fragment
        or target.raw_path_qs != path
    ):
        raise ValueError("目标地址与已验证 upstream 不一致")
    return str(target)


def _default_client_factory(timeout: float) -> aiohttp.ClientSession:
    return aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=timeout),
        auto_decompress=False,
        skip_auto_headers={"Accept-Encoding"},
    )


def _connection_tokens(headers) -> set[str]:
    tokens: set[str] = set()
    for name, value in headers.items():
        if name.lower() != "connection":
            continue
        for item in value.split(","):
            token = item.strip().lower()
            if token:
                tokens.add(token)
    return tokens


def _copy_headers(headers, skip: frozenset[str]) -> CIMultiDict:
    connection_skip = _connection_tokens(headers)
    copied = CIMultiDict()
    for name, value in headers.items():
        lowered = name.lower()
        if lowered in skip or lowered in connection_skip:
            continue
        copied.add(name, value)
    return copied


async def _iter_request_body(request: web.Request) -> AsyncIterator[bytes]:
    while True:
        chunk = await request.content.read(CHUNK_SIZE)
        if not chunk:
            return
        yield chunk


class FrontProxy:
    """``front.vl`` / ``front.v6`` 本地流式 HTTP 代理。"""

    def __init__(
        self,
        service,
        card_specs,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        client_factory=None,
        select_wait_s: float = NO_INSTANCE_WAIT_S,
    ) -> None:
        if isinstance(timeout, bool) or not isinstance(
            timeout, (int, float)
        ) or float(timeout) <= 0:
            raise ValueError("timeout 必须是正数")
        if isinstance(select_wait_s, bool) or not isinstance(
            select_wait_s, (int, float)
        ) or float(select_wait_s) < 0:
            raise ValueError("select_wait_s 必须是非负数")
        self._service = service
        self._card_specs = card_specs
        self._timeout = float(timeout)
        self._client_factory = client_factory or _default_client_factory
        self._select_wait_s = float(select_wait_s)
        self._client = None
        self._runners: list[web.AppRunner] = []
        self._addresses: dict[str, tuple[str, int]] = {}
        self._started = False

    @property
    def addresses(self) -> dict[str, tuple[str, int]]:
        return dict(self._addresses)

    @property
    def started(self) -> bool:
        return self._started

    async def start(self) -> None:
        if self._started:
            return
        client = self._client_factory(self._timeout)
        if inspect.isawaitable(client):
            client = await client
        self._client = client
        runners: list[web.AppRunner] = []
        addresses: dict[str, tuple[str, int]] = {}
        try:
            for engine in ENGINES:
                listen = self._card_specs.front[engine]["listen"]
                host, port = parse_loopback_listen(listen)
                app = web.Application(client_max_size=0)
                handler = self._make_handler(engine)
                app.router.add_route("*", "/", handler)
                app.router.add_route("*", "/{tail:.*}", handler)
                runner = web.AppRunner(app, access_log=None)
                await runner.setup()
                runners.append(runner)
                site = web.TCPSite(runner, host=host, port=port)
                await site.start()
                bound = runner.addresses[0] if runner.addresses else (host, port)
                addresses[engine] = (str(bound[0]), int(bound[1]))
        except BaseException:
            for runner in reversed(runners):
                try:
                    await runner.cleanup()
                except Exception:  # noqa: BLE001 - 启动失败清理尽力而为
                    pass
            self._client = None
            await self._close_client(client)
            raise
        self._runners = runners
        self._addresses = addresses
        self._started = True
        LOGGER.info(
            "front proxy listening vl=%s v6=%s",
            self._addresses.get("vl"),
            self._addresses.get("v6"),
        )

    async def aclose(self) -> None:
        runners = self._runners
        client = self._client
        self._runners = []
        self._addresses = {}
        self._client = None
        self._started = False
        for runner in reversed(runners):
            try:
                await runner.cleanup()
            except Exception as exc:  # noqa: BLE001 - 关闭尽力而为
                LOGGER.warning(
                    "front proxy runner cleanup failed: %s",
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
        except Exception as exc:  # noqa: BLE001 - 关闭尽力而为
            LOGGER.warning(
                "front proxy client close failed: %s", type(exc).__name__
            )

    def _make_handler(self, engine: str):
        async def handler(request: web.Request) -> web.StreamResponse:
            return await self._forward(engine, request)

        return handler

    async def _select_proxy(self, engine: str, request_id: str | None):
        select = self._service.select_proxy_instance
        if request_id is None:
            return await select(engine, wait_s=self._select_wait_s)
        supports_request_id = False
        try:
            signature = inspect.signature(select)
            supports_request_id = "request_id" in signature.parameters or any(
                param.kind is inspect.Parameter.VAR_KEYWORD
                for param in signature.parameters.values()
            )
        except (TypeError, ValueError):
            supports_request_id = False
        if supports_request_id:
            return await select(
                engine, wait_s=self._select_wait_s, request_id=request_id
            )
        return await select(engine, wait_s=self._select_wait_s)

    async def _forward(
        self, engine: str, request: web.Request
    ) -> web.StreamResponse:
        try:
            validate_request_path(request.raw_path)
        except ValueError:
            return web.json_response(
                {"error": "bad_request"}, status=400
            )
        raw_request_id = request.headers.get(INTERNAL_REQUEST_HEADER)
        request_id = None
        if raw_request_id is not None:
            text = raw_request_id.strip()
            if text:
                if not INTERNAL_REQUEST_ID_RE.fullmatch(text):
                    return web.json_response(
                        {"error": "bad_request"}, status=400
                    )
                request_id = text
        selection = await self._select_proxy(engine, request_id)
        if selection is None:
            return web.json_response(
                {"error": "engine_not_loaded"}, status=503
            )
        gpu = selection.gpu
        try:
            try:
                upstream = validate_loopback_upstream(
                    self._service.instance_upstream(engine, gpu)
                )
            except Exception as exc:  # noqa: BLE001 - 配置问题不泄露细节
                LOGGER.warning(
                    "front proxy invalid upstream engine=%s gpu=%s: %s",
                    engine,
                    gpu,
                    type(exc).__name__,
                )
                return web.json_response(
                    {"error": "invalid_upstream"}, status=502
                )
            return await self._forward_to(engine, request, upstream)
        finally:
            # 真实服务提供同步 release_proxy_selection：取消路径不依赖
            # 可被取消的 await，进入 finally 后立即扣减代次匹配的占用。
            await self._release_proxy(engine, selection)

    async def _release_proxy(self, engine: str, selection) -> None:
        gpu = selection.gpu
        sync_release = getattr(
            self._service, "release_proxy_selection", None
        )
        if callable(sync_release):
            try:
                result = sync_release(selection)
            except asyncio.CancelledError:
                raise
            except ValueError as exc:
                LOGGER.error(
                    "front proxy sync release rejected engine=%s gpu=%s: %s",
                    engine,
                    gpu,
                    type(exc).__name__,
                )
                return
            except Exception as exc:  # noqa: BLE001 - 释放失败记录类型
                LOGGER.error(
                    "front proxy release failed engine=%s gpu=%s: %s",
                    engine,
                    gpu,
                    type(exc).__name__,
                )
                return
            if inspect.isawaitable(result):
                await self._await_release(result, engine, gpu)
            return

        release = getattr(
            self._service, "release_proxy_instance", None
        )
        if not callable(release):
            LOGGER.error(
                "front proxy service missing release method engine=%s",
                engine,
            )
            return
        epoch = getattr(selection, "epoch", None)
        request_id = getattr(selection, "request_id", None)
        try:
            if request_id is not None:
                try:
                    result = release(
                        engine, gpu, epoch=epoch, request_id=request_id
                    )
                except TypeError:
                    try:
                        result = release(engine, gpu, epoch=epoch)
                    except TypeError:
                        result = release(engine, gpu)
            else:
                try:
                    result = release(engine, gpu, epoch=epoch)
                except TypeError:
                    result = release(engine, gpu)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 释放失败记录类型
            LOGGER.error(
                "front proxy release failed engine=%s gpu=%s: %s",
                engine,
                gpu,
                type(exc).__name__,
            )
            return
        if inspect.isawaitable(result):
            await self._await_release(result, engine, gpu)

    async def _await_release(self, result, engine: str, gpu: int) -> None:
        task = asyncio.ensure_future(result)
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            # 外层已取消：让 shield 后的释放任务尽量执行完再继续传播取消。
            try:
                await task
            except BaseException as exc:  # noqa: BLE001
                if not isinstance(exc, asyncio.CancelledError):
                    LOGGER.error(
                        "front proxy release failed engine=%s gpu=%s: %s",
                        engine,
                        gpu,
                        type(exc).__name__,
                    )
            raise
        except Exception as exc:  # noqa: BLE001 - 释放失败记录类型
            LOGGER.error(
                "front proxy release failed engine=%s gpu=%s: %s",
                engine,
                gpu,
                type(exc).__name__,
            )

    async def _forward_to(
        self, engine: str, request: web.Request, upstream: str
    ) -> web.StreamResponse:
        client = self._client
        if client is None:
            return web.json_response(
                {"error": "proxy_not_started"}, status=503
            )
        try:
            target = build_upstream_target(upstream, request.raw_path)
        except ValueError as exc:
            LOGGER.warning(
                "front proxy invalid target engine=%s: %s",
                engine,
                type(exc).__name__,
            )
            return web.json_response(
                {"error": "bad_request"}, status=400
            )
        headers = _copy_headers(request.headers, REQUEST_SKIP_HEADERS)
        data = (
            _iter_request_body(request) if request.can_read_body else None
        )
        prepared = False
        response: web.StreamResponse | None = None
        try:
            async with client.request(
                request.method,
                target,
                headers=headers,
                data=data,
                allow_redirects=False,
            ) as upstream_resp:
                response_headers = _copy_headers(
                    upstream_resp.headers, RESPONSE_SKIP_HEADERS
                )
                kwargs = {
                    "status": upstream_resp.status,
                    "headers": response_headers,
                }
                if upstream_resp.reason:
                    kwargs["reason"] = upstream_resp.reason
                response = web.StreamResponse(**kwargs)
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
                "front proxy upstream failed engine=%s: %s",
                engine,
                type(exc).__name__,
            )
            if prepared and response is not None:
                return response
            return web.json_response(
                {"error": "upstream_error"}, status=502
            )
