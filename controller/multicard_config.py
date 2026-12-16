"""多卡模式卡规格文件（``cards.json``）加载与校验。

所有容器名、健康检查 URL、实例 upstream 和本地前端监听地址都由该文件驱动，
不在代码里写死；校验失败必须 fail-closed（抛 ``ValueError``）。
"""

from __future__ import annotations

import ipaddress
import json
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit


@dataclass(frozen=True)
class CardEngineSpec:
    """单卡单引擎的受管容器、健康检查与转发目标。"""

    containers: tuple[str, ...]
    health_urls: tuple[str, ...]
    upstream: str


@dataclass(frozen=True)
class CardSpec:
    """单张物理卡上的 VL 与 v6 实例规格。"""

    gpu: int
    vl: CardEngineSpec
    v6: CardEngineSpec


@dataclass(frozen=True)
class CardSpecs:
    """``cards.json`` 解析结果；``front`` 保留 ``{"vl": {"listen": ...}}`` 结构。"""

    front: dict[str, dict[str, str]]
    cards: dict[int, CardSpec]


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _require_non_empty_string(value, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} 必须是非空字符串")
    text = value.strip()
    if not text:
        raise ValueError(f"{label} 必须是非空字符串")
    return text


def _validate_http_loopback_url(value, label: str) -> str:
    text = _require_non_empty_string(value, label)
    parsed = urlsplit(text)
    if parsed.scheme.lower() != "http":
        raise ValueError(f"{label} 必须是 http 回环地址")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError(f"{label} 不得包含凭据")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError(f"{label} 端口非法") from exc
    if not parsed.netloc or not _is_loopback_host(parsed.hostname):
        raise ValueError(f"{label} 必须是 http 回环地址")
    return text


def _validate_listen(value, label: str) -> str:
    text = _require_non_empty_string(value, label)
    if text.startswith("["):
        host, sep, port_text = text[1:].partition("]:")
        if not sep:
            raise ValueError(f"{label} 必须是 host:port")
    else:
        host, sep, port_text = text.rpartition(":")
        if not sep or ":" in host:
            raise ValueError(f"{label} 必须是 host:port")
    if not _is_loopback_host(host):
        raise ValueError(f"{label} 必须是回环监听地址")
    if not port_text.isascii() or not port_text.isdigit():
        raise ValueError(f"{label} 端口必须是整数")
    port = int(port_text)
    if not 1 <= port <= 65535:
        raise ValueError(f"{label} 端口超出范围")
    return text


def _parse_engine_spec(raw, label: str) -> CardEngineSpec:
    if not isinstance(raw, dict):
        raise ValueError(f"{label} 必须是 JSON 对象")

    containers = raw.get("containers")
    if not isinstance(containers, list) or not containers:
        raise ValueError(f"{label}.containers 必须是非空数组")
    parsed_containers = []
    for item in containers:
        parsed_containers.append(
            _require_non_empty_string(item, f"{label}.containers")
        )

    health_urls = raw.get("health_urls")
    if not isinstance(health_urls, list) or not health_urls:
        raise ValueError(f"{label}.health_urls 必须是非空数组")
    parsed_health_urls = [
        _validate_http_loopback_url(item, f"{label}.health_urls")
        for item in health_urls
    ]

    upstream = _validate_http_loopback_url(
        raw.get("upstream"), f"{label}.upstream"
    )
    return CardEngineSpec(
        containers=tuple(parsed_containers),
        health_urls=tuple(parsed_health_urls),
        upstream=upstream,
    )


def _parse_gpu_key(key) -> int:
    if not isinstance(key, str) or not key:
        raise ValueError("cards 的 GPU 键必须是非负整数")
    if not key.isascii() or not key.isdigit():
        raise ValueError("cards 的 GPU 键必须是非负整数")
    if len(key) > 1 and key.startswith("0"):
        raise ValueError("cards 的 GPU 键不能有前导零")
    return int(key)


def _parse_front(raw) -> dict[str, dict[str, str]]:
    if not isinstance(raw, dict):
        raise ValueError("front 必须是 JSON 对象")
    front: dict[str, dict[str, str]] = {}
    for engine in ("vl", "v6"):
        section = raw.get(engine)
        if not isinstance(section, dict):
            raise ValueError(f"front.{engine} 必须是 JSON 对象")
        listen = _validate_listen(
            section.get("listen"), f"front.{engine}.listen"
        )
        front[engine] = {"listen": listen}
    return front


def _parse_cards(raw) -> dict[int, CardSpec]:
    if not isinstance(raw, dict) or not raw:
        raise ValueError("cards 必须是非空 JSON 对象")
    cards: dict[int, CardSpec] = {}
    for key, section in raw.items():
        gpu = _parse_gpu_key(key)
        if gpu in cards:
            raise ValueError(f"cards 存在重复 GPU: {gpu}")
        if not isinstance(section, dict):
            raise ValueError(f"cards.{key} 必须是 JSON 对象")
        vl = _parse_engine_spec(section.get("vl"), f"cards.{key}.vl")
        v6 = _parse_engine_spec(section.get("v6"), f"cards.{key}.v6")
        cards[gpu] = CardSpec(gpu=gpu, vl=vl, v6=v6)
    return cards


def parse_card_specs(payload) -> CardSpecs:
    """校验并解析 ``cards.json`` 内容（已解码 JSON 对象）。"""

    if not isinstance(payload, dict):
        raise ValueError("cards.json 顶层必须是 JSON 对象")
    front = _parse_front(payload.get("front"))
    cards = _parse_cards(payload.get("cards"))
    return CardSpecs(front=front, cards=cards)


def load_card_specs(path: str | Path) -> CardSpecs:
    """读取并校验 ``cards.json``；文件缺失保留 ``OSError``，内容非法抛 ``ValueError``。"""

    text = Path(path).read_text(encoding="utf-8")
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"cards.json 不是有效 JSON: {exc.msg}") from exc
    return parse_card_specs(payload)
