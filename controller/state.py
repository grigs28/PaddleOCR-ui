"""安全状态文件。

只持久化白名单字段，绝不保存 token、secret 或完整响应。写入使用同目录临时
文件 + ``os.replace`` 原子替换，并强制 0600；损坏或不合规的 JSON 不崩溃，
返回空状态并把诊断留在 ``last_error``，原始文件保留以便排查。
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

# 设计允许的最小状态字段；后三项为状态机/恢复窗口所需的小项扩展。
ALLOWED_STATE_FIELDS = frozenset(
    {
        "lease_id",
        "epoch",
        "expires_at",
        "domain",
        "server_id",
        "engines",
        "updated_at",
        "state",
        "operation",
        "recovery_until",
    }
)

_SECRET_KEY_MARKERS = (
    "token",
    "secret",
    "password",
    "api_key",
    "apikey",
    "credential",
    "private_key",
    "authorization",
)


def _is_secret_key(key: object) -> bool:
    if not isinstance(key, str):
        return True
    normalized = key.lower().replace("-", "_")
    return any(marker in normalized for marker in _SECRET_KEY_MARKERS)


def _iter_nested_keys(value: Any):
    """递归产出任意层级里的键，用于发现敏感键。"""

    if isinstance(value, Mapping):
        for key, nested in value.items():
            yield key
            yield from _iter_nested_keys(nested)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_nested_keys(item)


def _strip_secret_keys(value: Any, dropped: list[str], path: str) -> Any:
    if isinstance(value, Mapping):
        cleaned: dict[Any, Any] = {}
        for key, nested in value.items():
            child_path = f"{path}.{key}" if path else str(key)
            if _is_secret_key(key):
                dropped.append(child_path)
                continue
            cleaned[key] = _strip_secret_keys(nested, dropped, child_path)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [
            _strip_secret_keys(item, dropped, f"{path}[{index}]")
            for index, item in enumerate(value)
        ]
    return value


class StateStore:
    """状态文件的加载/原子保存。"""

    def __init__(
        self,
        path: str | os.PathLike[str],
        allowed_fields: frozenset[str] | None = None,
    ) -> None:
        self._path = Path(path)
        self._allowed_fields = (
            ALLOWED_STATE_FIELDS if allowed_fields is None else frozenset(allowed_fields)
        )
        self.last_error: str | None = None
        # 区分“文件不存在/内容含被丢弃字段”与“真实读取失败”。读取失败时
        # 返回的空 dict 不能当作“没有 stored lease”，否则可能误停引擎。
        self.read_failed = False

    @property
    def path(self) -> Path:
        return self._path

    @property
    def allowed_fields(self) -> frozenset[str]:
        return self._allowed_fields

    def load(self) -> dict:
        """读取状态；任何异常都返回空 dict 并记录 ``last_error``。"""

        self.last_error = None
        self.read_failed = False
        try:
            raw = self._path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            self.read_failed = True
            self.last_error = f"无法读取状态文件: {exc.__class__.__name__}"
            return {}
        except UnicodeDecodeError:
            self.read_failed = True
            self.last_error = "状态文件不是有效 UTF-8 文本"
            return {}

        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            self.read_failed = True
            self.last_error = (
                f"状态文件 JSON 损坏: {exc.msg} "
                f"(line {exc.lineno} column {exc.colno})"
            )
            return {}

        if not isinstance(data, dict):
            self.read_failed = True
            self.last_error = "状态文件顶层必须是 JSON 对象"
            return {}

        dropped: list[str] = []
        cleaned: dict[str, Any] = {}
        for key, value in data.items():
            if (
                not isinstance(key, str)
                or key not in self._allowed_fields
                or _is_secret_key(key)
            ):
                dropped.append(str(key))
                continue
            cleaned[key] = _strip_secret_keys(value, dropped, key)

        if dropped:
            # 只报告数量，不回显键名：损坏/恶意状态文件的键也可能含敏感串。
            self.last_error = f"已忽略 {len(set(dropped))} 个不允许的状态字段"
        return cleaned

    def save(self, mapping: Mapping[str, Any]) -> None:
        """校验后原子写入状态；拒绝敏感键和非白名单字段。"""

        if not isinstance(mapping, Mapping):
            raise TypeError("状态必须是 str -> value 的映射")

        for key, value in mapping.items():
            if not isinstance(key, str):
                raise ValueError(f"状态字段名必须是字符串: {key!r}")
            if _is_secret_key(key):
                raise ValueError(f"状态文件禁止保存敏感字段: {key}")
            if key not in self._allowed_fields:
                raise ValueError(f"状态字段不在白名单内: {key}")
            for nested_key in _iter_nested_keys(value):
                if _is_secret_key(nested_key):
                    raise ValueError(
                        f"状态文件禁止保存敏感字段: {key}.{nested_key}"
                    )

        try:
            payload = json.dumps(dict(mapping), ensure_ascii=False, sort_keys=True)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"状态值无法序列化为 JSON: {exc}") from exc

        parent = self._path.parent
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)

        fd, tmp_name = tempfile.mkstemp(
            dir=parent,
            prefix=f".{self._path.name}.",
            suffix=".tmp",
        )
        try:
            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    fd = -1  # 所有权移交给文件对象
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            finally:
                if fd != -1:
                    os.close(fd)
            os.replace(tmp_name, self._path)
            os.chmod(self._path, 0o600)
            self.last_error = None
        finally:
            try:
                os.unlink(tmp_name)
            except FileNotFoundError:
                pass
