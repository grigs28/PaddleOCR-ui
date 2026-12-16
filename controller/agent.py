"""71 Agent ``/agent/exec`` 白名单客户端。

Agent 通过 ``name`` 执行 ``docker.start`` / ``docker.stop``；``svc.status`` 同样
使用 ``name``。Agent 业务成功响应是顶层 ``{"ok": true, ...}``，不包 ``data``。

``gpu.list`` 返回空数组、缺字段或 Agent 报错时抛 :class:`GpuStatusUnavailable`，
绝不把“查不到 GPU”当成 ``used_mb=0``。请求体上限 64 KiB。

所有非只读 op（包括未知 op）都必须经过 :class:`controller.actions.ActionGate`；
``DRY_RUN=1`` 下只允许 ``gpu.list/svc.status/svc.health/docker.ps``。
"""

from __future__ import annotations

import json

import httpx

from controller.actions import ActionGate

AGENT_EXEC_PATH = "/agent/exec"
MAX_BODY_BYTES = 64 * 1024

READ_ONLY_OPS = frozenset(
    {
        "gpu.list",
        "svc.status",
        "svc.health",
        "docker.ps",
    }
)


class AgentError(Exception):
    """Agent 调用失败；``error`` 来自 Agent 的 ``error`` 字段。"""

    def __init__(
        self,
        message: str,
        *,
        error: str | None = None,
        status: int | None = None,
    ) -> None:
        self.error = error if error is not None else message
        self.status = status
        super().__init__(message)


class AgentProtocolError(AgentError):
    """Agent 响应不是约定的顶层 ``{ok,error,...}`` 结构。"""


class AgentPayloadTooLarge(AgentError):
    """请求体达到或超过 64 KiB。"""


class GpuStatusUnavailable(AgentError):
    """GPU 状态不可用；调用方不得将其视为 GPU 空闲。"""


def _as_error_text(value) -> str | None:
    if isinstance(value, str) and value:
        return value
    return None


