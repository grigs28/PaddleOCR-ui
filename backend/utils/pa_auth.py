"""PaddleOCR 服务（Aster 50 网关）API Key 鉴权辅助。

安全约束：
- 仅对 HTTPS 目标携带 X-Api-Key（HTTP 明文绝不发送凭据）。
- 仅当目标 URL 的 origin（scheme://host[:port]）严格匹配
  ``OCR_API_ALLOWED_ORIGINS`` 白名单（仅 .env/env 配置，不暴露管理面板）时才附带。
- 其余目标（非白名单 HTTPS / HTTP）保持无鉴权请求，兼容本地/旧部署。
"""

from urllib.parse import urlsplit


def origin_of(url: str) -> str | None:
    """返回 HTTPS URL 的规范化 origin；非 HTTPS 或非法 URL 返回 None。"""
    try:
        parts = urlsplit(url)
        scheme = parts.scheme.lower()
        if scheme != "https" or not parts.hostname:
            return None
        host = parts.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = parts.port
        if port is None or port == 443:
            return f"https://{host}"
        return f"https://{host}:{port}"
    except (ValueError, TypeError):
        return None


def allowed_origins(settings) -> set[str]:
    """解析允许列表配置（逗号分隔 HTTPS origin）；非 HTTPS 条目被忽略。"""
    raw = str(getattr(settings, "ocr_api_allowed_origins", "") or "")
    result: set[str] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        origin = origin_of(item)
        if origin:
            result.add(origin)
    return result


def pa_auth_headers(url: str, settings, key_attr: str = "ocr_api_key") -> dict:
    """按最终目标 URL 生成鉴权头；不在 HTTPS 白名单内时返回空字典。

    ``key_attr`` 可选择使用的密钥字段（OCR/v6 默认 ``ocr_api_key``，
    MinerU 用 ``mineru_api_key``），二者共用同一 origin 白名单。
    """
    key = str(getattr(settings, key_attr, "") or "").strip()
    if not key:
        return {}
    origin = origin_of(url)
    if not origin or origin not in allowed_origins(settings):
        return {}
    return {"X-Api-Key": key}


def redact_secret(text: str, *secrets: str) -> str:
    """错误/日志脱敏：把已知密钥替换为 ***，防止服务端回显或异常携带。"""
    out = str(text)
    for secret in secrets:
        s = str(secret or "").strip()
        if s:
            out = out.replace(s, "***")
    return out
