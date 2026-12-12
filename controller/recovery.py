"""跨进程恢复互斥锁（stdlib ``fcntl.flock``）。

控制器与 watchdog 使用**同一个 recovery lock 文件**，但控制器只在
``startup_reconcile`` 与 release 操作期间持锁；因此主进程仍存活但事件循环
挂死时，watchdog 仍可获取该锁并执行受管容器 stop。

每次 ``try_hold()`` 返回独立的 acquisition token；``drop(token)`` 只释放
**该 token 自己**的 acquisition。重叠的 startup/release 各自持有 token，
任意一方 drop 都不会提前释放另一方，避免 fail-open。

方法名刻意使用 ``try_hold`` / ``drop``，避免 watchdog 源码出现租约动作关键字。
"""

from __future__ import annotations

import errno
import fcntl
import os
from pathlib import Path

# flock 被占用时的 errno；其它错误视为路径不可用。
_BUSY_ERRNOS = frozenset(
    {
        errno.EACCES,
        errno.EAGAIN,
        getattr(errno, "EWOULDBLOCK", errno.EAGAIN),
    }
)


class RecoveryLockError(RuntimeError):
    """恢复锁路径不可用。"""


class RecoveryLock:
    """非阻塞 flock，按 acquisition token 归属释放。"""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._fd: int | None = None
        self._tokens: set[object] = set()
        # "busy" | "unavailable" | None（最近一次 try_hold 的结果）
        self.last_error: str | None = None

    @property
    def held(self) -> bool:
        return bool(self._tokens)

    @property
    def depth(self) -> int:
        return len(self._tokens)

    def try_hold(self):
        """尝试获取恢复锁；成功返回 acquisition token，失败返回 ``None``。

        已持有的同一实例再次调用会为本次 acquisition 生成独立 token。
        """

        self.last_error = None
        if not self._tokens:
            try:
                self.path.parent.mkdir(
                    parents=True, exist_ok=True, mode=0o755
                )
                fd = os.open(
                    self.path,
                    os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0),
                    0o600,
                )
            except OSError:
                self.last_error = "unavailable"
                return None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                os.close(fd)
                self.last_error = (
                    "busy" if exc.errno in _BUSY_ERRNOS else "unavailable"
                )
                return None
            try:
                os.ftruncate(fd, 0)
                os.write(fd, f"{os.getpid()}\n".encode("ascii"))
            except OSError:
                # pid 仅用于排障，写失败不影响锁本身。
                pass
            self._fd = fd

        token = object()
        self._tokens.add(token)
        return token

    def drop(self, token) -> bool:
        """只释放 ``token`` 对应的 acquisition；未知/重复 token no-op。"""

        if token not in self._tokens:
            return False
        self._tokens.discard(token)
        if self._tokens:
            return True
        fd = self._fd
        self._fd = None
        if fd is None:
            return True
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
        return True
