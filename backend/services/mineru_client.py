"""MinerU 客户端 — 异步三步 + 队列保障 + 全量保留结果

流程：保障队列 running（仅旧本地服务有 /api/queue/status）
      → 提交 upload_with_progress → 轮询 /api/task/{id}
      → 下载 /api/download_zip?object_id=<zip 对象> → 流式落盘校验后解压到 result_path

Aster 50 新入口 `https://192.168.0.50:8443/ocr/mineru` 需要 `X-Api-Key`：
仅当目标为 HTTPS 且 origin 命中 `OCR_API_ALLOWED_ORIGINS` 白名单时附带，
并禁用重定向避免密钥外发；本地/旧部署无 key 时保持匿名请求兼容。

MinerU 返回 ZIP（含 md / layout.pdf / origin.pdf / content_list.json / images/），
全部保留到任务结果目录，markdown 文本从 ZIP 内 *.md 读取用于前端展示。
"""

import asyncio
import logging
import os
import tempfile
import zipfile
from urllib.parse import quote, urljoin, urlsplit

import aiohttp

from backend.config import get_settings
from backend.utils.pa_auth import pa_auth_headers, redact_secret

logger = logging.getLogger(__name__)

_DOWNLOAD_TIMEOUT = 600
_DOWNLOAD_CHUNK = 64 * 1024


def _auth_headers(url: str, settings) -> dict:
    """按最终目标 URL 生成 MinerU 鉴权头（HTTPS + origin 白名单才附带）。"""
    return pa_auth_headers(url, settings, key_attr="mineru_api_key")


def _redact(text, settings) -> str:
    return redact_secret(text, getattr(settings, "mineru_api_key", ""))


async def _ensure_queue_running(
    client: aiohttp.ClientSession, base: str, headers: dict = None, settings=None,
):
    """确保 MinerU 队列处于 running（默认可能 idle，提交后不处理）。

    50 新入口未注册 `/api/queue/status`（404 unknown_ocr_route）：非 200 直接返回，
    不再尝试 POST `/api/queue/start`；仅当 200 且 queue_status != "running" 时启动。
    异常只记录 warning，不影响任务提交。
    """
    settings = settings or get_settings()
    headers = headers or {}
    try:
        async with client.get(
            f"{base}/api/queue/status",
            timeout=aiohttp.ClientTimeout(total=10),
            headers=headers,
            allow_redirects=False,
        ) as r:
            if r.status != 200:
                return
            data = await r.json()
        queue_status = data.get("queue_status") if isinstance(data, dict) else None
        if (
            isinstance(queue_status, str)
            and queue_status
            and queue_status != "running"
        ):
            async with client.post(
                f"{base}/api/queue/start",
                timeout=aiohttp.ClientTimeout(total=10),
                headers=headers,
                allow_redirects=False,
            ) as r:
                logger.info("MinerU 队列启动请求已发送: status=%s", r.status)
    except Exception as e:
        logger.warning("MinerU 队列状态检查失败: %s", _redact(e, settings))


async def _poll_task(
    client: aiohttp.ClientSession, base: str, task_id: str, timeout: int,
    on_progress=None, headers: dict = None, settings=None,
) -> dict:
    """轮询任务状态直到 completed/failed，返回任务数据。on_progress(0-100) 进度回调"""
    settings = settings or get_settings()
    headers = headers or {}
    interval = settings.mineru_poll_interval
    query_timeout = aiohttp.ClientTimeout(total=settings.mineru_query_timeout)
    deadline = asyncio.get_event_loop().time() + timeout
    last_progress = -1
    not_found_count = 0  # 连续 404 计数：任务号不存在是永久性错误（服务端重启丢任务）
    poll_url = f"{base}/api/task/{quote(str(task_id), safe='')}"
    while asyncio.get_event_loop().time() < deadline:
        try:
            async with client.get(
                poll_url,
                timeout=query_timeout,
                headers=headers,
                allow_redirects=False,
            ) as r:
                if r.status == 404:
                    not_found_count += 1
                    if not_found_count >= 10:
                        raise Exception("MinerU 服务端任务丢失（服务可能已重启，任务记录不存在）")
                    logger.warning("MinerU 轮询 404（第 %s 次）: %s", not_found_count, task_id)
                    await asyncio.sleep(interval)
                    continue
                not_found_count = 0
                if r.status != 200:
                    logger.warning("MinerU 轮询非200: %s", r.status)
                    await asyncio.sleep(interval)
                    continue
                data = await r.json()
            status = data.get("status")
            progress = data.get("progress", 0)
            if progress != last_progress:
                logger.info("MinerU 任务 %s: %s %s%%", task_id, status, progress)
                last_progress = progress
                if on_progress:
                    try:
                        await on_progress(progress)
                    except Exception as e:
                        logger.warning("MinerU 进度回调异常: %s", _redact(e, settings))
            if status == "completed":
                return data
            if status == "failed":
                msg = data.get("error_message") or data.get("message")
                raise Exception(f"MinerU 任务失败: {_redact(msg or '', settings)}")
        except Exception as e:
            if "MinerU 任务失败" in str(e) or "任务丢失" in str(e):
                raise
            logger.warning("MinerU 轮询异常: %s", _redact(e, settings))
        await asyncio.sleep(interval)
    raise Exception(f"MinerU 轮询超时 ({timeout}s)")


