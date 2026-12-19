"""中心 ``/api/cluster/config`` 允许 GPU 配置拉取。

中心不可达、401、响应超大、非法 JSON 或配置内容非法时，保留上次成功配置
（last-known-good），只在返回值的 ``last_error`` 中记录错误，不影响已有实例
和租约。token 只用于 ``X-Agent-Token`` 请求头，绝不进入错误文本或状态。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from dataclasses import dataclass, replace
from pathlib import Path

import httpx

CONFIG_PATH = "/api/cluster/config"
MAX_CONFIG_BYTES = 256 * 1024
DOMAIN_NAME = "PADDLEOCR"


def make_group_id(domain: str, gpus) -> str:
    """按中心 0.40.x 规则生成域级 group_id（不含模型）。

    ``grp-`` + sha256(json.dumps([DOMAIN, sorted(gpus)], ensure_ascii=False,
    separators=(",", ":"))).hexdigest()[:40]。
    """

    if gpus is None or isinstance(gpus, (str, bytes, bool)):
        raise ValueError("gpus 必须是整数序列")
    try:
        items = list(gpus)
    except TypeError as exc:
        raise ValueError("gpus 必须是整数序列") from exc
    normalized: list[int] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            raise ValueError("gpus 必须是非负整数序列")
        if item in normalized:
            raise ValueError("gpus 不能重复")
        normalized.append(item)
    if not normalized:
        raise ValueError("gpus 不能为空")
    normalized.sort()
    key = json.dumps(
        [str(domain or "").upper(), normalized],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return "grp-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:40]


def placement_group_id(gpus, domain: str = DOMAIN_NAME) -> str:
    """PADDLEOCR 域级 group_id 便捷入口。"""

    return make_group_id(domain, gpus)


def lease_shape_for_gpus(gpus):
    """返回域级 canonical 租约形状；非法/空卡集返回 None。"""

    if gpus is None or isinstance(gpus, (str, bytes, bool)):
        return None
    try:
        items = list(gpus)
    except TypeError:
        return None
    out: list[int] = []
    for item in items:
        if isinstance(item, bool) or not isinstance(item, int) or item < 0:
            return None
        if item in out:
            return None
        out.append(item)
    if not out:
        return None
    out.sort()
    return {
        "gpus": list(out),
        "workers": len(out),
        "mem_budget_mb": 0,
        "cards": len(out),
        "capacity": len(out),
        "workers_map": {str(g): 1 for g in out},
    }


@dataclass(frozen=True)
class AllowedConfig:
    """本服务器当前允许使用的 GPU 配置。"""

    server_id: str = ""
    epoch: int | str = 0
    revision: int = 0
    vl_gpus: tuple[int, ...] = ()
    v6_gpus: tuple[int, ...] = ()
    last_error: str | None = None
    updated_at: float | None = None


def _is_int(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_epoch(raw, errors: list[str]) -> int | str:
    """中心真实 epoch 是字符串标识；兼容旧测试的非负 int。"""

    if _is_int(raw):
        if raw >= 0:
            return raw
        errors.append("缺少有效 epoch")
        return 0
    if isinstance(raw, str):
        if (
            1 <= len(raw) <= 128
            and raw.strip()
            and not any(
                ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw
            )
        ):
            return raw
        errors.append("epoch 字符串非法")
        return 0
    errors.append("缺少有效 epoch")
    return 0


def _parse_gpu_list(raw, label: str, errors: list[str]) -> tuple[int, ...]:
    if not isinstance(raw, list):
        errors.append(f"{label} 必须是整数数组")
        return ()
    result: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if not _is_int(item) or item < 0:
            errors.append(f"{label} 含非法 GPU 编号")
            return ()
        if item in seen:
            continue
        seen.add(item)
        result.append(item)
    return tuple(result)


def _parse_model_gpus(
    models: dict, engine: str, errors: list[str]
) -> tuple[int, ...]:
    model = models.get(engine)
    if not isinstance(model, dict):
        errors.append(f"models.{engine} 缺失或不是对象")
        return ()
    enabled = model.get("enabled", True)
    if not isinstance(enabled, bool):
        errors.append(f"models.{engine}.enabled 必须是布尔值")
        return ()
    if enabled is False:
        return ()
    if "gpus" not in model:
        errors.append(f"models.{engine} 缺少 gpus")
        return ()
    return _parse_gpu_list(model.get("gpus"), f"models.{engine}.gpus", errors)


def parse_center_config(payload, card_specs) -> AllowedConfig:
    """解析中心配置；非法/缺失字段记录 ``last_error``，绝不抛异常。"""

    errors: list[str] = []
    if not isinstance(payload, dict):
        return AllowedConfig(last_error="中心配置必须是 JSON 对象")

    server_id = payload.get("server_id")
    if not isinstance(server_id, str) or not server_id:
        errors.append("缺少有效 server_id")
        server_id = ""

    epoch = _parse_epoch(payload.get("epoch"), errors)

    revision = payload.get("revision")
    if not _is_int(revision) or revision < 0:
        errors.append("缺少有效 revision")
        revision = 0

    vl_gpus: tuple[int, ...] = ()
    v6_gpus: tuple[int, ...] = ()
    domains = payload.get("domains")
    domain = domains.get(DOMAIN_NAME) if isinstance(domains, dict) else None
    if not isinstance(domain, dict):
        errors.append(f"缺少 domains.{DOMAIN_NAME}")
    elif "models" in domain:
        models = domain.get("models")
        if not isinstance(models, dict):
            errors.append(f"domains.{DOMAIN_NAME}.models 必须是 JSON 对象")
        else:
            vl_gpus = _parse_model_gpus(models, "vl", errors)
            v6_gpus = _parse_model_gpus(models, "v6", errors)
    elif "gpus" in domain:
        shared = _parse_gpu_list(
            domain.get("gpus"), f"domains.{DOMAIN_NAME}.gpus", errors
        )
        vl_gpus = shared
        v6_gpus = shared
    else:
        errors.append(f"domains.{DOMAIN_NAME} 缺少 models 或 gpus")

    # 只保留本机 cards.json 中存在的卡；其余忽略，不算错误。
    known_gpus = set(card_specs.cards)
    vl_gpus = tuple(gpu for gpu in vl_gpus if gpu in known_gpus)
    v6_gpus = tuple(gpu for gpu in v6_gpus if gpu in known_gpus)

    return AllowedConfig(
        server_id=server_id,
        epoch=epoch,
        revision=revision,
        vl_gpus=vl_gpus,
        v6_gpus=v6_gpus,
        last_error="; ".join(errors) if errors else None,
    )


class CenterConfigClient:
    """中心配置异步客户端；失败保留 last-known-good。"""

    def __init__(
        self,
        center_url: str,
        token: str | None,
        ca_file: str | Path | None,
        card_specs,
        timeout: float = 3.0,
        *,
        client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        clock=None,
    ) -> None:
        if not isinstance(center_url, str) or not center_url.startswith(
            "https://"
        ):
            raise ValueError("中心配置地址必须使用 HTTPS")
        self._base_url = center_url.rstrip("/")
        self._token = token
        self._card_specs = card_specs
        self._timeout = timeout
        self._clock = clock or time.time
        self._last = AllowedConfig()
        self._owns_http = client is None
        if client is not None:
            self._http = client
        else:
            kwargs = {
                "follow_redirects": False,
                "timeout": timeout,
            }
            if ca_file:
                kwargs["verify"] = str(ca_file)
            if transport is not None:
                kwargs["transport"] = transport
            self._http = httpx.AsyncClient(**kwargs)

    @property
    def http(self) -> httpx.AsyncClient:
        return self._http

    @property
    def last_config(self) -> AllowedConfig:
        return self._last

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    def _headers(self) -> dict[str, str]:
        headers = {"Accept-Encoding": "identity"}
        if self._token:
            headers["X-Agent-Token"] = self._token
        return headers

    def _sanitize(self, text: str) -> str:
        if self._token:
            return text.replace(self._token, "***")
        return text

    def _with_error(self, message: str) -> AllowedConfig:
        return replace(self._last, last_error=self._sanitize(message))

    async def _request(self) -> tuple[int, bytes]:
        url = f"{self._base_url}{CONFIG_PATH}"
        async with self._http.stream(
            "GET",
            url,
            headers=self._headers(),
            timeout=self._timeout,
            follow_redirects=False,
        ) as response:
            status = response.status_code
            if status != 200:
                return status, b""

            encoding = response.headers.get("content-encoding")
            if encoding is not None and encoding.strip().lower() != "identity":
                raise ValueError(
                    "中心配置响应使用了不支持的 Content-Encoding"
                )

            declared_length = response.headers.get("content-length")
            if declared_length is not None:
                try:
                    declared_bytes = int(declared_length)
                except ValueError:
                    declared_bytes = None
                if (
                    declared_bytes is not None
                    and declared_bytes > MAX_CONFIG_BYTES
                ):
                    raise ValueError("中心配置响应超过 256 KiB 上限")

            content = bytearray()
            if response.is_stream_consumed:
                if len(response.content) > MAX_CONFIG_BYTES:
                    raise ValueError("中心配置响应超过 256 KiB 上限")
                content.extend(response.content)
            else:
                remaining = MAX_CONFIG_BYTES
                async for chunk in response.aiter_raw():
                    if len(chunk) > remaining:
                        raise ValueError("中心配置响应超过 256 KiB 上限")
                    content.extend(chunk)
                    remaining -= len(chunk)
            return status, bytes(content)

    async def fetch(self) -> AllowedConfig:
        """拉取一次中心配置；任何失败返回 last-known-good + ``last_error``。"""

        try:
            # 总 deadline 覆盖建连、发送与流式读取，防止慢速滴流长期占用请求。
            async with asyncio.timeout(self._timeout):
                status, body = await self._request()
        except Exception as exc:  # noqa: BLE001 - 网络/协议/超时错误统一降级
            message = (
                f"{type(exc).__name__}: {exc}"
                if str(exc)
                else type(exc).__name__
            )
            return self._with_error(message)

        if status != 200:
            return self._with_error(f"中心配置请求失败: HTTP {status}")

        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception as exc:  # noqa: BLE001 - 含 RecursionError/MemoryError 等
            # 只记录异常类型，绝不回显响应体。
            return self._with_error(
                f"中心配置响应不是有效 JSON: {type(exc).__name__}"
            )

        try:
            parsed = parse_center_config(payload, self._card_specs)
        except Exception as exc:  # noqa: BLE001 - 解析异常不得中断服务
            return self._with_error(
                f"中心配置解析失败: {type(exc).__name__}"
            )
        if parsed.last_error:
            return self._with_error(parsed.last_error)

        updated = replace(
            parsed,
            last_error=None,
            updated_at=float(self._clock()),
        )
        self._last = updated
        return updated
