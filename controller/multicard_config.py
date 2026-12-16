"""多卡模式卡规格文件（``cards.json``）加载与校验。

所有容器名、健康检查 URL、实例 upstream 和本地前端监听地址都由该文件驱动，
不在代码里写死；校验失败必须 fail-closed（抛 ``ValueError``）。
"""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

MAX_CARD_SPECS_BYTES = 64 * 1024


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
    parsed_upstream = urlsplit(upstream)
    if parsed_upstream.path not in ("", "/"):
        raise ValueError(f"{label}.upstream 不能包含路径")
    if parsed_upstream.query or parsed_upstream.fragment:
        raise ValueError(f"{label}.upstream 不能包含 query 或 fragment")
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


def _split_listen(text: str) -> tuple[str, int]:
    if text.startswith("["):
        host, _sep, port_text = text[1:].partition("]:")
    else:
        host, _sep, port_text = text.rpartition(":")
    return host, int(port_text)


def _canonical_host(host: str) -> str:
    text = host.strip().lower()
    if text == "localhost":
        return "127.0.0.1"
    try:
        return str(ipaddress.ip_address(text))
    except ValueError:
        return text


def _validate_unique_layout(front, cards) -> None:
    front_keys: dict[tuple[str, int], str] = {}
    for engine in ("vl", "v6"):
        host, port = _split_listen(front[engine]["listen"])
        key = (_canonical_host(host), port)
        if key in front_keys:
            raise ValueError(
                f"front.{engine}.listen 与 {front_keys[key]} 冲突"
            )
        front_keys[key] = f"front.{engine}.listen"

    seen_upstreams: dict[tuple[str, int], str] = {}
    seen_containers: dict[str, str] = {}
    for gpu in sorted(cards):
        card = cards[gpu]
        for engine in ("vl", "v6"):
            spec = card.vl if engine == "vl" else card.v6
            label = f"cards.{gpu}.{engine}"
            parsed = urlsplit(spec.upstream)
            port = parsed.port if parsed.port is not None else 80
            key = (_canonical_host(parsed.hostname or ""), port)
            if key in front_keys:
                raise ValueError(
                    f"{label}.upstream 与 {front_keys[key]} 冲突"
                )
            if key in seen_upstreams:
                raise ValueError(
                    f"{label}.upstream 与 {seen_upstreams[key]}.upstream 重复"
                )
            seen_upstreams[key] = label
            for container in spec.containers:
                if container in seen_containers:
                    raise ValueError(
                        f"{label}.containers 容器名重复: {container}"
                    )
                seen_containers[container] = label


def parse_card_specs(payload) -> CardSpecs:
    """校验并解析 ``cards.json`` 内容（已解码 JSON 对象）。"""

    if not isinstance(payload, dict):
        raise ValueError("cards.json 顶层必须是 JSON 对象")
    front = _parse_front(payload.get("front"))
    cards = _parse_cards(payload.get("cards"))
    _validate_unique_layout(front, cards)
    return CardSpecs(front=front, cards=cards)


def _read_card_specs_bytes(path: str | Path) -> bytes:
    """按受控文件规则以二进制读取 ``cards.json``。

    只接受绝对路径的普通文件：``lstat`` + ``O_NOFOLLOW`` 拒绝符号链接/FIFO，
    要求属主为当前用户、权限精确 0600、大小 1..64 KiB；不合规抛 ``ValueError``。
    文件缺失保留 ``FileNotFoundError``（``OSError``）。
    """

    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError("cards.json 路径必须是绝对路径")
    try:
        precheck = os.lstat(candidate)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ValueError(
            f"cards.json 无法访问: {type(exc).__name__}"
        ) from exc
    if not stat.S_ISREG(precheck.st_mode):
        raise ValueError("cards.json 必须是普通文件且不能是符号链接")

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("cards.json 不能是符号链接") from exc
        raise ValueError(
            f"cards.json 无法打开: {type(exc).__name__}"
        ) from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("cards.json 必须是普通文件")
        if info.st_uid != os.geteuid():
            raise ValueError("cards.json 属主必须是当前用户")
        if stat.S_IMODE(info.st_mode) != 0o600:
            raise ValueError("cards.json 权限必须是 0600")
        if info.st_size <= 0:
            raise ValueError("cards.json 不能为空")
        if info.st_size > MAX_CARD_SPECS_BYTES:
            raise ValueError("cards.json 超过 64 KiB 上限")
        data = bytearray()
        remaining = MAX_CARD_SPECS_BYTES
        while remaining > 0:
            chunk = os.read(fd, min(65536, remaining))
            if not chunk:
                break
            data.extend(chunk)
            remaining -= len(chunk)
        if len(data) > MAX_CARD_SPECS_BYTES:
            raise ValueError("cards.json 超过 64 KiB 上限")
    except OSError as exc:
        raise ValueError(
            f"读取 cards.json 失败: {type(exc).__name__}"
        ) from exc
    finally:
        os.close(fd)
    return bytes(data)


def load_card_specs(path: str | Path) -> CardSpecs:
    """读取并校验 ``cards.json``；文件缺失保留 ``OSError``，不安全/非法抛 ``ValueError``。"""

    data = _read_card_specs_bytes(path)
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("cards.json 不是有效 UTF-8") from exc
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"cards.json 不是有效 JSON: {exc.msg}") from exc
    return parse_card_specs(payload)