def _extract_first_id(submit: dict, *fields: str) -> str | None:
    for field in fields:
        value = submit.get(field)
        if isinstance(value, list) and value:
            first = str(value[0]).strip() if value[0] is not None else ""
            if first:
                return first
    return None


def _same_origin(url_a, url_b) -> bool:
    try:
        a, b = urlsplit(url_a), urlsplit(url_b)
        if a.scheme.lower() != b.scheme.lower():
            return False
        if (a.hostname or "").lower() != (b.hostname or "").lower():
            return False
        scheme = a.scheme.lower()
        default_port = 443 if scheme == "https" else 80 if scheme == "http" else None
        port_a = a.port if a.port is not None else default_port
        port_b = b.port if b.port is not None else default_port
        return port_a == port_b
    except ValueError:
        return False


def _resolve_safe_zip_url(base: str, raw) -> str | None:
    """解析 zip_urls[0]：仅允许相对路径或与配置 base 同源的绝对 URL。"""
    if not isinstance(raw, str):
        return None
    raw = raw.strip()
    if not raw:
        return None
    base_parts = urlsplit(base)
    if base_parts.scheme.lower() not in ("http", "https") or not base_parts.netloc:
        return None
    try:
        parts = urlsplit(raw)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        if parts.scheme.lower() not in ("http", "https"):
            return None
        return raw if _same_origin(raw, base) else None
    if raw.startswith("//"):
        return None
    try:
        joined = urljoin(base + "/", raw)
    except ValueError:
        return None
    return joined if _same_origin(joined, base) else None


def _pick_zip_target(base: str, submit: dict, task_id: str) -> dict:
    """确定 ZIP 下载目标：zip_ids 优先 object_id；zip_urls 同源解析；否则旧 task_id。"""
    zip_id = _extract_first_id(submit, "zip_ids")
    if zip_id:
        return {
            "url": f"{base}/api/download_zip",
            "params": {"object_id": zip_id},
        }
    zip_urls = submit.get("zip_urls")
    if isinstance(zip_urls, list) and zip_urls:
        resolved = _resolve_safe_zip_url(base, zip_urls[0])
        if resolved:
            return {"url": resolved, "params": None}
    return {
        "url": f"{base}/api/download_zip",
        "params": {"task_id": task_id},
    }


async def _download_zip_to_temp(
    client: aiohttp.ClientSession, base: str, submit: dict, task_id: str,
    result_dir: str, settings,
) -> str:
    """流式下载 ZIP 到 result_dir 同父目录的临时文件，返回临时文件路径。"""
    target = _pick_zip_target(base, submit, task_id)
    url = target["url"]
    kwargs = {
        "timeout": aiohttp.ClientTimeout(total=_DOWNLOAD_TIMEOUT),
        "headers": _auth_headers(url, settings),
        "allow_redirects": False,
    }
    if target["params"] is not None:
        kwargs["params"] = target["params"]

    parent_dir = os.path.dirname(os.path.abspath(result_dir))
    os.makedirs(parent_dir, exist_ok=True)
    os.makedirs(result_dir, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        prefix="mineru_", suffix=".zip.part", dir=parent_dir,
    )
    os.close(fd)
    total = 0
    try:
        async with client.get(url, **kwargs) as resp:
            if resp.status != 200:
                raise Exception(f"MinerU 下载失败 {resp.status}")
            with open(tmp_path, "wb") as f:
                async for chunk in resp.content.iter_chunked(_DOWNLOAD_CHUNK):
                    if chunk:
                        f.write(chunk)
                        total += len(chunk)
        if total == 0:
            raise Exception("MinerU 下载结果为空")
        return tmp_path
    except Exception:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise


