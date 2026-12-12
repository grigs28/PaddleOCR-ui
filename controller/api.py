"""aiohttp 回环控制面。

路由不带前缀：

``GET /health``
    只读、无鉴权；返回 controller/version/state/lease/engines/inflight/gpu 等
    白名单摘要，绝不返回 token。
``GET /status`` 与 ``POST /ensure|touch|warmup|release``
    必须携带 ``X-Controller-Token``；token 从受控文件读取，文件必须是普通
    文件、权限精确 0600 且路径不含 ``/``、``/.``、``//``、``..`` 等可疑成分。
    未配置或文件不合规时一律 401（fail-closed）。

错误响应只返回稳定错误码，绝不回显上游异常正文、堆栈或 token。
"""

from __future__ import annotations

import functools
import logging
import os
import secrets
import stat
from pathlib import Path, PurePosixPath

from aiohttp import web

from controller import __version__
from controller.service import (
    ActivityLimitError,
    ControllerService,
    EngineLoadTimeoutError,
    LeaseWaitTimeoutError,
    ReleaseConflictError,
    ReleaseInProgressError,
    ServiceError,
)

logger = logging.getLogger(__name__)

CONTROLLER_NAME = "paddleocr-controller"
TOKEN_HEADER = "X-Controller-Token"
MAX_TOKEN_BYTES = 4096
MAX_BODY_BYTES = 64 * 1024

SETTINGS_KEY = web.AppKey("controller_settings")
SERVICE_KEY = web.AppKey("controller_service")
VERSION_KEY = web.AppKey("controller_version")

ENSURE_ENGINES = frozenset({"vl", "v6", "both"})
TOUCH_ENGINES = frozenset({"vl", "v6"})
TOUCH_PHASES = frozenset({"start", "heartbeat", "end"})

# 只向 HTTP 暴露这些快照字段；即使上游快照混入额外字段也不会透传。
_SNAPSHOT_FIELDS = (
    "state",
    "enabled",
    "dry_run",
    "takeover",
    "write_operations_available",
    "lease",
    "engines",
    "inflight",
    "ensure_waiters",
    "operation",
    "recovery_until",
    "last_error",
)


class _BadRequest(Exception):
    """请求体/参数不合法。"""


def _error_response(status: int, code: str) -> web.Response:
    return web.json_response({"error": code}, status=status)


def _token_path(settings) -> Path | None:
    """解析 token 文件路径；任何可疑形式都返回 ``None``。"""

    raw = getattr(settings, "controller_token_file", None)
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    # "/"、"/."、"//"、"./" 等不是可接受的文件路径。
    if text in {"/", "//", "/.", "/./", "./", "."}:
        return None
    if text.startswith("//") or "//" in text:
        return None
    if text.endswith("/") or text.endswith("/."):
        return None
    path = Path(text)
    if not path.is_absolute():
        return None
    if ".." in PurePosixPath(text).parts:
        return None
    return path


def read_controller_token(settings) -> str | None:
    """读取控制面 token；文件不合规/不可读/为空时返回 ``None``。

    使用 ``O_NOFOLLOW`` + ``fstat`` 避免符号链接和 TOCTOU：必须是普通文件、
    权限精确 0600。返回值绝不写入日志、状态或 HTTP 响应。
    """

    path = _token_path(settings)
    if path is None:
        return None

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if stat.S_IMODE(info.st_mode) != 0o600:
            return None
        if info.st_size <= 0 or info.st_size > MAX_TOKEN_BYTES:
            return None
        chunks: list[bytes] = []
        remaining = MAX_TOKEN_BYTES
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)

    try:
        token = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return token or None


def _authorized(request: web.Request) -> bool:
    expected = read_controller_token(request.app[SETTINGS_KEY])
    if not expected:
        return False
    provided = request.headers.get(TOKEN_HEADER)
    if not provided:
        return False
    return secrets.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    )


def _require_token(handler):
    """``X-Controller-Token`` 鉴权装饰器；失败只返回 401。"""

    @functools.wraps(handler)
    async def wrapper(request: web.Request) -> web.StreamResponse:
        if not _authorized(request):
            return _error_response(401, "unauthorized")
        return await handler(request)

    return wrapper


def _snapshot_fields(snapshot: dict) -> dict:
    payload = {name: snapshot.get(name) for name in _SNAPSHOT_FIELDS}
    payload["gpu_free"] = snapshot.get("gpu_free")
    payload["gpu"] = {"free": snapshot.get("gpu_free")}
    return payload


def _health_payload(snapshot: dict, version: str) -> dict:
    payload = {
        "controller": CONTROLLER_NAME,
        "version": version,
    }
    payload.update(_snapshot_fields(snapshot))
    return payload


async def _read_json_object(request: web.Request) -> dict:
    """读取 JSON 对象；空 body 视为 ``{}``，其余非法输入抛 ``_BadRequest``。"""

    if not request.can_read_body:
        return {}
    length = request.content_length
    if length is not None and length > MAX_BODY_BYTES:
        raise _BadRequest
    raw = await request.read()
    if not raw:
        return {}
    if len(raw) > MAX_BODY_BYTES:
        raise _BadRequest
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError):
        raise _BadRequest from None
    if not isinstance(payload, dict):
        raise _BadRequest
    return payload


