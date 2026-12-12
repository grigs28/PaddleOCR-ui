"""stdlib-only 安全 secret 文件读取。

控制器控制面 token、中心 token、Agent token 与 watchdog 必须共用同一实现：

- 只接受绝对路径；拒绝 ``/``、``/.``、``//``、``..``、相对路径、尾部斜杠；
- ``O_NOFOLLOW`` 拒绝符号链接，``fstat`` 要求普通文件；
- 权限必须**精确 0600**（含 setuid/setgid/sticky 位也拒绝）；
- 文件大小 1..``max_bytes``（默认 4096），UTF-8 读取后去除首尾空白；
- 任何不合规都返回 ``None``，绝不回显文件内容。
"""

from __future__ import annotations

import os
import stat
from pathlib import Path, PurePosixPath

DEFAULT_MAX_SECRET_BYTES = 4096


def validate_secret_path(path) -> Path | None:
    """校验路径形态；可疑路径统一返回 ``None``。"""

    if path is None:
        return None
    try:
        text = str(path).strip()
    except Exception:  # noqa: BLE001 - 任意异常都视为不合规
        return None
    if not text:
        return None
    if text in {"/", "//", "/.", "/./", "./", "."}:
        return None
    if "//" in text:
        return None
    if text.endswith("/") or text.endswith("/."):
        return None
    candidate = Path(text)
    if not candidate.is_absolute():
        return None
    if ".." in PurePosixPath(text).parts:
        return None
    return candidate


def read_secure_secret(
    path, *, max_bytes: int = DEFAULT_MAX_SECRET_BYTES
) -> str | None:
    """读取受控 secret 文件；任何不合规/不可读/为空都返回 ``None``。"""

    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool):
        return None
    if max_bytes <= 0:
        return None

    candidate = validate_secret_path(path)
    if candidate is None:
        return None

    # 先 lstat 拒绝目录/FIFO/设备/symlink，避免打开特殊文件产生副作用；
    # 打开后再 fstat 复核普通文件与权限，防止 TOCTOU。
    try:
        precheck = os.lstat(candidate)
    except OSError:
        return None
    if not stat.S_ISREG(precheck.st_mode):
        return None

    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    # FIFO 等非普通文件不得阻塞打开；fstat 会拒绝非普通文件。
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, flags)
    except (OSError, ValueError):
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            return None
        if stat.S_IMODE(info.st_mode) != 0o600:
            return None
        if info.st_size <= 0 or info.st_size > max_bytes:
            return None
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)

    try:
        secret = data.decode("utf-8").strip()
    except UnicodeDecodeError:
        return None
    return secret or None