def _extract_zip_safely(zip_path: str, result_dir: str) -> None:
    """校验 ZIP 完整性并拒绝 zip slip（成员路径必须落在 result_dir 内）。"""
    result_real = os.path.realpath(result_dir)
    os.makedirs(result_real, exist_ok=True)
    try:
        with zipfile.ZipFile(zip_path) as zf:
            infos = zf.infolist()
            if not infos:
                raise Exception("MinerU 下载结果 ZIP 为空")
            bad = zf.testzip()
            if bad is not None:
                raise Exception("MinerU 下载结果 ZIP 校验失败")
            for info in infos:
                name = info.filename
                if not name:
                    continue
                normalized = name.replace("\\", "/")
                if os.path.isabs(normalized) or normalized.startswith("/"):
                    raise Exception("MinerU ZIP 包含非法成员路径")
                target = os.path.realpath(os.path.join(result_real, normalized))
                if target != result_real and not target.startswith(result_real + os.sep):
                    raise Exception("MinerU ZIP 包含非法成员路径")
            zf.extractall(result_real)
    except zipfile.BadZipFile as exc:
        raise Exception("MinerU 下载结果不是有效的 ZIP") from exc


async def process_mineru(file_path: str, result_dir: str, on_progress=None) -> dict:
    """提交文件到 MinerU，处理完成后下载 ZIP 解压全保留。

    Args:
        on_progress: 可选异步回调，接收 MinerU 原生进度 (0-100)

    Returns:
        {"markdown": str, "pages": int, "structured": [], "images": {}}
    """
    settings = get_settings()
    base = settings.mineru_service_url.rstrip("/")
    filename = os.path.basename(file_path)

    async with aiohttp.ClientSession() as client:
        # 1. 队列保障（50 新入口无 queue/status，返回 404 时静默跳过）
        status_url = f"{base}/api/queue/status"
        await _ensure_queue_running(
            client, base, headers=_auth_headers(status_url, settings),
            settings=settings,
        )

        # 2. 提交（流式 multipart）
        upload_url = f"{base}/api/upload_with_progress"
        with open(file_path, "rb") as f:
            data = aiohttp.FormData()
            data.add_field("files", f, filename=filename)
            async with client.post(
                upload_url,
                data=data,
                timeout=aiohttp.ClientTimeout(total=settings.mineru_upload_timeout),
                headers=_auth_headers(upload_url, settings),
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    # 不回显响应正文，避免泄漏密钥/服务端敏感内容
                    raise Exception(f"MinerU 提交失败 {resp.status}")
                submit = await resp.json()
        if not isinstance(submit, dict):
            raise Exception("MinerU 提交响应格式异常")
        # 中心模式返回全局对象 ID（obj_...）：object_ids 优先，兼容旧 task_ids
        task_id = _extract_first_id(submit, "object_ids", "task_ids")
        if not task_id:
            raise Exception("MinerU 未返回任务 ID")
        logger.info("MinerU 任务已提交: %s (%s)", task_id, filename)

        # 3. 轮询（兼容全局 obj id 作为 path 参数）
        task_url = f"{base}/api/task/{quote(task_id, safe='')}"
        await _poll_task(
            client, base, task_id, timeout=settings.mineru_poll_timeout,
            on_progress=on_progress,
            headers=_auth_headers(task_url, settings),
            settings=settings,
        )

        # 4. 下载 ZIP（流式临时文件）+ 校验 + 安全解压
        tmp_path = None
        try:
            tmp_path = await _download_zip_to_temp(
                client, base, submit, task_id, result_dir, settings,
            )
            _extract_zip_safely(tmp_path, result_dir)
        finally:
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass

    # 5. 找 markdown 文件（ZIP 内 <产物>/vlm/*.md）
    md_text = ""
    pages = 1
    for root, dirs, files in os.walk(result_dir):
        for f in files:
            if f.lower().endswith(".md"):
                with open(os.path.join(root, f), "r", encoding="utf-8") as mf:
                    md_text = mf.read()
                break
        if md_text:
            break

    logger.info("MinerU 完成: %s字符, 结果目录 %s", len(md_text), result_dir)
    return {
        "markdown": md_text,
        "pages": pages,
        "structured": [],
        "images": {},
    }
