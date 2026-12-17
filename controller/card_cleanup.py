"""租约后 GPU 清卡：调用本机 ImageHub 内部释放接口并等待显存达标。

控制器拿到单卡租约后必须确认分配给自己的 GPU 已空闲（``used_mb <=
threshold``）才允许加载模型，不通过调高释放阈值与外部服务共存。
token 只用于 ``X-Node-Token`` 请求头，绝不进入异常文本、日志或状态。
"""

from __future__ import annotations

import asyncio
import ipaddress
import os
import ssl
import stat
import time
from urllib.parse import urlsplit

import httpx

from controller.secure_files import validate_secret_path

CLEANUP_TOKEN_HEADER = "X-Node-Token"
MAX_CA_BYTES = 1024 * 1024


def load_cleanup_ca(ca_file) -> ssl.SSLContext:
    """以受控方式一次性读取 CA 并构建 SSLContext（拒绝符号链接/替换）。"""

    if not isinstance(ca_file, str):
        raise ValueError("CA 文件路径必须是字符串")
    text = ca_file.strip()
    if not text:
        raise ValueError("CA 文件路径不能为空")
    candidate = validate_secret_path(text)
    if candidate is None:
        raise ValueError("CA 文件路径非法")
    try:
        precheck = os.lstat(candidate)
    except OSError:
        raise ValueError("CA 文件不可用") from None
    if not stat.S_ISREG(precheck.st_mode):
        raise ValueError("CA 文件必须是普通文件")
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NOFOLLOW", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(candidate, flags)
    except (OSError, ValueError):
        raise ValueError("CA 文件不可用") from None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("CA 文件必须是普通文件")
        if info.st_uid not in (0, os.geteuid()):
            raise ValueError("CA 文件属主非法")
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise ValueError("CA 文件不得 group/world 可写")
        if info.st_size <= 0 or info.st_size > MAX_CA_BYTES:
            raise ValueError("CA 文件大小非法")
        chunks: list[bytes] = []
        remaining = MAX_CA_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        data = b"".join(chunks)
    except OSError:
        raise ValueError("CA 文件读取失败") from None
    finally:
        os.close(fd)
    if len(data) <= 0 or len(data) > MAX_CA_BYTES:
        raise ValueError("CA 文件大小非法")
    try:
        pem = data.decode("ascii")
    except UnicodeDecodeError:
        raise ValueError("CA 文件内容非法") from None
    try:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.verify_mode = ssl.CERT_REQUIRED
        context.check_hostname = True
        context.load_verify_locations(cadata=pem)
    except (ssl.SSLError, ValueError):
        raise ValueError("CA 文件内容非法") from None
    return context


