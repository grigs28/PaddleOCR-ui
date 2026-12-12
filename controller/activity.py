"""内存活动表。

按 ``engine + request_id`` 去重，供 ensure/touch 记录在途请求。活动表不持久化：
控制器重启后由 ``heartbeat`` 对未知 ID 执行 upsert 恢复登记，``end`` 对未知 ID
保持 no-op，避免网关重试产生负计数。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

DEFAULT_STALE_S = 14400
DEFAULT_ENGINES = ("vl", "v6")


@dataclass
class _ActivityEntry:
    engine: str
    request_id: str
    started_at: datetime
    last_seen: datetime


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


class ActivityRegistry:
    """进程内活动表；所有时间由调用方注入，测试不需要真实 sleep。"""

    def __init__(self, stale_s: int = DEFAULT_STALE_S) -> None:
        self._stale_s = stale_s
        self._entries: dict[tuple[str, str], _ActivityEntry] = {}
        self._last_activity: datetime | None = None

    @property
    def stale_s(self) -> int:
        return self._stale_s

    @property
    def last_activity(self) -> datetime | None:
        """最近一次活动事件（start/heartbeat/有效 end）的时间。"""

        return self._last_activity

    def start(self, engine: str, request_id: str, now: datetime) -> None:
        """登记活动；同一 ``engine+request_id`` 幂等，只刷新 last_seen。"""

        key = (engine, request_id)
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _ActivityEntry(
                engine=engine,
                request_id=request_id,
                started_at=now,
                last_seen=now,
            )
        else:
            entry.last_seen = now
        self._last_activity = now

    def heartbeat(self, engine: str, request_id: str, now: datetime) -> None:
        """刷新活动；未知 ID 执行 upsert，便于控制器重启后接管长请求。"""

        key = (engine, request_id)
        entry = self._entries.get(key)
        if entry is None:
            self._entries[key] = _ActivityEntry(
                engine=engine,
                request_id=request_id,
                started_at=now,
                last_seen=now,
            )
        else:
            entry.last_seen = now
        self._last_activity = now

    def end(self, engine: str, request_id: str, now: datetime) -> bool:
        """移除活动；未知 ID 返回 False 且不改变计数/最近活动时间。"""

        removed = self._entries.pop((engine, request_id), None)
        if removed is None:
            return False
        self._last_activity = now
        return True

    def active_count(self, engine: str | None = None) -> int:
        """返回指定引擎或全部引擎的在途数量。"""

        if engine is None:
            return len(self._entries)
        return sum(1 for entry in self._entries.values() if entry.engine == engine)

    def expire_stale(self, now: datetime) -> int:
        """清理超过 stale 阈值的活动，返回清理数量；不修改最近活动时间。"""

        stale_keys = [
            key
            for key, entry in self._entries.items()
            if (now - entry.last_seen).total_seconds() >= self._stale_s
        ]
        for key in stale_keys:
            del self._entries[key]
        return len(stale_keys)

    def snapshot(self) -> dict:
        """返回不含 request_id、令牌或请求内容的只读摘要。"""

        engine_names = list(DEFAULT_ENGINES)
        for engine, _request_id in self._entries:
            if engine not in engine_names:
                engine_names.append(engine)

        engines: dict[str, dict] = {}
        for engine in engine_names:
            entries = [
                entry for entry in self._entries.values() if entry.engine == engine
            ]
            latest = max(
                (entry.last_seen for entry in entries),
                default=None,
            )
            engines[engine] = {
                "active_count": len(entries),
                "last_activity": _iso(latest),
            }

        return {
            "active_count": len(self._entries),
            "last_activity": _iso(self._last_activity),
            "stale_s": self._stale_s,
            "engines": engines,
        }
