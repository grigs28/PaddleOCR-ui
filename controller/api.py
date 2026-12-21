"""aiohttp 回环控制面。

路由不带前缀：

``GET /health``
    只读、无鉴权；返回 controller/version/state/lease/engines/inflight/gpu 等
    白名单摘要，绝不返回 token。
``GET /status`` 与 ``POST /ensure|touch|warmup|release``
    必须携带 ``X-Controller-Token``；token 从受控文件读取，文件必须是普通
    文件、权限精确 0600 且路径不含 ``/``、``/.``、``//``、``..`` 等可疑成分。
    未配置或文件不合规时一律 401（fail-closed）。

``/status`` 额外返回脱敏 ``owner_verified`` 布尔：仅当控制器真实完成
takeover 探针 + owner 三字段 + takeover.ok 校验时为 true；watchdog 只在
该标志为 true 时才允许执行受管容器 stop。

错误响应只返回稳定错误码，绝不回显上游异常正文、堆栈或 token。

多卡服务（``MultiCardService``）只支持单引擎 ``vl`` / ``v6``：
``/ensure`` 的 ``engine=both`` 在 multicard 模式返回 400 ``engine_both_unsupported``；
``/warmup`` 返回 503 ``unsupported_operation``；``/release`` 支持可选
``gpus`` scoped 热退租（200 completed，busy/conflict 409，cleanup 失败 503）。
"""

from __future__ import annotations

import functools
import inspect
import logging
import secrets
from typing import TYPE_CHECKING

from aiohttp import web

from controller import __version__
from controller.secure_files import read_secure_secret
from controller.service import (
    ActivityLimitError,
    ControllerService,
    EngineLoadTimeoutError,
    EngineNotLoadedError,
    LeaseWaitTimeoutError,
    OwnerMismatchError,
    ReleaseConflictError,
    ReleaseInProgressError,
    ServiceError,
    StartupIncompleteError,
)

if TYPE_CHECKING:
    from controller.multicard import MultiCardService

logger = logging.getLogger(__name__)

CONTROLLER_NAME = "paddleocr-controller"
TOKEN_HEADER = "X-Controller-Token"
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
    "release_retry_at",
    "startup_retry_at",
    "startup_pending",
    "owner_verified",
)

# 免鉴权 /health 只暴露 owner/controller/engines 级摘要：不含 lease 身份、
# operation、retry 时间或详细错误；详细字段仅鉴权 /status 返回。
_HEALTH_FIELDS = (
    "state",
    "startup_pending",
    "lease_held",
    "engines",
    "inflight",
)


class _BadRequest(Exception):
    """请求体/参数不合法。"""


def _error_response(status: int, code: str) -> web.Response:
    return web.json_response({"error": code}, status=status)


def read_controller_token(settings) -> str | None:
    """读取控制面 token；与中心/Agent/watchdog 共用安全文件实现。"""

    return read_secure_secret(
        getattr(settings, "controller_token_file", None)
    )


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
    # 多卡模式附加字段：仅在服务快照提供时透传，保持 legacy 输出形状不变。
    for name in ("cards", "leases", "config"):
        if name in snapshot:
            payload[name] = snapshot[name]
    payload["gpu_free"] = snapshot.get("gpu_free")
    payload["gpu"] = {"free": snapshot.get("gpu_free")}
    return payload


async def _resolve(value):
    if inspect.isawaitable(value):
        return await value
    return value


def _health_payload(
    snapshot: dict, version: str, release_scoped: bool = False
) -> dict:
    payload = {
        "controller": CONTROLLER_NAME,
        "version": version,
        # 无敏感信息的 scoped /release 能力声明，供 Aster 预读判断；
        # 仅当注入的 service 实际提供 release_scoped 时才为 true。
        "release_scoped": bool(release_scoped),
    }
    payload.update({name: snapshot.get(name) for name in _HEALTH_FIELDS})
    payload["gpu"] = {"free": snapshot.get("gpu_free")}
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
    if isinstance(exc, (ReleaseConflictError, EngineNotLoadedError)):
        return 409
    if exc.code in ("release_conflict", "engine_not_loaded"):
        return 409
    # owner_mismatch / startup_incomplete / release_in_progress 等均为 503，
    # 网关可据此重新 ensure 或等待。
    return 503


