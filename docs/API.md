# PaddleOCR-UI API 调用文档

> Base URL: `http://192.168.0.8:5553`
>
> 所有接口（除登录/回调外）均需认证，支持两种方式：
> - **Cookie**: 浏览器登录后自动携带 `paddleocr_session`
> - **API Key**: 请求头 `X-API-Key: ak_xxxxx`

---

## 1. 认证

### 1.1 获取 API Key（需浏览器登录）

```
POST /auth/api-keys?name=我的Key
Cookie: paddleocr_session=xxx
```

**响应：**
```json
{
  "api_key": "ak_12faee9159de3d5ed6b006b37bb0def51b1c7971cadb687b981a6b9daba4f1",
  "message": "请妥善保存，此 Key 仅显示一次"
}
```

### 1.2 查看 API Key 列表

```
GET /auth/api-keys
Cookie: paddleocr_session=xxx
```

### 1.3 吊销 API Key

```
DELETE /auth/api-keys/{key_id}
Cookie: paddleocr_session=xxx
```

### 1.4 查看当前用户信息

```
GET /auth/me
```

**响应：**
```json
{
  "user_id": 2,
  "username": "grigs",
  "display_name": "屈秦晖",
  "is_admin": 1
}
```

---

## 2. OCR 任务

### 2.1 提交 OCR 任务

```
POST /api/v1/tasks
Content-Type: multipart/form-data
X-API-Key: ak_xxxxx
```

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `file` | File | 是 | 待识别文件 |
| `task_type` | string | 否 | 任务类型，固定 `ocr` |
| `output_formats` | string | 否 | JSON 数组，输出格式。默认 `["markdown"]` |
| `engine` | string | 否 | OCR 引擎。`mineru`（MinerU，默认）/ `vl16`（PaddleOCR-VL-1.8，别名 `vl18`）/ `ppocrv6`（PP-OCRv6）。不传或为空时默认 `mineru`，**向下兼容**——前版本调用的任务将继续正常处理。未知引擎返回 400，**不会静默降级**；`ppocrv6` 还需管理员在全局启用（禁用时返回 409） |
| `high_precision` | string | 否 | 高精度模式，默认 `"true"`（10MP VLM 分辨率）。仅 `vl16`/`vl18` 引擎生效，`ppocrv6`/`mineru` 忽略此参数 |
| `merge_pdf` | string | 否 | DWG→PDF 多页合并，默认 `"false"` |
| `force_ocr` | string | 否 | 强制 OCR，默认 `"false"`。仅 `"true"`（大小写不敏感）生效；跳过本项目 exactdoc 原生文本直转，详见 2.1.2 |

**支持的文件类型：** pdf, jpg, jpeg, png, bmp, tiff, tif, webp, doc, docx, odt, rtf, xls, xlsx, ods, csv, ppt, pptx, odp, txt, html, htm, dwg, dxf

**支持的输出格式：** markdown, json, txt, docx, dwg

| 格式 | 说明 | 支持引擎 |
|------|------|---------|
| `markdown` | **所有引擎都支持**，默认值。vl16 返回结构化 MD（含表格/标题）；ppocrv6 返回纯文字行；mineru 返回 ZIP 内提取的 MD |
| `json` | JSON 输出（各引擎结构不同：vl16 含 `structured_pages` 坐标；ppocrv6 含 `rec_texts`/`rec_scores`；mineru 含 `pages`/`markdown`） |
| `txt` | 纯文本（`ExportService.md_to_txt` 去除 Markdown 标记后输出） |
| `docx` | DOCX 格式。非图片型 PDF 且默认设置下可走 exactdoc 直转以保留原版式；强制 OCR、图片型 PDF 或 exactdoc 不可用/失败时，由 `ExportService.md_to_docx` 基于本次 Markdown 生成 |
| `dwg` | 仅对 **PDF 源文件** 生效，走 CAD 转换（`convert_pdf_to_dwg`），与文字格式互斥。**仅 vl16/vl18 引擎支持** |