class CardCleanupError(Exception):
    """清卡失败；``code`` 为脱敏稳定错误码，不含 token/响应体。"""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _is_loopback_host(host: str | None) -> bool:
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def validate_cleanup_url(url) -> str:
    """校验清卡 URL：仅 https 或回环 http；禁止 userinfo/query/fragment。"""

    if not isinstance(url, str):
        raise ValueError("清卡 URL 必须是字符串")
    text = url.strip()
    if not text:
        raise ValueError("清卡 URL 不能为空")
    if any(
        ord(ch) < 0x20
        or ord(ch) == 0x7F
        or ch.isspace()
        or ch == "\\"
        for ch in text
    ):
        raise ValueError("清卡 URL 含非法字符")
    if "?" in text or "#" in text:
        raise ValueError("清卡 URL 不得包含 query/fragment")
    parsed = urlsplit(text)
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise ValueError("清卡 URL 只支持 http/https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("清卡 URL 不得包含 userinfo")
    if parsed.query or parsed.fragment:
        raise ValueError("清卡 URL 不得包含 query/fragment")
    if not parsed.netloc or not parsed.hostname:
        raise ValueError("清卡 URL 缺少主机")
    try:
        parsed.port
    except ValueError as exc:
        raise ValueError("清卡 URL 端口非法") from exc
    if scheme == "http" and not _is_loopback_host(parsed.hostname):
        raise ValueError("清卡 URL 的 http 仅允许回环地址")
    return text


class CardCleaner:
    """单卡 GPU 清理器；``url`` 为空时只校验显存已空闲。"""

    def __init__(
        self,
        url: str,
        token: str | None,
        ca_file: str = "",
        timeout_s: float = 30.0,
        wait_s: float = 30.0,
        poll_interval_s: float = 0.5,
        http_client=None,
        sleep=None,
        clock=None,
    ) -> None:
        if not isinstance(url, str):
            raise ValueError("清卡 URL 必须是字符串")
        text = url.strip()
        if text:
            self._url = validate_cleanup_url(text)
            if not isinstance(token, str) or not token.strip():
                raise ValueError("配置清卡 URL 时必须提供 token")
            self._token: str | None = token.strip()
        else:
            self._url = ""
            self._token = None
        if not isinstance(ca_file, str):
            raise ValueError("ca_file 必须是字符串")
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or timeout_s <= 0
        ):
            raise ValueError("timeout_s 必须大于 0")
        if (
            isinstance(wait_s, bool)
            or not isinstance(wait_s, (int, float))
            or wait_s < 0
        ):
            raise ValueError("wait_s 不得为负数")
        if (
            isinstance(poll_interval_s, bool)
            or not isinstance(poll_interval_s, (int, float))
            or poll_interval_s < 0
        ):
            raise ValueError("poll_interval_s 不得为负数")
        self._ca_file = ca_file.strip()
        self._ssl_context: ssl.SSLContext | None = None
        if self._url and self._ca_file:
            self._ssl_context = load_cleanup_ca(self._ca_file)
        self._timeout_s = float(timeout_s)
        self._wait_s = float(wait_s)
        self._poll_interval_s = float(poll_interval_s)
        self._http_client = http_client
        self._sleep = sleep if sleep is not None else asyncio.sleep
        self._clock = clock if clock is not None else time.monotonic

    async def _read_used(self, gpu: int, agent) -> int:
        try:
            used = await agent.gpu_used_mb(gpu)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 脱敏错误码
            raise CardCleanupError("card_cleanup_failed_gpu") from exc
        if (
            isinstance(used, bool)
            or not isinstance(used, int)
            or used < 0
        ):
            raise CardCleanupError("card_cleanup_failed_gpu")
        return used

    async def _request_cleanup(
        self, timeout_s: float | None = None
    ) -> None:
        request_timeout = (
            self._timeout_s
            if timeout_s is None
            else float(timeout_s)
        )
        headers = {CLEANUP_TOKEN_HEADER: self._token or ""}
        try:
            if self._http_client is not None:
                response = await self._http_client.post(
                    self._url,
                    json={},
                    headers=headers,
                    follow_redirects=False,
                    timeout=request_timeout,
                )
            else:
                async with httpx.AsyncClient(
                    verify=(
                        self._ssl_context
                        if self._ssl_context is not None
                        else True
                    ),
                    follow_redirects=False,
                    timeout=request_timeout,
                    trust_env=False,
                ) as client:
                    response = await client.post(
                        self._url,
                        json={},
                        headers=headers,
                        timeout=request_timeout,
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 网络错误脱敏
            raise CardCleanupError("card_cleanup_failed") from exc
        status = getattr(response, "status_code", None)
        if (
            isinstance(status, bool)
            or not isinstance(status, int)
        ):
            raise CardCleanupError("card_cleanup_failed")
        if status == 409:
            raise CardCleanupError("card_cleanup_busy")
        if 200 <= status < 300:
            return
        raise CardCleanupError(f"card_cleanup_failed_http_{status}")

    async def _wait_until_free(
        self,
        gpu: int,
        agent,
        threshold: int,
        deadline: float,
    ) -> None:
        while True:
            used = await self._read_used(gpu, agent)
            now = float(self._clock())
            if used <= threshold:
                if now <= deadline:
                    return
                raise CardCleanupError("card_cleanup_timeout")
            if now >= deadline:
                raise CardCleanupError("card_cleanup_timeout")
            remaining = deadline - now
            await self._sleep(min(self._poll_interval_s, remaining))

    async def prepare(
        self,
        gpu: int,
        agent,
        threshold: int,
        *,
        wait_s: float | None = None,
        max_wait_s: float | None = None,
    ) -> None:
        """确认 GPU 已空闲，必要时触发清理并轮询至阈值内。

        ``wait_s``/``max_wait_s`` 可进一步收紧本次等待上限（不超过构造时的
        ``wait_s``），调用方用于把清卡等待限制在租约剩余有效期内。
        """

        effective_wait = self._wait_s
        for value in (wait_s, max_wait_s):
            if value is None:
                continue
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or value < 0
            ):
                raise ValueError("wait_s/max_wait_s 不得为负数")
            effective_wait = min(effective_wait, float(value))
        started = float(self._clock())
        deadline = started + effective_wait
        used = await self._read_used(gpu, agent)
        if used <= threshold:
            return
        if not self._url:
            raise CardCleanupError("card_occupied_no_cleaner")
        remaining = deadline - float(self._clock())
        if remaining <= 0:
            raise CardCleanupError("card_cleanup_timeout")
        request_timeout = min(self._timeout_s, remaining)
        await self._request_cleanup(request_timeout)
        await self._wait_until_free(
            gpu, agent, threshold, deadline
        )
