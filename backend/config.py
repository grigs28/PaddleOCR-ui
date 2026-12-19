from pydantic_settings import BaseSettings
from functools import lru_cache

class Settings(BaseSettings):
    # 数据库配置
    db_host: str = "localhost"
    db_port: int = 5432
    db_user: str = "postgres"
    db_password: str = "changeme"
    db_name: str = "paddleocr_ui"

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.db_user}:{self.db_password}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}"
        )

    # OCR 服务配置 (PaddleOCR-VL 产线服务)
    ocr_service_url: str = "http://localhost:5564"
    # Aster 50 网关鉴权（/paddleocr/* 需要 SSO 会话或 Aster API Key）；仅后端内部使用，不暴露给前端
    ocr_api_key: str = ""
    # 允许携带 ocr_api_key 的 HTTPS origin 白名单（逗号分隔）；仅 .env/env 生效，不加入管理面板
    ocr_api_allowed_origins: str = "https://192.168.0.50:8443"
    # PaddleOCR-VL 引擎版本标识（/api/version 展示；升级时只改这里）
    ocr_vl_version: str = "PaddleOCR-VL-1.8-0.9B"
    # OCR 请求重试（网关等租约/加载时返回 503/504）
    ocr_retry_attempts: int = 3       # 总尝试次数（含首次）
    ocr_retry_backoff: int = 5        # 指数退避基数（秒）
    ocr_retry_max_total: int = 600    # 整个请求（含重试/退避）的额外预算上限（秒）
    # PDF 页数与超时上限（防止异常页数把超时放大到不可控）
    ocr_pdf_max_pages: int = 2000
    ocr_pdf_max_timeout: int = 10800  # 绝对上限 3 小时

    # ACAD DWG 转 PDF 服务配置
    acad_service_url: str = "http://192.168.0.5:5557"
    acad_service_apikey: str = ""

    # PP-OCRv6 服务（零幻觉文字识别，0.71:5561）
    ppocrv6_service_url: str = "http://192.168.0.71:5561"
    # PP-OCRv6 全局启用：新安装默认关闭；关闭只禁止新任务，不中断在途/历史
    ppocrv6_enabled: bool = False
    # MinerU 服务（VLM 文档解析，0.71:5555；50 新入口为 https://192.168.0.50:8443/ocr/mineru）
    mineru_service_url: str = "http://192.168.0.71:5555"
    # Aster 50 MinerU 入口 API Key（仅后端使用；仅对 HTTPS 白名单 origin 附带，不暴露到前端）
    mineru_api_key: str = ""
    mineru_upload_timeout: int = 600   # 提交文件超时（秒），大文件上传较慢
    mineru_poll_timeout: int = 1800    # 轮询任务状态超时（秒）
    mineru_poll_interval: int = 3      # 轮询间隔（秒）
    mineru_query_timeout: int = 15     # 单次查询请求超时（秒）

    # OOS 统一登录配置
    yz_login_url: str = "http://localhost:5551"
    callback_url: str = "http://localhost:5553/auth/callback"

    # 应用配置
    app_host: str = "0.0.0.0"
    app_port: int = 5553
    secret_key: str = "change-this-in-production"
    session_cookie_name: str = "paddleocr_session"
    session_expire_hours: int = 24
    admin_usernames: str = "admin,grigs"  # 超级管理员用户名，逗号分隔

    # 文件配置
    upload_dir: str = "data/uploads"
    result_dir: str = "data/results"
    temp_dir: str = "data/temp"
    max_file_size_mb: int = 1024
    chunk_size: int = 4 * 1024 * 1024  # 分片大小 4MB
    allowed_file_types: str = "pdf,jpg,jpeg,png,bmp,tiff,tif,webp,docx,xlsx"

    # 任务引擎配置
    max_concurrency: int = 4
    # API 任务（priority=1）完成后自动清理延迟秒数；0 表示不自动清理（保留原文件/结果/DB 记录）
    api_task_retention_seconds: int = 30
    # 图片和 PDF 分开队列
    image_semaphore_size: int = 4
    pdf_semaphore_size: int = 2
    acad_concurrency: int = 12
    acad_task_timeout: int = 3600     # ACAD 轮询超时兜底（秒），服务端自行管理转换超时

    # OCR 超时配置
    ocr_image_timeout: int = 300       # 单张图片 OCR 超时（秒）
    ocr_pdf_page_timeout: int = 30     # PDF 每页 OCR 超时（秒）
    libreoffice_timeout: int = 3600    # LibreOffice 转换超时（秒）
    ocr_health_timeout: int = 10       # OCR 健康检查超时（秒）

    # OCR VLM 参数（影响识别精度，尤其是密集表格）
    ocr_vlm_max_pixels: int = 2048 * 28 * 28          # 全局最大像素（默认 1536×1536 太小）
    ocr_vlm_table_max_pixels: int = 4096 * 28 * 28    # 表格区域最大像素（关键！）
    ocr_vlm_max_new_tokens: int = 8192                 # VLM 最大输出 token
    # 高精度模式（CAD 图纸 / 密集小字表格）：提高 VLM 输入分辨率，耗时 +50%
    ocr_vlm_max_pixels_high: int = 12700 * 28 * 28         # ~10MP（小字可读阈值）
    ocr_vlm_table_max_pixels_high: int = 25400 * 28 * 28   # ~20MP（表格区域）

    # 非图片型 PDF 直转 DOCX（exactdoc，refine 3 保留原版式/图片/页眉页脚）
    pdf_docx_direct_enabled: bool = True
    pdf_docx_refine_rounds: int = 3      # 0=快速；3=默认精修，页数最接近原文
    pdf_docx_max_pages: int = 500        # 0=不限制；超过则回退 OCR→MD→DOCX
    pdf_docx_timeout: int = 1800         # 单次转换超时（秒）

    # Office 文档直转（DOCX→Markdown / DOC→DOCX）超时
    office_markdown_timeout: int = 300
    # Office 原文件预览缓存（DOC/DOCX→PDF）独立超时，避免沿用 3600 秒
    office_preview_timeout: int = 180

    # 日志配置
    log_file: str = "data/logs/app.log"

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
    }

@lru_cache()
def get_settings() -> Settings:
    return Settings()