**文件大小限制：** 1GB

**请求示例：**

```bash
# VL-1.8 引擎（需显式指定；高精度开启）
curl -X POST \
  -H "X-API-Key: ak_xxxxx" \
  -F "file=@/path/to/document.pdf" \
  -F "engine=vl16" \
  -F 'output_formats=["markdown","json"]' \
  http://192.168.0.8:5553/api/v1/tasks

# 默认引擎（MinerU，不传 engine 时）

# 指定 PP-OCRv6 引擎（零幻觉文字识别）
curl -X POST \
  -H "X-API-Key: ak_xxxxx" \
  -F "file=@/path/to/document.pdf" \
  -F "engine=ppocrv6" \
  -F 'output_formats=["markdown"]' \
  http://192.168.0.8:5553/api/v1/tasks

# 指定 MinerU 引擎（VLM 文档解析）
curl -X POST \
  -H "X-API-Key: ak_xxxxx" \
  -F "file=@/path/to/document.pdf" \
  -F "engine=mineru" \
  -F 'output_formats=["markdown"]' \
  http://192.168.0.8:5553/api/v1/tasks

# 关闭高精度（只对 vl16/vl18 引擎有效）
curl -X POST \
  -H "X-API-Key: ak_xxxxx" \
  -F "file=@/path/to/document.pdf" \
  -F "high_precision=false" \
  -F 'output_formats=["markdown"]' \
  http://192.168.0.8:5553/api/v1/tasks

**Python 示例：**

```python
import requests

url = "http://192.168.0.8:5553/api/v1/tasks"
headers = {"X-API-Key": "ak_xxxxx"}

# VL-1.8 引擎（需显式指定）
with open("document.pdf", "rb") as f:
    resp = requests.post(url, headers=headers, files={
        "file": f,
    }, data={
        "engine": "vl16",
        "task_type": "ocr",
        "output_formats": '["markdown", "json"]',
    })
    print(resp.json())

# PP-OCRv6（零幻觉）
with open("contract.pdf", "rb") as f:
    resp = requests.post(url, headers=headers, files={"file": f}, data={
        "engine": "ppocrv6",
        "output_formats": '["markdown"]',
    })
    print(resp.json())

# MinerU（全量保留）
with open("report.pdf", "rb") as f:
    resp = requests.post(url, headers=headers, files={"file": f}, data={
        "engine": "mineru",
        "output_formats": '["markdown"]',
    })
    print(resp.json())
