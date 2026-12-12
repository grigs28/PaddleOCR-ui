"""识别引擎公共校验。

``validate_engine`` 必须在任何上传文件落盘之前调用：禁用引擎返回稳定
409，非法引擎返回 400，绝不静默降级为 MinerU。开关只影响新任务，
任务引擎与 v6 客户端不读取该开关，因此在途/历史任务语义不变。
"""

from fastapi import HTTPException

from backend.config import get_settings

SUPPORTED_ENGINES = ("mineru", "vl16", "vl18", "ppocrv6")
DEFAULT_ENGINE = "mineru"
PPOCRV6 = "ppocrv6"

INVALID_ENGINE_DETAIL = "不支持的识别引擎"
PPOCRV6_DISABLED_DETAIL = "PP-OCRv6 当前未启用，请联系管理员启用或选择其他引擎"


def validate_engine(engine: str | None) -> str:
    """归一化并校验引擎；禁用 v6 返回 409，未知引擎返回 400。"""
    normalized = (engine or "").strip().lower()
    if not normalized:
        # 保持旧客户端不传 engine 时的默认行为
        return DEFAULT_ENGINE
    if normalized not in SUPPORTED_ENGINES:
        raise HTTPException(
            status_code=400,
            detail=f"{INVALID_ENGINE_DETAIL}: {normalized[:50]}",
        )
    if normalized == PPOCRV6 and not get_settings().ppocrv6_enabled:
        raise HTTPException(status_code=409, detail=PPOCRV6_DISABLED_DETAIL)
    return normalized
