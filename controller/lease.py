"""中心租约客户端。

中心地址形如 ``https://<center>:8443``，API 前缀 ``/api/cluster/lease``：
``acquire`` / ``renew`` / ``release``。客户端强制 HTTPS、不跟随重定向、
响应上限 1 MiB；所有写动作先经过 :class:`controller.actions.ActionGate`。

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


class LeaseError(Exception):
    """中心租约调用失败；``status`` 为 HTTP 状态（协议错误时为 None）。"""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        detail: str | None = None,
    ) -> None:
        self.status = status
        self.detail = detail if detail is not None else message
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

    async def _post(
        self,
        path: str,
        body: dict,
        *,
        action: str,
        ok_statuses: frozenset[int],
        timeout: float | None = None,
    ) -> httpx.Response:
        self._gate.require(action)
        request = self._http.build_request(
            "POST",
            f"{self._base_url}{LEASE_PATH_PREFIX}{path}",
            json=body,
            headers=self._headers(),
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
        finally:
            try:
                await response.aclose()
            except httpx.HTTPError:
                pass

        response = httpx.Response(
            response.status_code,
            headers=response.headers,
            content=bytes(content),
        )
        if response.status_code not in ok_statuses:
            detail = _extract_detail(response)
            raise _error_for(response.status_code, detail)
        return response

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
