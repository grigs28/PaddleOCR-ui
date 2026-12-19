"""中心租约客户端。

中心地址形如 ``https://<center>:8443``，API 前缀 ``/api/cluster/lease``：
``acquire`` / ``renew`` / ``release`` / ``adopt`` / ``heartbeat``。客户端强制
HTTPS、不跟随重定向、响应上限 1 MiB；租约写动作先经过
:class:`controller.actions.ActionGate`。

中心错误使用 ``detail`` 字段；401/403/404/409/504 只映射为带 status/detail
的异常，绝不伪装成功。``expires_at`` 是 Unix 秒。
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone

import httpx

from controller.actions import ActionGate

LEASE_PATH_PREFIX = "/api/cluster/lease"
MAX_RESPONSE_BYTES = 1024 * 1024
# 设计裁定：acquire 单次 wait_s 最大 600 秒，即使配置 chunk 更大也不放宽。
MAX_ACQUIRE_WAIT_S = 600
# acquire 长轮询的逐请求 timeout 至少为 wait_s + 该网络余量。
ACQUIRE_TIMEOUT_MARGIN_S = 30.0
# datetime.fromtimestamp 可安全表示的最大 Unix 秒（9999-12-31 23:59:59 UTC）。
MAX_EXPIRES_AT = datetime(
    9999, 12, 31, 23, 59, 59, tzinfo=timezone.utc
).timestamp()

ADOPT_FIELDS = (
    "placement_id",
    "request_id",
    "attempt_id",
    "domain",
    "model",
    "group_id",
    "gpus",
    "workers",
    "mem_budget_mb",
)
ADOPT_DOMAIN = "PADDLEOCR"

# adopt 错误只暴露稳定脱敏码，不携带中心响应正文或令牌。
_ADOPT_STATUS_CODES = {
    400: "adopt_rejected",
    404: "adopt_not_found",
    409: "adopt_conflict",
    410: "adopt_gone",
    429: "adopt_rate_limited",
    503: "adopt_unavailable",
}


class LeaseError(Exception):
    """中心租约调用失败；``status`` 为 HTTP 状态（协议错误时为 None）。"""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        detail: str | None = None,
        code: str | None = None,
    ) -> None:
        self.status = status
        self.detail = detail if detail is not None else message
        self.code = code
        super().__init__(message)


class LeaseProtocolError(LeaseError):
    """中心响应结构不符合契约。"""


class LeaseWaitTimeout(LeaseError):
    """中心 504：本次等待预算耗尽（不代表租约不可用）。"""


class LeaseConflict(LeaseError):
    """中心 409：租约状态冲突或重复释放。"""


@dataclass(frozen=True)
class LeaseInfo:
    """中心返回的租约信息。

    没有 ``exclusive`` / ``owner`` 之类的独占标志：同域 acquire 复用同一
    lease 时也只返回这些字段，调用方不得把 acquire 成功当作独占证明。
    """

    lease_id: str
    epoch: int
    server_id: str
    gpus: list[int]
    workers: int
    expires_at: int | float
    group_id: str = "default"


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _extract_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except (ValueError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail:
            return detail
        if detail is not None:
            return json.dumps(detail, ensure_ascii=False)
    text = response.text.strip()
    if text:
        return f"HTTP {response.status_code}: {text[:200]}"
    return f"HTTP {response.status_code}"


def _canonical_lease_shape(gpus: list[int]):
    normalized = sorted(int(item) for item in gpus)
    return {
        "gpus": normalized,
        "workers": len(normalized),
        "mem_budget_mb": 0,
        "cards": len(normalized),
        "capacity": len(normalized),
        "workers_map": {str(gpu): 1 for gpu in normalized},
    }


def _canonical_lease_shape_matches(shape, gpus: list[int]) -> bool:
    """逐字段严格校验 canonical lease_shape（拒绝 bool/float/额外字段）。"""

    if not isinstance(shape, dict):
        return False
    expected = _canonical_lease_shape(gpus)
    if set(shape.keys()) != set(expected.keys()):
        return False
    raw_gpus = shape.get("gpus")
    if not isinstance(raw_gpus, list) or not raw_gpus:
        return False
    if not all(_is_int(item) and item >= 0 for item in raw_gpus):
        return False
    if list(raw_gpus) != expected["gpus"]:
        return False
    for key in ("workers", "mem_budget_mb", "cards", "capacity"):
        value = shape.get(key)
        if not _is_int(value) or value != expected[key]:
            return False
    workers_map = shape.get("workers_map")
    if not isinstance(workers_map, dict):
        return False
    if set(workers_map.keys()) != set(expected["workers_map"].keys()):
        return False
    for key, value in workers_map.items():
        if not isinstance(key, str):
            return False
        if not _is_int(value) or value != 1:
            return False
    return True


def _error_for(status: int, detail: str) -> LeaseError:
    if status == 504:
        return LeaseWaitTimeout(detail, status=status, detail=detail)
    if status == 409:
        return LeaseConflict(detail, status=status, detail=detail)
    return LeaseError(detail, status=status, detail=detail)


class LeaseClient:
    """中心租约 API 的最小异步客户端。"""

    def __init__(
        self,
        settings,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        gate: ActionGate | None = None,
        token: str | None = None,
        ca_file: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not base_url.startswith("https://"):
            raise ValueError("中心租约地址必须使用 HTTPS")
        self._settings = settings
        self._base_url = base_url.rstrip("/")
        self._domain = settings.domain
        self._gpus = (settings.gpu,)
        self._ttl_s = settings.lease_ttl_s
        self._max_wait_s = settings.lease_wait_chunk_s
        self._timeout = timeout
        settings_gate = ActionGate.from_settings(settings)
        # 注入闸门只能进一步收紧，不能绕过 settings 的 DRY_RUN/TAKEOVER。
        self._gate = (
            settings_gate
            if gate is None
            else ActionGate(settings_gate.allowed and gate.allowed)
        )
        self._token = token
        self._owns_http = client is None
        self._http = (
            client
            if client is not None
            else httpx.AsyncClient(
                verify=str(ca_file) if ca_file else True,
                follow_redirects=False,
                timeout=timeout,
            )
        )

    @property
    def http(self) -> httpx.AsyncClient:
        return self._http

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Accept-Encoding": "identity"}
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        return headers

    def _agent_headers(self) -> dict[str, str]:
        """节点令牌头：adopt/heartbeat 使用 ``X-Agent-Token``。"""

        headers = {"Accept-Encoding": "identity"}
        if self._token:
            headers["X-Agent-Token"] = self._token
        return headers

    async def _read_response_body(self, response: httpx.Response) -> bytes:
        content = bytearray()
        try:
            encoding = response.headers.get("content-encoding")
            if encoding is not None and encoding.strip().lower() != "identity":
                # 不支持压缩响应，避免解压炸弹；fail-closed。
                raise LeaseProtocolError(
                    "中心响应使用了不支持的 Content-Encoding: "
                    f"{encoding.strip()[:32]}",
                    status=response.status_code,
                )

            declared_length = response.headers.get("content-length")
            if declared_length is not None:
                try:
                    declared_bytes = int(declared_length)
                except ValueError:
                    declared_bytes = None
                if (
                    declared_bytes is not None
                    and declared_bytes > MAX_RESPONSE_BYTES
                ):
                    raise LeaseProtocolError(
                        "中心响应 Content-Length 超过 1 MiB 上限",
                        status=response.status_code,
                    )

            # raw bytes 分块读取；先判断剩余额度再 extend，避免单块放大。
            if response.is_stream_consumed:
                # 已物化的注入响应（测试/自定义传输）无法再流式读取，只能检查
                # 既有内容；真实网络 send(stream=True) 不会进入该分支。
                if len(response.content) > MAX_RESPONSE_BYTES:
                    raise LeaseProtocolError(
                        "中心响应超过 1 MiB 上限",
                        status=response.status_code,
                    )
                content.extend(response.content)
            else:
                remaining = MAX_RESPONSE_BYTES
                async for chunk in response.aiter_raw():
                    if len(chunk) > remaining:
                        raise LeaseProtocolError(
                            "中心响应超过 1 MiB 上限",
                            status=response.status_code,
                        )
                    content.extend(chunk)
                    remaining -= len(chunk)
        except LeaseError:
            raise
        except httpx.TimeoutException as exc:
            raise LeaseError(
                "中心响应读取超时", detail="timeout"
            ) from exc
        except httpx.HTTPError as exc:
            raise LeaseError(
                "中心响应读取失败", detail="transport"
            ) from exc
        return bytes(content)

    @staticmethod
    def _sanitized_status_error(status: int, error_prefix: str) -> LeaseError:
        if error_prefix == "adopt":
            code = _ADOPT_STATUS_CODES.get(
                status, f"adopt_failed_http_{status}"
            )
        else:
            code = f"{error_prefix}_failed_http_{status}"
        if status == 409:
            return LeaseConflict(code, status=status, detail=code, code=code)
        if status == 504:
            return LeaseWaitTimeout(code, status=status, detail=code, code=code)
        return LeaseError(code, status=status, detail=code, code=code)

    async def _post(
        self,
        path: str,
        body: dict,
        *,
        action: str | None,
        ok_statuses: frozenset[int],
        timeout: float | None = None,
        headers: dict[str, str] | None = None,
        sanitize_error: bool = False,
        error_prefix: str = "lease",
    ) -> httpx.Response:
        if action is not None:
            self._gate.require(action)
        request = self._http.build_request(
            "POST",
            f"{self._base_url}{LEASE_PATH_PREFIX}{path}",
            json=body,
            headers=self._headers() if headers is None else headers,
            timeout=self._timeout if timeout is None else timeout,
        )
        try:
            response = await self._http.send(
                request, stream=True, follow_redirects=False
            )
        except httpx.TimeoutException as exc:
            # 连接/读超时可重试；由 service 的共享 acquire 退避重试。
            raise LeaseError(
                "中心请求超时", detail="timeout"
            ) from exc
        except httpx.TransportError as exc:
            raise LeaseError(
                "中心连接失败", detail="transport"
            ) from exc
        status = response.status_code
        try:
            if status not in ok_statuses:
                # 先按 HTTP 状态分类：非 2xx 不允许压缩/超大体导致的 ProtocolError
                # 覆盖状态映射（尤其 adopt 400/404/409/410/503）。
                if sanitize_error:
                    raise self._sanitized_status_error(status, error_prefix)
                detail = f"HTTP {status}"
                try:
                    content = await self._read_response_body(response)
                    error_response = httpx.Response(
                        status,
                        headers=response.headers,
                        content=content,
                    )
                    detail = _extract_detail(error_response)
                except (LeaseError, httpx.HTTPError):
                    detail = f"HTTP {status}"
                raise _error_for(status, detail)
            content = await self._read_response_body(response)
        finally:
            try:
                await response.aclose()
            except httpx.HTTPError:
                pass
        return httpx.Response(
            status,
            headers=response.headers,
            content=content,
        )

    async def acquire(
        self,
        wait_s: int,
        *,
        gpus: list[int] | tuple[int, ...] | None = None,
        group_id: str | None = None,
    ) -> LeaseInfo:
        """获取租约；``wait_s`` 单次上限为配置的 chunk（默认 600 秒）。

        ``gpus`` 缺省沿用 ``settings.gpu``；``group_id`` 缺省不发送该字段，
        保持既有中心协议请求体不变。
        """

        if not _is_int(wait_s) or wait_s <= 0:
            raise ValueError("wait_s 必须是正整数")
        if gpus is None:
            request_gpus = list(self._gpus)
        else:
            if not isinstance(gpus, (list, tuple)) or not gpus or not all(
                _is_int(item) and item >= 0 for item in gpus
            ):
                raise ValueError("gpus 必须是非负整数非空列表")
            request_gpus = list(gpus)
        if group_id is not None:
            if (
                not isinstance(group_id, str)
                or not group_id.strip()
            ):
                raise ValueError("group_id 必须是非空字符串")
        wait_s = min(wait_s, self._max_wait_s, MAX_ACQUIRE_WAIT_S)
        request_timeout = max(
            self._timeout, wait_s + ACQUIRE_TIMEOUT_MARGIN_S
        )
        body = {
            "domain": self._domain,
            "gpus": request_gpus,
            "workers": 1,
            "ttl_s": self._ttl_s,
            "wait_s": wait_s,
        }
        if group_id is not None:
            body["group_id"] = group_id
        response = await self._post(
            "/acquire",
            body,
            action="lease.acquire",
            ok_statuses=frozenset({200}),
            timeout=request_timeout,
        )
        return self._parse_lease(
            response,
            fallback=None,
            default_gpus=request_gpus,
            default_workers=1,
        )

    def _validate_adopt_payload(self, payload: dict) -> dict:
        if not isinstance(payload, dict):
            raise ValueError("adopt payload 必须是对象")
        missing = [name for name in ADOPT_FIELDS if name not in payload]
        if missing:
            raise ValueError("adopt payload 缺少必要字段")

        def req_str(name: str, *, max_len: int = 256) -> str:
            value = payload.get(name)
            if (
                not isinstance(value, str)
                or not value
                or len(value) > max_len
                or value != value.strip()
                or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)
            ):
                raise ValueError(f"{name} 非法")
            return value

        placement_id = req_str("placement_id", max_len=256)
        request_id = req_str("request_id")
        attempt_id = req_str("attempt_id")
        model = req_str("model", max_len=128)
        group_id = req_str("group_id", max_len=64)
        domain = payload.get("domain")
        if not isinstance(domain, str) or domain.strip().upper() != ADOPT_DOMAIN:
            raise ValueError("domain 必须是 PADDLEOCR")
        raw_gpus = payload.get("gpus")
        if (
            not isinstance(raw_gpus, (list, tuple))
            or not raw_gpus
            or len(raw_gpus) > 64
        ):
            raise ValueError("gpus 必须是非空整数数组")
        gpus: list[int] = []
        for item in raw_gpus:
            if isinstance(item, bool) or not isinstance(item, int) or item < 0:
                raise ValueError("gpus 必须是非负整数数组")
            if item in gpus:
                raise ValueError("gpus 不能重复")
            gpus.append(item)
        workers = payload.get("workers")
        if isinstance(workers, bool) or not isinstance(workers, int) or workers < 1:
            raise ValueError("workers 必须是正整数")
        mem = payload.get("mem_budget_mb")
        if isinstance(mem, bool) or not isinstance(mem, int) or mem < 0:
            raise ValueError("mem_budget_mb 必须是非负整数")
        # 严格按白名单字段构造，绝不发送 server_id 或额外字段。
        return {
            "placement_id": placement_id,
            "request_id": request_id,
            "attempt_id": attempt_id,
            "domain": ADOPT_DOMAIN,
            "model": model,
            "group_id": group_id,
            "gpus": gpus,
            "workers": workers,
            "mem_budget_mb": mem,
        }

    def _parse_adopt_response(
        self, response: httpx.Response, request_body: dict
    ) -> LeaseInfo:
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise LeaseProtocolError(
                "中心 adopt 响应不是有效 JSON",
                status=response.status_code,
                detail="adopt_invalid_response",
            ) from exc
        if not isinstance(payload, dict):
            raise LeaseProtocolError(
                "中心 adopt 响应必须是 JSON 对象",
                status=response.status_code,
                detail="adopt_invalid_response",
            )

        raw_lease_id = payload.get("lease_id")
        raw_epoch = payload.get("epoch")
        lease_id_ok = (
            isinstance(raw_lease_id, str)
            and bool(raw_lease_id)
            and len(raw_lease_id) <= 256
            and not any(
                ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw_lease_id
            )
        )
        epoch_ok = _is_int(raw_epoch) and raw_epoch >= 0
        extractable = None
        if lease_id_ok and epoch_ok:
            raw_server = payload.get("server_id")
            raw_expires = payload.get("expires_at")
            extractable = LeaseInfo(
                lease_id=raw_lease_id,
                epoch=raw_epoch,
                server_id=raw_server if isinstance(raw_server, str) else "",
                gpus=list(request_body["gpus"]),
                workers=request_body["workers"],
                expires_at=(
                    raw_expires
                    if _is_finite_number(raw_expires) and raw_expires >= 0
                    else 0
                ),
                group_id=request_body["group_id"],
            )

        def bad() -> LeaseProtocolError:
            error = LeaseProtocolError(
                "中心 adopt 响应不符合契约",
                status=response.status_code,
                detail="adopt_invalid_response",
            )
            error.lease_info = extractable
            if extractable is not None:
                error.lease_id = extractable.lease_id
                error.epoch = extractable.epoch
            return error

        if payload.get("ok") is not True:
            raise bad()
        if not lease_id_ok:
            raise bad()
        lease_id = raw_lease_id
        if not epoch_ok:
            raise bad()
        epoch = raw_epoch
        server_id = payload.get("server_id")
        if not isinstance(server_id, str) or not server_id:
            raise bad()
        domain = payload.get("domain")
        if not isinstance(domain, str) or domain != ADOPT_DOMAIN:
            raise bad()
        model = payload.get("model")
        if not isinstance(model, str) or model != request_body["model"]:
            raise bad()
        group_id = payload.get("group_id")
        if not isinstance(group_id, str) or group_id != request_body["group_id"]:
            raise bad()
        raw_gpus = payload.get("gpus")
        if (
            not isinstance(raw_gpus, list)
            or not all(
                _is_int(item) and item >= 0 for item in raw_gpus
            )
            or list(raw_gpus) != list(request_body["gpus"])
        ):
            raise bad()
        request_gpus = list(request_body["gpus"])
        workers = payload.get("workers")
        if (
            not _is_int(workers)
            or workers < 1
            or workers != request_body["workers"]
        ):
            raise bad()
        mem = payload.get("mem_budget_mb")
        if (
            not _is_int(mem)
            or mem < 0
            or mem != request_body["mem_budget_mb"]
        ):
            raise bad()
        expires_at = payload.get("expires_at")
        if (
            not _is_finite_number(expires_at)
            or expires_at < 0
            or expires_at > MAX_EXPIRES_AT
        ):
            raise bad()

        # 顶层 cards/capacity/workers_map 是模型 profile，可与 canonical
        # lease_shape 不同；只要提供就必须自洽（workers_map key 集合==gpus 且
        # 总和==workers）。未提供的可选字段不伪造。
        if "cards" in payload:
            cards = payload.get("cards")
            if not _is_int(cards) or cards < 1:
                raise bad()
        if "capacity" in payload:
            capacity = payload.get("capacity")
            if not _is_int(capacity) or capacity < 1:
                raise bad()
        if "workers_map" in payload:
            raw_map = payload.get("workers_map")
            if not isinstance(raw_map, dict):
                raise bad()
            normalized: dict[int, int] = {}
            for key, value in raw_map.items():
                if not isinstance(key, str):
                    raise bad()
                if (
                    not key
                    or not key.isascii()
                    or not key.isdigit()
                    or (len(key) > 1 and key.startswith("0"))
                ):
                    raise bad()
                gpu_key = int(key)
                if gpu_key not in request_gpus or gpu_key in normalized:
                    raise bad()
                if (
                    isinstance(value, bool)
                    or not isinstance(value, int)
                    or value < 0
                ):
                    raise bad()
                normalized[gpu_key] = value
            if sorted(normalized) != sorted(request_gpus):
                raise bad()
            if sum(normalized.values()) != workers:
                raise bad()

        if "lease_shape" in payload:
            shape = payload.get("lease_shape")
            if not _canonical_lease_shape_matches(shape, request_gpus):
                raise bad()
        return LeaseInfo(
            lease_id=lease_id,
            epoch=epoch,
            server_id=server_id,
            gpus=request_gpus,
            workers=workers,
            expires_at=expires_at,
            group_id=group_id,
        )

    async def adopt(self, payload: dict) -> LeaseInfo:
        """按 placement 兑换预分配租约；失败绝不回退 acquire。"""

        body = self._validate_adopt_payload(payload)
        response = await self._post(
            "/adopt",
            body,
            action="lease.adopt",
            ok_statuses=frozenset({200}),
            headers=self._agent_headers(),
            sanitize_error=True,
            error_prefix="adopt",
        )
        return self._parse_adopt_response(response, body)

    async def heartbeat(self, payload: dict) -> dict:
        """上报模型级心跳；仅状态观测，不经过写动作闸门。"""

        if not isinstance(payload, dict):
            raise ValueError("心跳 payload 必须是对象")
        try:
            encoded = json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode("utf-8")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("心跳 payload 不是合法 JSON 数据") from exc
        if len(encoded) > 64 * 1024:
            raise ValueError("心跳 payload 超过 64 KiB 上限")
        response = await self._post(
            "/heartbeat",
            payload,
            action=None,
            ok_statuses=frozenset({200, 202, 204}),
            headers=self._agent_headers(),
            sanitize_error=True,
            error_prefix="heartbeat",
        )
        if response.status_code == 204 or not response.content:
            return {}
        try:
            data = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise LeaseProtocolError(
                "中心心跳响应不是有效 JSON",
                status=response.status_code,
                detail="heartbeat_invalid_response",
            ) from exc
        if not isinstance(data, dict):
            raise LeaseProtocolError(
                "中心心跳响应必须是 JSON 对象",
                status=response.status_code,
                detail="heartbeat_invalid_response",
            )
        return data

    async def renew(self, lease: LeaseInfo) -> LeaseInfo:
        """续租；失败时不修改调用方持有的 lease（dataclass 不可变）。"""

        body = {
            "domain": self._domain,
            "lease_id": lease.lease_id,
            "epoch": lease.epoch,
            "ttl_s": self._ttl_s,
        }
        response = await self._post(
            "/renew",
            body,
            action="lease.renew",
            ok_statuses=frozenset({200}),
        )
        renewed = self._parse_lease(
            response,
            fallback=lease,
            default_gpus=lease.gpus,
            default_workers=lease.workers,
        )
        if renewed.lease_id != lease.lease_id or renewed.epoch != lease.epoch:
            raise LeaseProtocolError(
                "中心续租返回了不同的 lease_id/epoch",
                status=response.status_code,
            )
        return renewed

    async def release(self, lease: LeaseInfo) -> None:
        """释放租约；200/202/204 均视为已接受。"""

        body = {
            "domain": self._domain,
            "lease_id": lease.lease_id,
            "epoch": lease.epoch,
        }
        await self._post(
            "/release",
            body,
            action="lease.release",
            ok_statuses=frozenset({200, 202, 204}),
        )

    def _parse_lease(
        self,
        response: httpx.Response,
        *,
        fallback: LeaseInfo | None,
        default_gpus: list[int] | tuple[int, ...],
        default_workers: int,
    ) -> LeaseInfo:
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError) as exc:
            raise LeaseProtocolError(
                "中心响应不是有效 JSON", status=response.status_code
            ) from exc
        if not isinstance(payload, dict):
            raise LeaseProtocolError(
                "中心租约响应必须是 JSON 对象", status=response.status_code
            )

        def field(name: str):
            if name in payload:
                return payload[name]
            if fallback is not None:
                return getattr(fallback, name)
            return None

        lease_id = field("lease_id")
        if not isinstance(lease_id, str) or not lease_id:
            raise LeaseProtocolError(
                "中心响应缺少有效 lease_id", status=response.status_code
            )

        epoch = field("epoch")
        if not _is_int(epoch) or epoch < 0:
            raise LeaseProtocolError(
                "中心响应 epoch 必须是非负整数", status=response.status_code
            )

        server_id = field("server_id")
        if not isinstance(server_id, str) or not server_id:
            raise LeaseProtocolError(
                "中心响应缺少有效 server_id", status=response.status_code
            )

        raw_gpus = payload.get("gpus", default_gpus if fallback is None else fallback.gpus)
        if not isinstance(raw_gpus, (list, tuple)) or not all(
            _is_int(item) and item >= 0 for item in raw_gpus
        ):
            raise LeaseProtocolError(
                "中心响应 gpus 必须是整数列表", status=response.status_code
            )

        workers = payload.get(
            "workers", default_workers if fallback is None else fallback.workers
        )
        if not _is_int(workers) or workers < 1:
            raise LeaseProtocolError(
                "中心响应 workers 必须是正整数", status=response.status_code
            )

        # expires_at 必须由中心本次响应明确给出；renew 缺字段不能沿用旧值。
        # 上游真实返回浮点 Unix 秒，接受有限 int/float，拒绝 bool/非有限值。
        expires_at = payload.get("expires_at")
        if (
            not _is_finite_number(expires_at)
            or expires_at <= 0
            or expires_at > MAX_EXPIRES_AT
        ):
            raise LeaseProtocolError(
                "中心响应缺少有效 expires_at（Unix 秒）",
                status=response.status_code,
            )

        # group_id 缺省为 default；renew 响应缺省沿用旧租约，始终兼容旧中心。
        if "group_id" in payload:
            group_id = payload["group_id"]
            if not isinstance(group_id, str) or not group_id.strip():
                raise LeaseProtocolError(
                    "中心响应 group_id 必须是非空字符串",
                    status=response.status_code,
                )
        elif fallback is not None:
            group_id = fallback.group_id
        else:
            group_id = "default"

        return LeaseInfo(
            lease_id=lease_id,
            epoch=epoch,
            server_id=server_id,
            gpus=list(raw_gpus),
            workers=workers,
            expires_at=expires_at,
            group_id=group_id,
        )
