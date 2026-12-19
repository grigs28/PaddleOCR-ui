import base64
import os
import re
import aiohttp
import asyncio
import logging
from backend.config import get_settings
from backend.utils.pa_auth import pa_auth_headers

logger = logging.getLogger(__name__)


class OCRClient:
    """PaddleOCR-VL 产线服务客户端（1.8 / PaddleX Serving，兼容 HPS `/layout-parsing`）"""

    @property
    def base_url(self) -> str:
        # 每次读取 settings：管理面板改地址后无需重建单例；去尾斜杠避免拼接出 //
        return get_settings().ocr_service_url.rstrip("/")

    @staticmethod
    def _auth_headers(url: str, settings=None) -> dict:
        """PaddleOCR 服务鉴权头：仅当目标是白名单内 HTTPS origin 时附带 X-Api-Key。"""
        return pa_auth_headers(url, settings or get_settings())

    @property
    def _b64_chunk(self) -> int:
        # base64 分片读取大小：必须是 3 的倍数，保证编码拼接无 padding
        return (get_settings().chunk_size // 3) * 3

    def _encode_file_b64(self, file_path: str) -> str:
        """分片读取文件并 base64 编码，避免一次性加载到内存"""
        parts = []
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(self._b64_chunk)
                if not chunk:
                    break
                parts.append(base64.b64encode(chunk).decode())
        return "".join(parts)

    async def _call_layout_parsing(
        self, file_b64: str, file_type: int, timeout: int = 600,
        skip_image: bool = False, high_precision: bool = False,
    ) -> dict:
        """
        调用 HPS /layout-parsing 接口

        Args:
            file_b64: base64 编码的文件内容
            file_type: 0=PDF, 1=图片
            timeout: 请求超时秒数
            skip_image: 是否跳过图片区域（CAD 图纸建议开启）
            high_precision: 高精度模式（CAD 图纸/密集小字表格），maxPixels 提升至 ~10MP
        """
        settings = get_settings()
        if high_precision:
            max_pixels = settings.ocr_vlm_max_pixels_high
            table_max_pixels = settings.ocr_vlm_table_max_pixels_high
        else:
            max_pixels = settings.ocr_vlm_max_pixels
            table_max_pixels = settings.ocr_vlm_table_max_pixels
        payload = {
            "file": file_b64,
            "fileType": file_type,
            "useLayoutDetection": True,
            "restructurePages": True,
            "mergeTables": True,
            "relevelTitles": True,
            "maxPixels": max_pixels,
            "maxNewTokens": settings.ocr_vlm_max_new_tokens,
            "vlmExtraArgs": {
                "table_max_pixels": table_max_pixels,
            },
        }
        if skip_image:
            # HPS 专用字段；PaddleOCR 1.8 官方 /layout-parsing 不识别（当前无调用方）
            payload["skipImage"] = True
        return await self._post_json_with_retry(
            f"{self.base_url}/layout-parsing",
            payload,
            timeout=timeout,
            service_label="OCR",
        )

    async def _post_json_with_retry(
        self, url: str, payload: dict, timeout: int, service_label: str,
    ) -> dict:
        """POST JSON，503/504 与连接错误复用同一退避重试与总预算。

        VL 与 PP-OCRv6 共用：冷启动期间 5562 返回 503/504 时按
        ``OCR_RETRY_ATTEMPTS`` / ``OCR_RETRY_BACKOFF`` 退避，
        ``OCR_RETRY_MAX_TOTAL`` 限制额外总预算，绝不无限重试。
        """
        settings = get_settings()
        attempts = max(1, settings.ocr_retry_attempts)
        backoff = max(1, settings.ocr_retry_backoff)
        loop = asyncio.get_running_loop()
        # 整个调用（含重试/退避）的绝对截止时间，避免重试把总时长放大
        deadline = loop.time() + timeout + max(0, settings.ocr_retry_max_total)
        for attempt in range(1, attempts + 1):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            attempt_timeout = min(timeout, remaining)
            retry_delay = 0.0
            retry_reason = ""
            try:
                headers = self._auth_headers(url, settings)
                post_kwargs = {
                    "json": payload,
                    "timeout": aiohttp.ClientTimeout(total=attempt_timeout),
                    "allow_redirects": False,
                }
                if headers:
                    post_kwargs["headers"] = headers
                async with aiohttp.ClientSession() as client:
                    async with client.post(url, **post_kwargs) as resp:
                        if resp.status == 200:
                            try:
                                return await resp.json()
                            except aiohttp.ContentTypeError as exc:
                                raise Exception(
                                    f"{service_label} 响应解析失败（非 JSON）: {exc}"
                                ) from exc
                        text = await resp.text()
                        # 503/504：网关等租约、加载引擎或暂不可达 → 退避重试
                        if resp.status in (503, 504) and attempt < attempts:
                            retry_delay = min(
                                backoff * (2 ** (attempt - 1)),
                                max(0, deadline - loop.time()),
                            )
                            retry_reason = f"返回 {resp.status}: {text[:200]}"
                        else:
                            raise Exception(
                                f"{service_label} 服务返回 {resp.status}: {text[:200]}"
                            )
            except asyncio.TimeoutError:
                # 单次请求超时不重试，避免把长任务放大成多倍
                raise
            except (aiohttp.ClientConnectionError, aiohttp.ClientPayloadError) as exc:
                # 仅连接/传输错误重试；200 但非 JSON 的解析失败不重试
                retry_delay = min(
                    backoff * (2 ** (attempt - 1)),
                    max(0, deadline - loop.time()),
                )
                retry_reason = f"连接失败: {exc}"
                if attempt >= attempts or retry_delay <= 0:
                    raise Exception(
                        f"{service_label} 服务连接失败: {exc}"
                    ) from exc
            # 退避在响应/会话上下文之外执行，避免长时间占用连接
            if retry_delay > 0:
                logger.warning(
                    "%s 服务第 %s/%s 次失败，%ss 后重试: %s",
                    service_label, attempt, attempts, retry_delay, retry_reason,
                )
                await asyncio.sleep(retry_delay)
                continue
            raise Exception(f"{service_label} 服务调用失败（重试预算已用尽）")
        raise Exception(f"{service_label} 服务调用失败（重试预算已用尽）")

    async def recognize_image(self, image_path: str, high_precision: bool = False) -> dict:
        """
        识别单张图片

        Returns:
            {"markdown": "识别文本", "pages": 1, "raw_response": {...}}
        """
        file_b64 = self._encode_file_b64(image_path)
        data = await self._call_layout_parsing(
            file_b64, file_type=1, timeout=get_settings().ocr_image_timeout,
            high_precision=high_precision,
        )
        return self._parse_response(data)

    async def recognize_pdf(self, pdf_path: str, num_pages: int = 0, skip_image: bool = False, high_precision: bool = False) -> dict:
        """
        识别 PDF 文件

        Args:
            pdf_path: PDF 文件路径
            num_pages: 预估页数（用于计算超时）
            skip_image: 是否跳过图片区域（CAD 图纸建议开启）
            high_precision: 高精度模式（CAD 图纸/密集小字表格），maxPixels 提升至 ~10MP

        Returns:
            {"markdown": "识别文本", "pages": N, "raw_response": {...}}
        """
        settings = get_settings()
        file_b64 = self._encode_file_b64(pdf_path)
        # 高精度模式耗时增加，按比例放宽超时；页数与总超时都设绝对上限
        pages = num_pages if num_pages and num_pages > 0 else 50
        pages = min(pages, settings.ocr_pdf_max_pages)
        timeout = max(300, pages * settings.ocr_pdf_page_timeout + 60)
        if high_precision:
            timeout = int(timeout * 1.5)
        timeout = min(timeout, settings.ocr_pdf_max_timeout)
        data = await self._call_layout_parsing(
            file_b64, file_type=0, timeout=timeout, skip_image=skip_image,
            high_precision=high_precision,
        )
        return self._parse_response(data)

    def _parse_response(self, data: dict) -> dict:
        """解析 HPS 响应，提取 markdown、结构化 JSON、图片和页数。

        _raw 字段保留原始 JSON（供 audit/debug/原始下载）。
        """
        error_code = data.get("errorCode", -1)
        if error_code != 0:
            raise Exception(f"OCR 处理失败: {data.get('errorMsg', '未知错误')}")

        result = data.get("result", {})
        layout_results = result.get("layoutParsingResults", [])
        data_info = result.get("dataInfo", {})

        # 提取 markdown 文本 + 图片
        markdown_parts = []
        images = {}  # {filename: base64_data}
        for lr in layout_results:
            md = lr.get("markdown", {})
            text = md.get("text", "")
            page_images = md.get("images", {})
            if page_images and isinstance(page_images, dict):
                for img_path, img_b64 in page_images.items():
                    # img_path 形如 "imgs/img_in_header_image_box_xxx.jpg"
                    fname = os.path.basename(img_path)
                    # 避免重名：加页码前缀
                    images[fname] = img_b64
                    # 在 markdown text 中对应的图片 block 位置插入引用
                    img_ref = f"\n\n![{fname}](images/{fname})\n\n"
                    # 如果 text 中有对应位置标记，替换；否则追加到末尾
                    text += img_ref
            if text:
                markdown_parts.append(text)

        markdown_text = "\n\n".join(markdown_parts)
        num_pages = data_info.get("numPages", len(layout_results))

        # 提取结构化内容（按页按块）
        structured_pages = []
        for page_idx, lr in enumerate(layout_results):
            pruned = lr.get("prunedResult", {})
            blocks = pruned.get("parsing_res_list", [])
            page_blocks = []
            for b in blocks:
                page_blocks.append({
                    "id": b.get("block_id"),
                    "global_id": b.get("global_block_id"),
                    "type": b.get("block_label", "text"),
                    "content": b.get("block_content", ""),
                    "bbox": b.get("block_bbox"),
                    "order": b.get("block_order"),
                })
            structured_pages.append({
                "page": page_idx + 1,
                "width": pruned.get("width"),
                "height": pruned.get("height"),
                "blocks": page_blocks,
            })

        return {
            "markdown": markdown_text,
            "pages": num_pages,
            "structured": structured_pages,
            "images": images,
            "_raw": data,      # HPS /layout-parsing 原始 JSON（供下载/审计）
        }

    async def recognize_ppocrv6(self, file_path: str, is_pdf: bool) -> dict:
        """PP-OCRv6 文字识别（零幻觉，返回文字行；不做表格结构化）

        Args:
            file_path: 文件路径
            is_pdf: True=PDF(fileType=0), False=图片(fileType=1)
        """
        settings = get_settings()
        file_b64 = self._encode_file_b64(file_path)
        payload = {"file": file_b64, "fileType": 0 if is_pdf else 1}
        # 与 VL 共用 503/504 退避重试与总预算，覆盖 5562 冷启动
        data = await self._post_json_with_retry(
            f"{settings.ppocrv6_service_url.rstrip('/')}/ocr",
            payload,
            timeout=900,
            service_label="PP-OCRv6",
        )
        if data.get("errorCode") != 0:
            raise Exception(f"PP-OCRv6 处理失败: {data.get('errorMsg', '未知错误')}")

        result = data.get("result", {})
        ocr_results = result.get("ocrResults", [])
        num_pages = result.get("dataInfo", {}).get("numPages", len(ocr_results))

        # 拼接文字行（PP-OCRv6 不结构化表格，按识别顺序逐行）
        md_parts = []
        for page in ocr_results:
            pr = page.get("prunedResult", {})
            for t in pr.get("rec_texts", []):
                if t and t.strip():
                    md_parts.append(t.strip())
        return {
            "markdown": "\n".join(md_parts),
            "pages": num_pages,
            "structured": [],
            "images": {},
            "_raw": data,       # PaddleX /ocr 原始 JSON（供下载/审计）
            "ocr_raw": [{
                "dt_polys": page.get("prunedResult", {}).get("dt_polys", []),
                "rec_texts": page.get("prunedResult", {}).get("rec_texts", []),
                "rec_scores": page.get("prunedResult", {}).get("rec_scores", []),
                "rec_polys": page.get("prunedResult", {}).get("rec_polys", []),
                "ocrImage": page.get("ocrImage") or page.get("inputImage", ""),
                "width": page.get("prunedResult", {}).get("width") or \
                         data.get("result", {}).get("dataInfo", {}).get("pages", [{}])[0].get("width", 0),
                "height": page.get("prunedResult", {}).get("height") or \
                          data.get("result", {}).get("dataInfo", {}).get("pages", [{}])[0].get("height", 0),
            } for page in ocr_results],
        }
    async def health_check(self) -> bool:
        """检查 OCR 服务健康状态"""
        try:
            settings = get_settings()
            url = f"{self.base_url}/health"
            get_kwargs = {
                "timeout": aiohttp.ClientTimeout(total=settings.ocr_health_timeout),
                "allow_redirects": False,
            }
            headers = self._auth_headers(url, settings)
            if headers:
                get_kwargs["headers"] = headers
            async with aiohttp.ClientSession() as client:
                async with client.get(url, **get_kwargs) as resp:
                    status = getattr(resp, "status", None)
                    if isinstance(status, int) and not (200 <= status < 300):
                        return False
                    data = await resp.json()
                    if not isinstance(data, dict):
                        return False
                    if "errorCode" in data:
                        return data.get("errorCode") == 0
                    # 新网关（Aster /paddleocr/health 等）返回 200 + 健康 JSON，
                    # 无旧 PaddleX errorCode 字段。
                    return True
        except Exception:
            return False


# 单例
ocr_client = OCRClient()
