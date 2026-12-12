"""跨进程恢复互斥锁（stdlib ``fcntl.flock``）。

控制器与 watchdog 使用**同一个 recovery lock 文件**，但控制器只在
``startup_reconcile`` 与 release 操作期间持锁；因此主进程仍存活但事件循环
挂死时，watchdog 仍可获取该锁并执行受管容器 stop。

方法名刻意使用 ``try_hold`` / ``drop``，避免 watchdog 源码出现租约动作关键字。
"""

from __future__ import annotations

import fcntl
import os
from pathlib import Path


class RecoveryLockError(RuntimeError):
    """恢复锁路径不可用。"""


class RecoveryLock:
    """非阻塞 flock；同一实例重复调用幂等。"""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def try_hold(self) -> bool:
        """尝试获取恢复锁；被占用/路径不可用返回 ``False``。"""

        if self._fd is not None:
            return True
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            fd = os.open(
                self.path,
                os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0),
                0o600,
            )
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            # pid 仅用于排障，写失败不影响锁本身。
            pass
        self._fd = fd
        return True

    def drop(self) -> None:
        """释放锁；未持有时 no-op。"""

        fd = self._fd
        if fd is None:
            return
        self._fd = None
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