```

**响应：**
```json
{
  "task_id": 27,
  "message": "任务已提交"
}
```

### 2.1.1 引擎选择

`engine` 参数可选，不传时默认 `mineru`（向下兼容，前版本调用无此参数时也会用 MinerU）。三引擎对比：

| 引擎 | engine 值 | 定位 | 特点 |
|------|-----------|------|------|
| MinerU | `mineru`（默认） | VLM 文档解析 | ZIP 全量保留（md + layout.pdf + origin.pdf + json + images） |
| PaddleOCR-VL-1.8 | `vl16`（别名 `vl18`） | VLM 文档解析 | 结构化 Markdown/JSON（表格、标题、公式），可能有幻觉，受 `high_precision` 影响 |
| PP-OCRv6 | `ppocrv6` | 零幻觉文字识别 | 纯文字行 + 坐标，置信度 0.99+，不结构化表格，`high_precision` 无影响 |

**选择建议**：
- 全量保留（含 layout.pdf 对照）→ `mineru`（默认，结果 ZIP 全量保留）
- CAD 图纸评分表 / 设计说明 → `vl16`（需要表格结构化）
- 合规核查 / 精确文字匹配（"阳角"不能错成"阻尼角"）→ `ppocrv6`（零幻觉）

### 2.1.2 强制 OCR（`force_ocr`）

`force_ocr` 默认 `"false"`，只有 `"true"`（大小写不敏感）才开启；旧调用不传该字段时行为完全不变。它**只影响本项目的 exactdoc 原生文本直转**，不改变发给外部 OCR 服务的请求协议或请求体（`ocr_client.py` / `mineru_client.py` 未改动）。

开启后具体命中三处本项目内部路径：

| 场景 | `force_ocr=false`（默认） | `force_ocr=true` |
|------|---------------------------|------------------|
| 有文本层 PDF、`output_formats` 集合恰为 `{"docx"}`（重复的 `docx` 视为同一格式） | 前置 `_process_pdf_docx` 用 exactdoc 直转，不调用 OCR。exactdoc 不可用/失败/超时/超过 `PDF_DOCX_MAX_PAGES` 时返回 False，任务继续走所选引擎 OCR，并再次尝试后置 DOCX 生成；若 exactdoc 仍不可用则回退 Markdown→DOCX，任务不失败 | 跳过前置直转，调用所选引擎，再由本次引擎 Markdown 生成 DOCX |
| VL 流程后置生成 `result.docx`（源文件为 PDF 且直转已开启） | 优先 exactdoc，失败/超限/图片型 PDF 回退 Markdown→DOCX | 固定 `ExportService.md_to_docx`，由本次引擎结果生成 |
| MinerU / PP-OCRv6 流程后置生成 `result.docx`（源文件为 PDF 且直转已开启） | 同上，优先 exactdoc | 固定由本次引擎 Markdown 生成 |

> 后置路径的 exactdoc 仅在源文件本身是 PDF 时启用；Office/CAD 源文件转换出的 PDF 本来就走 Markdown→DOCX。前置与后置 exactdoc 还受全局配置 `PDF_DOCX_DIRECT_ENABLED` 总开关控制，全局关闭时默认行为与 `force_ocr=true` 一样不走 exactdoc。

不受影响的路径：

- **DOCX/DOC 输入且 `output_formats` 仅为 `docx`/`markdown`**：仍走 Office 直转（LibreOffice/Pandoc），该路径本来就不使用 exactdoc，因此 `force_ocr` 不会把它改为 OCR。
- 混合输出格式请求（如 `["markdown","docx"]`）：Markdown/JSON/TXT 由所选引擎生成；`force_ocr=false` 时 DOCX 仍可能由后置 exactdoc 生成（源文件为 PDF 且 exactdoc 可用），`force_ocr=true` 时 DOCX 改由本次引擎 Markdown 生成。
- 图片型 PDF（无文本层）：exactdoc 本来就不可用，仍按引擎 OCR 处理。

**MinerU 限制：** `force_ocr` 只保证跳过本项目的 exactdoc 直转，无法强制 MinerU 服务端忽略 PDF 自带文本层；MinerU 是否光栅化或优先抽取原生文本由服务端决定，不在本接口的保证范围内。VL 与 PP-OCRv6 同样只是「由本次引擎结果生成文档」，不承诺引擎内部行为。

```bash
# PDF 仅要 DOCX，但强制走引擎 OCR 而不是 exactdoc 直转
curl -X POST \
  -H "X-API-Key: ak_xxxxx" \
  -F "file=@/path/to/document.pdf" \
  -F "engine=vl16" \
  -F "force_ocr=true" \
  -F 'output_formats=["docx"]' \
  http://192.168.0.8:5553/api/v1/tasks