class AgentClient:
    """Agent 白名单 exec 客户端。"""

    def __init__(
        self,
        settings,
        base_url: str,
        *,
        client: httpx.AsyncClient | None = None,
        gate: ActionGate | None = None,
        token: str | None = None,
        token_header: str = "X-Agent-Token",
        gpu_index: int | None = None,
        timeout: float = 30.0,
        max_body_bytes: int = MAX_BODY_BYTES,
    ) -> None:
        self._settings = settings
        self._base_url = base_url.rstrip("/")
        settings_gate = ActionGate.from_settings(settings)
        # 注入闸门只能进一步收紧，不能绕过 settings 的 DRY_RUN/TAKEOVER。
        self._gate = (
            settings_gate
            if gate is None
            else ActionGate(settings_gate.allowed and gate.allowed)
        )
        self._token = token
        self._token_header = token_header
        self._gpu_index = settings.gpu if gpu_index is None else gpu_index
        self._max_body_bytes = max_body_bytes
        self._owns_http = client is None
        self._http = (
            client
            if client is not None
            else httpx.AsyncClient(follow_redirects=False, timeout=timeout)
        )

    @property
    def http(self) -> httpx.AsyncClient:
        return self._http

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._token:
            headers[self._token_header] = self._token
        return headers

    async def exec(self, op: str, **params) -> dict:
        """执行白名单 op，返回顶层成功字段；写 op 先经过统一闸门。"""

        if not isinstance(op, str) or not op:
            raise AgentProtocolError("Agent op 必须是非空字符串")
        if op not in READ_ONLY_OPS:
            self._gate.require(op)

        body = {"op": op, **params}
        try:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
        except (TypeError, ValueError) as exc:
            raise AgentProtocolError(f"Agent 参数无法序列化: {exc}") from exc
        if len(encoded) >= self._max_body_bytes:
            raise AgentPayloadTooLarge(
                f"Agent 请求体达到或超过 {self._max_body_bytes} 字节"
            )

        response = await self._http.post(
            f"{self._base_url}{AGENT_EXEC_PATH}",
            content=encoded,
            headers=self._headers(),
            follow_redirects=False,
        )
        return self._parse_response(response)

    def _parse_response(self, response: httpx.Response) -> dict:
        error_text = None
        payload = None
        try:
            payload = response.json()
        except (ValueError, json.JSONDecodeError):
            payload = None
        if isinstance(payload, dict):
            error_text = _as_error_text(payload.get("error")) or _as_error_text(
                payload.get("detail")
            )

        if not 200 <= response.status_code < 300:
            detail = error_text or f"HTTP {response.status_code}"
            raise AgentError(
                f"Agent HTTP {response.status_code}: {detail}",
                error=detail,
                status=response.status_code,
            )

        if not isinstance(payload, dict):
            raise AgentProtocolError(
                "Agent 响应不是有效 JSON 对象", status=response.status_code
            )
        if "ok" not in payload:
            raise AgentProtocolError(
                "Agent 响应缺少 ok 字段", status=response.status_code
            )
        if payload["ok"] is not True:
            if payload["ok"] is not False:
                raise AgentProtocolError(
                    "Agent 响应 ok 必须是布尔值", status=response.status_code
                )
            detail = error_text or "Agent 返回 ok=false"
            raise AgentError(detail, error=detail)

        data = payload.get("data")
        if "data" in payload and not isinstance(data, dict):
            raise AgentProtocolError(
                "Agent 响应 data 必须是 JSON 对象",
                status=response.status_code,
            )
        if isinstance(data, dict):
            # 兼容早期 data 包装；真实 Agent 直接返回顶层字段。
            return data
        return {
            key: value
            for key, value in payload.items()
            if key not in ("ok", "error")
        }

    async def docker_action(self, action: str, container: str) -> dict:
        """``docker.start`` / ``docker.stop``，body 使用真实契约 ``name``。"""

        if action not in ("start", "stop"):
            raise AgentProtocolError(f"不支持的 docker 动作: {action!r}")
        if not isinstance(container, str) or not container:
            raise AgentProtocolError("docker 动作必须提供容器名")
        return await self.exec(f"docker.{action}", name=container)

    async def svc_status(self, service_key: str) -> dict:
        """``svc.status`` 使用 manifest 服务键，body 字段为 ``name``。"""

        if not isinstance(service_key, str) or not service_key:
            raise AgentProtocolError("svc.status 必须提供 manifest 服务键")
        return await self.exec("svc.status", name=service_key)

    async def gpu_used_mb(self, gpu_index: int | None = None) -> int:
        """指定物理卡的已用显存（MiB）；默认 ``settings.gpu``。

        任何不确定都抛 :class:`GpuStatusUnavailable`。
        """

        if gpu_index is None:
            target_index = self._gpu_index
        else:
            if (
                isinstance(gpu_index, bool)
                or not isinstance(gpu_index, int)
                or gpu_index < 0
            ):
                raise ValueError("gpu_index 必须是非负整数")
            target_index = gpu_index

        try:
            data = await self.exec("gpu.list")
        except AgentError as exc:
            raise GpuStatusUnavailable(
                f"gpu.list 不可用: {exc.error}",
                error=exc.error,
                status=exc.status,
            ) from exc

        entries = data.get("gpus")
        if not isinstance(entries, list) or not entries:
            raise GpuStatusUnavailable("gpu.list 未返回非空 GPU 数组")

        parsed: list[tuple[int | None, int]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            used = item.get("used_mb")
            if isinstance(used, bool) or not isinstance(used, int) or used < 0:
                continue
            index = item.get("index", item.get("gpu_index"))
            if isinstance(index, bool) or not isinstance(index, int):
                index = None
            parsed.append((index, used))

        if not parsed:
            raise GpuStatusUnavailable("gpu.list 没有可解析的 used_mb")

        # 必须精确命中目标 GPU index；其他卡、单条记录或 index 缺失都不得兜底。
        for index, used in parsed:
            if index is not None and index == target_index:
                return used
        raise GpuStatusUnavailable(
            f"gpu.list 缺少配置 GPU {target_index} 的有效 used_mb"
        )

    async def container_states(self) -> dict[str, str]:
        """返回 ``{容器名: state}``；形状不符合契约时抛协议错误。"""

        data = await self.exec("docker.ps")
        raw = data.get("containers", data)
        states: dict[str, str] = {}

        if isinstance(raw, dict):
            for name, value in raw.items():
                if not isinstance(name, str):
                    continue
                if isinstance(value, str):
                    states[name] = value
                elif isinstance(value, dict):
                    state = value.get("state", value.get("status"))
                    if isinstance(state, str):
                        states[name] = state
            return states

        if isinstance(raw, list):
            for item in raw:
                if not isinstance(item, dict):
                    continue
                name = item.get("name") or item.get("container")
                state = item.get("state", item.get("status"))
                if isinstance(name, str) and isinstance(state, str):
                    states[name] = state
            return states

        raise AgentProtocolError("docker.ps 响应形状无法解析")