async def _handle_health(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        snapshot = service.health_snapshot()
    except Exception as exc:  # noqa: BLE001 - 健康检查不得泄露内部异常
        logger.error("health snapshot failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    return web.json_response(
        _health_payload(
            snapshot,
            request.app[VERSION_KEY],
            release_scoped=callable(
                getattr(service, "release_scoped", None)
            ),
        )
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

    if engine == "both" and not getattr(
        service, "supports_engine_both", True
    ):
        return _error_response(400, "engine_both_unsupported")

    try:
        result = await _resolve(
            service.ensure(engine, request_id, wait_s)
        )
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
        result = await _resolve(
            service.touch(engine, request_id, phase)
        )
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

    warmup = getattr(service, "warmup", None)
    if not callable(warmup):
        return _error_response(503, "unsupported_operation")
    try:
        result = await _resolve(warmup(engine))
    except ValueError:
        return _error_response(400, "bad_request")
    except ServiceError as exc:
        return _error_response(_service_error_status(exc), exc.code)
    except Exception as exc:  # noqa: BLE001
        logger.error("warmup failed: %s", type(exc).__name__)
        return _error_response(500, "internal_error")
    return web.json_response(_snapshot_fields(result))


def _parse_release_gpus(value) -> list[int]:
    if not isinstance(value, list) or not value:
        raise _BadRequest
    gpus: list[int] = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise _BadRequest
        if item in gpus:
            raise _BadRequest
        gpus.append(item)
    return sorted(gpus)


def _scoped_service_error_response(
    exc: ServiceError,
) -> web.Response | None:
    error = getattr(exc, "error", None)
    code = getattr(exc, "code", None)
    status = getattr(exc, "http_status", None)
    if (
        isinstance(error, str)
        and error
        and isinstance(code, str)
        and code
        and isinstance(status, int)
        and not isinstance(status, bool)
    ):
        return web.json_response(
            {"error": error, "code": code}, status=status
        )
    return None


@_require_token
async def _handle_release(request: web.Request) -> web.Response:
    service: ControllerService = request.app[SERVICE_KEY]
    try:
        body = await _read_json_object(request)
        if any(key not in ("force", "gpus") for key in body):
            raise _BadRequest
        force = body.get("force", False)
        if not isinstance(force, bool):
            raise _BadRequest
        has_gpus = "gpus" in body
        gpus = _parse_release_gpus(body.get("gpus")) if has_gpus else None
    except _BadRequest:
        return _error_response(400, "bad_request")

    release_scoped = getattr(service, "release_scoped", None)
    if callable(release_scoped):
        try:
            result = await _resolve(
                release_scoped(force=force, gpus=gpus)
            )
        except ValueError:
            return _error_response(400, "bad_request")
        except ReleaseInProgressError as exc:
            return web.json_response(
                {"error": "release_conflict", "code": exc.code},
                status=409,
            )
        except ReleaseConflictError as exc:
            return web.json_response(
                {"error": "release_conflict", "code": exc.code},
                status=409,
            )
        except ServiceError as exc:
            mapped = _scoped_service_error_response(exc)
            if mapped is not None:
                return mapped
            return _error_response(
                _service_error_status(exc), exc.code
            )
        except Exception as exc:  # noqa: BLE001
            mapped = _scoped_service_error_response(exc)
            if mapped is not None:
                return mapped
            logger.error("release failed: %s", type(exc).__name__)
            return _error_response(500, "internal_error")
        if not isinstance(result, dict):
            logger.error("release returned invalid payload")
            return _error_response(500, "internal_error")
        return web.json_response(result, status=200)

    if has_gpus:
        return _error_response(503, "unsupported_operation")
    request_release = getattr(service, "request_release", None)
    if not callable(request_release):
        return _error_response(503, "unsupported_operation")
    try:
        operation_id = await _resolve(request_release(force=force))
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
    service: "ControllerService | MultiCardService",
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