```

### 2.2 查询任务列表

```
GET /api/v1/tasks?page=1&size=20
X-API-Key: ak_xxxxx
```

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `page` | int | 1 | 页码 |
| `size` | int | 20 | 每页条数 |

**响应：**
```json
{
  "tasks": [
    {
      "id": 27,
      "status": "completed",
      "task_type": "ocr",
      "input_filename": "document.pdf",
      "input_file_size": 6520129,
      "progress": 100,
      "page_current": 83,
      "page_total": 83,
      "created_at": "2026-04-19T13:20:15.305499",
      "completed_at": "2026-04-19T21:20:44.615606",
      "output_formats": "[\"markdown\", \"json\"]",
      "engine": "vl16",
      "processing_time": 25
    }
  ]
}
```

**status 取值：**

| 值 | 说明 |
|----|------|
| `pending` | 等待中 |
| `queued` | 已入队 |
| `processing` | 处理中 |
| `completed` | 已完成 |
| `failed` | 失败 |
| `cancelled` | 已取消 |

### 2.3 查询任务详情（含识别结果）

```
GET /api/v1/tasks/{task_id}
X-API-Key: ak_xxxxx
```

**响应：**
```json
{
  "task": {
    "id": 27,
    "status": "completed",
    "task_type": "ocr",
    "input_filename": "document.pdf",
    "input_file_size": 6520129,
    "output_formats": "[\"markdown\", \"json\"]",
    "engine": "vl16",
    "progress": 100,
    "page_current": 83,
    "page_total": 83,
    "error_message": null,
    "created_at": "2026-04-19T13:20:15.305499",
    "started_at": "2026-04-19T21:20:19.305499",
    "completed_at": "2026-04-19T21:20:44.615606",
    "processing_time": 25
  },
  "result": "# 文档标题\n\n识别出的 Markdown 内容..."
}
```
>`engine` 取值：`vl16`/`vl18`（PaddleOCR-VL-1.8）、`ppocrv6`（PP-OCRv6）、`mineru`（MinerU）

### 2.1.3 PP-OCRv6 全局启用开关

`ppocrv6` 受服务端全局开关 `PPOCRV6_ENABLED` 控制（新安装默认 `false`）：

- 开启只开放**新任务**的 v6 选项，不会立即加载引擎；关闭只禁止新任务，不中断在途任务，历史/已完成结果不受影响。
- 开关关闭时，提交 `engine=ppocrv6` 在写上传文件之前返回 **409**；未知引擎返回 **400**。两者都不会落盘，也不会回退到 MinerU。
- 前端/调用方可先查询能力接口，再决定是否展示 v6：

```
GET /api/v1/engines/capabilities
X-API-Key: ak_xxxxx
```

**响应（仅一个布尔字段，不含服务地址/token）：**
```json
{ "ppocrv6_enabled": true }
```

**冷启动重试：** v6 与 VL 共用 `OCR_RETRY_ATTEMPTS`（默认 3）、`OCR_RETRY_BACKOFF`（默认 5 秒，指数退避）、`OCR_RETRY_MAX_TOTAL`（默认 600 秒额外预算）。5562 `/ensure` 单次 `wait_s=180`；最坏冷启动约 `180 + 5 + 180 + 10 + 180 = 555s`，低于额外预算。v6 单次请求超时 900 秒，单次超时不重试；重试次数与总时长均有上限。

### 2.4 取消任务

```
DELETE /api/v1/tasks/{task_id}
X-API-Key: ak_xxxxx
```

只能取消 `pending` 或 `queued` 状态的任务。

**响应：**
```json
{ "message": "任务已取消" }
```

### 2.5 文档转换专用接口

#### POST /api/v1/convert/markdown

认证：`X-API-Key` 或浏览器 Cookie。

| 表单字段 | 必填 | 说明 |
|---|---|---|
| `file` | 是 | `.docx` / `.doc` / `.pdf` |
| `engine` | 否 | **仅 PDF 生效**：`mineru`（默认）/ `vl16` / `vl18` / `ppocrv6` |

- DOCX/DOC 走 Pandoc/LibreOffice 同步直转，`engine` 被忽略；即使 v6 全局禁用，DOCX/DOC 仍正常转换。
- PDF 创建异步任务；`engine=ppocrv6` 在写上传文件前校验，全局禁用时返回 **409**，未知引擎返回 **400**，不会落盘或降级到 MinerU。
- 响应：DOCX/DOC 返回 `{"markdown": "...", "engine": "pandoc", ...}`；PDF 返回 `{"task_id": 9001, "status": "queued", ...}`。

---

## 3. 文件管理

### 3.1 文件列表

```
GET /api/v1/files?page=1&size=20&search=&status=
X-API-Key: ak_xxxxx
```

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `page` | int | 1 | 页码 |
| `size` | int | 20 | 每页条数（最大100） |
| `search` | string | - | 按文件名模糊搜索 |
| `status` | string | - | 按状态筛选：`completed` / `failed` |

**响应：**
```json
{
  "files": [
    {
      "id": 27,
      "filename": "document.pdf",
      "file_size": 6520129,
      "file_type": "pdf",
      "status": "completed",
      "progress": 100,
      "output_formats": "[\"markdown\", \"json\"]",
      "engine": "vl16",
      "processing_time": 25,
      "deleted": 0,
      "created_at": "2026-04-19T13:20:15.305499",
      "completed_at": "2026-04-19T21:20:44.615606"
    }
  ],
  "total": 5,
  "page": 1,
  "size": 20
}
```

管理员额外返回 `user_id` 和 `username` 字段。

### 3.2 下载结果文件

```
GET /api/v1/files/{file_id}/download?format=md
X-API-Key: ak_xxxxx
```

| 参数 | 类型 | 默认 | 说明 |
|------|------|------|------|
| `format` | string | `md` | 下载格式：`md` / `txt` / `docx` / `json` / `zip` |

**请求示例：**

```bash
# 下载 Markdown
curl -O -H "X-API-Key: ak_xxxxx" \
  "http://192.168.0.8:5553/api/v1/files/27/download?format=md"

