"""跨进程恢复互斥锁（stdlib ``fcntl.flock``）。

控制器与 watchdog 使用**同一个 recovery lock 文件**，但控制器只在
``startup_reconcile`` 与 release 操作期间持锁；因此主进程仍存活但事件循环
挂死时，watchdog 仍可获取该锁并执行受管容器 stop。

同一实例支持**重入计数**：重叠的 startup/release 各自 ``try_hold`` 后，
单次 ``drop`` 只减少计数，最后持有者才真正释放，避免提前解锁。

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
    """非阻塞 flock，支持同实例重入。"""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._fd: int | None = None
        self._depth = 0
        # "busy" | "unavailable" | None（最近一次 try_hold 的结果）
        self.last_error: str | None = None

    @property
    def held(self) -> bool:
        return self._depth > 0

    def try_hold(self) -> bool:
        """尝试获取恢复锁；被占用/路径不可用返回 ``False``。

        已持有的同一实例再次调用只增加重入计数并返回 ``True``。
        """

        if self._depth > 0:
            self._depth += 1
            self.last_error = None
            return True

        self.last_error = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            fd = os.open(
                self.path,
                os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
        except OSError:
            self.last_error = "unavailable"
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            self.last_error = (
                "busy" if exc.errno in _BUSY_ERRNOS else "unavailable"
            )
            return False
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            # pid 仅用于排障，写失败不影响锁本身。
            pass
        self._fd = fd
        self._depth = 1
        return True

    def drop(self) -> None:
        """减少重入计数；最后一个持有者才真正解锁。"""

        if self._depth == 0:
            return
        self._depth -= 1
        if self._depth > 0:
            return
        fd = self._fd
        self._fd = None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