def _require_engine(payload: dict, allowed: frozenset[str]) -> str:
    engine = payload.get("engine")
    if not isinstance(engine, str) or engine not in allowed:
        raise _BadRequest
    return engine


def _require_request_id(payload: dict) -> str:
    request_id = payload.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise _BadRequest
    return request_id


def _require_wait_s(payload: dict) -> int:
    wait_s = payload.get("wait_s")
    if not isinstance(wait_s, int) or isinstance(wait_s, bool) or wait_s <= 0:
        raise _BadRequest
    return wait_s


def _service_error_status(exc: ServiceError) -> int:
    if isinstance(exc, (LeaseWaitTimeoutError, EngineLoadTimeoutError)):
        return 504
    if exc.code in ("lease_wait_timeout", "engine_load_timeout"):
        return 504
    if isinstance(exc, ReleaseConflictError):
        return 409
    if exc.code == "release_conflict":
        return 409
    return 503


async def _handle_health(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        snapshot = service.snapshot()
    except Exception as exc:  # noqa: BLE001 - 健康检查不得泄露内部异常
        logger.error("health snapshot failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    return web.json_response(
        _health_payload(snapshot, request.app[VERSION_KEY])
    )


@_require_token
async def _handle_status(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        snapshot = service.snapshot()
    except Exception as exc:  # noqa: BLE001
        logger.error("status snapshot failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    payload = {
        "controller": CONTROLLER_NAME,
        "version": request.app[VERSION_KEY],
    }
    payload.update(_snapshot_fields(snapshot))
    return web.json_response(payload)


@_require_token
async def _handle_ensure(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        body = await _read_json_object(request)
        engine = _require_engine(body, ENSURE_ENGINES)
        request_id = _require_request_id(body)
        wait_s = _require_wait_s(body)
    except _BadRequest:
        return _error_response(400, "bad_request")

    try:
        result = await service.ensure(engine, request_id, wait_s)
    except ValueError:
        return _error_response(400, "bad_request")
    except ServiceError as exc:
        return _error_response(_service_error_status(exc), exc.code)
    except Exception as exc:  # noqa: BLE001 - 只记录类型，不回显正文
        logger.error("ensure failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    return web.json_response(_snapshot_fields(result))


@_require_token
async def _handle_touch(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        body = await _read_json_object(request)
        engine = _require_engine(body, TOUCH_ENGINES)
        request_id = _require_request_id(body)
        phase = body.get("phase")
        if not isinstance(phase, str) or phase not in TOUCH_PHASES:
            raise _BadRequest
    except _BadRequest:
        return _error_response(400, "bad_request")

    try:
        result = service.touch(engine, request_id, phase)
    except ValueError:
        return _error_response(400, "bad_request")
    except ActivityLimitError as exc:
        return _error_response(429, exc.code)
    except ServiceError as exc:
        return _error_response(_service_error_status(exc), exc.code)
    except Exception as exc:  # noqa: BLE001
        logger.error("touch failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    payload = {
        name: result.get(name)
        for name in ("engine", "phase", "active_count", "state")
    }
    return web.json_response(payload)


@_require_token
async def _handle_warmup(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        body = await _read_json_object(request)
        engine = _require_engine(body, TOUCH_ENGINES)
    except _BadRequest:
        return _error_response(400, "bad_request")

    try:
        result = await service.warmup(engine)
    except ValueError:
        return _error_response(400, "bad_request")
    except ServiceError as exc:
        return _error_response(_service_error_status(exc), exc.code)
    except Exception as exc:  # noqa: BLE001
        logger.error("warmup failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    return web.json_response(_snapshot_fields(result))


@_require_token
async def _handle_release(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        body = await _read_json_object(request)
        force = body.get("force", False)
        if not isinstance(force, bool):
            raise _BadRequest
    except _BadRequest:
        return _error_response(400, "bad_request")

    try:
        operation_id = service.request_release(force=force)
    except ValueError:
        return _error_response(400, "bad_request")
    except ReleaseInProgressError as exc:
        return _error_response(409, exc.code)
    except ReleaseConflictError as exc:
        return _error_response(409, exc.code)
    except ServiceError as exc:
        return _error_response(_service_error_status(exc), exc.code)
    except Exception as exc:  # noqa: BLE001
        logger.error("release failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    return web.json_response(
        {"operation_id": operation_id, "status": "accepted"}, status=202
    )


def create_app(
    settings,
    service: ControllerService,
    *,
    version: str | None = None,
    max_body_bytes: int = MAX_BODY_BYTES,
) -> web.Application:
    """构造回环 aiohttp 应用；handler 通过 app 状态注入 settings/service。"""

    app = web.Application(client_max_size=max_body_bytes)
    app[SETTINGS_KEY] = settings
    app[SERVICE_KEY] = service
    app[VERSION_KEY] = version or __version__
    app.router.add_get("/health", _handle_health)
    app.router.add_get("/status", _handle_status)
    app.router.add_post("/ensure", _handle_ensure)
    app.router.add_post("/touch", _handle_touch)
    app.router.add_post("/warmup", _handle_warmup)
    app.router.add_post("/release", _handle_release)
    return app