# 下载纯文本
curl -O -H "X-API-Key: ak_xxxxx" \
  "http://192.168.0.8:5553/api/v1/files/27/download?format=txt"

# 下载 DOCX
curl -O -H "X-API-Key: ak_xxxxx" \
  "http://192.168.0.8:5553/api/v1/files/27/download?format=docx"

# 下载 JSON（含结构化数据）
curl -O -H "X-API-Key: ak_xxxxx" \
  "http://192.168.0.8:5553/api/v1/files/27/download?format=json"

# 下载 ZIP 打包（源文件 + 图片 + 全部结果）
curl -O -H "X-API-Key: ak_xxxxx" \
  "http://192.168.0.8:5553/api/v1/files/27/download?format=zip"
```

### 3.3 批量下载

```
POST /api/v1/files/batch-download
Content-Type: application/json
X-API-Key: ak_xxxxx
```

**请求体：**
```json
{
  "file_ids": [20, 21, 22],
  "format": "md"
}
```

| 字段 | 类型 | 说明 |
|------|------|------|
| `file_ids` | int[] | 文件 ID 列表 |
| `format` | string | `md` / `txt` / `docx`，默认 `md` |

**响应：** ZIP 压缩包 (`application/zip`)

```bash
curl -o results.zip -H "X-API-Key: ak_xxxxx" \
  -H "Content-Type: application/json" \
  -d '{"file_ids":[20,21,22],"format":"md"}' \
  http://192.168.0.8:5553/api/v1/files/batch-download
```

### 3.4 预览原文件

```
GET /api/v1/files/{file_id}/preview
X-API-Key: ak_xxxxx
```

返回原始文件（图片返回对应 MIME 类型，PDF 返回 `application/pdf`）。

### 3.5 删除文件

```
DELETE /api/v1/files/{file_id}
X-API-Key: ak_xxxxx
```

- **普通用户**：软删除（标记删除，不删文件）
- **管理员**：硬删除（删除文件 + 数据库标记）

**响应：**
```json
{ "message": "已删除", "hard_delete": false }
```

---

## 4. 完整调用流程

### Python 完整示例

```python
import requests
import time

BASE = "http://192.168.0.8:5553"
HEADERS = {"X-API-Key": "ak_xxxxx"}


def ocr_file(file_path, formats=None):
    """提交 OCR 任务并等待结果"""

    # 1. 提交任务
    with open(file_path, "rb") as f:
        resp = requests.post(f"{BASE}/api/v1/tasks", headers=HEADERS, files={
            "file": f,
        }, data={
            "output_formats": str(formats or ["markdown"]),
        })
    data = resp.json()
    task_id = data["task_id"]
    print(f"任务已提交, task_id={task_id}")

    # 2. 轮询等待完成
    while True:
        time.sleep(3)
        resp = requests.get(f"{BASE}/api/v1/tasks/{task_id}", headers=HEADERS)
        task = resp.json()["task"]
        status = task["status"]
        progress = task["progress"]
        print(f"状态: {status}, 进度: {progress}%")

        if status == "completed":
            break
        elif status == "failed":
            raise Exception(f"任务失败: {task.get('error_message')}")

    # 3. 获取识别结果
    resp = requests.get(f"{BASE}/api/v1/tasks/{task_id}", headers=HEADERS)
    result = resp.json()["result"]
    print(f"识别完成, 结果长度: {len(result)} 字符")

    # 4. 下载指定格式
    for fmt in (formats or ["markdown"]):
        ext = {"markdown": "md", "json": "json", "txt": "txt", "docx": "docx"}[fmt]
        resp = requests.get(
            f"{BASE}/api/v1/files/{task_id}/download",
            headers=HEADERS,
            params={"format": ext},
        )
        with open(f"result_{task_id}.{ext}", "wb") as f:
            f.write(resp.content)
        print(f"已下载: result_{task_id}.{ext} ({len(resp.content)} bytes)")

    return result


if __name__ == "__main__":
    text = ocr_file("test.pdf", formats=["markdown", "json"])
    print(text[:500])
```

### curl 完整流程

```bash
API="http://192.168.0.8:5553"
KEY="X-API-Key: ak_xxxxx"

# 1. 提交
TASK=$(curl -s -H "$KEY" -F "file=@test.pdf" -F 'output_formats=["markdown","json"]' $API/api/v1/tasks)
echo $TASK
# {"task_id":27,"message":"任务已提交"}

# 2. 查状态
curl -s -H "$KEY" $API/api/v1/tasks/27 | python3 -m json.tool

# 3. 获取结果
curl -s -H "$KEY" $API/api/v1/tasks/27 | python3 -c "import json,sys; print(json.load(sys.stdin)['result'][:200])"

# 4. 下载
curl -O -H "$KEY" "$API/api/v1/files/27/download?format=md"
curl -O -H "$KEY" "$API/api/v1/files/27/download?format=json"
curl -O -H "$KEY" "$API/api/v1/files/27/download?format=docx"
```

---

## 5. 错误码

| HTTP 状态码 | 说明 |
|-------------|------|
| 200 | 成功 |
| 400 | 请求参数错误（文件类型不支持、文件过大等） |
| 401 | 未登录或 API Key 无效 |
| 403 | 权限不足（如非管理员访问管理接口） |
| 404 | 资源不存在 |
| 409 | 引擎当前不可用（如 `ppocrv6` 全局未启用）；请求未写盘、未创建任务 |
| 422 | 请求格式错误 |

**错误响应格式：**
```json
{ "detail": "错误描述" }
```

---

## 6. WebSocket 实时进度（可选）

```
ws://192.168.0.19:5553/ws/progress?session_id=xxx
```

连接后，当任务状态变化时服务端推送：

```json
{
  "task_id": 27,
  "status": "processing",
  "progress": 43
}
```

> 建议同时使用 HTTP 轮询作为兜底（每 5 秒 `GET /api/v1/tasks`）。
