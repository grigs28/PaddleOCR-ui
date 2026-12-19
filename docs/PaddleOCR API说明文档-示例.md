# PaddleOCR API 说明文档

本文档说明外部调用 PaddleOCR 服务的方式。

- 服务地址：`http://192.168.0.8:5553`
- 结果管理：浏览器打开 `http://192.168.0.8:5553/` 登录后可查看任务、预览结果、下载和管理文件
- 首次调用：需要加载模型，约等待 60 秒左右（VL 约 65 秒，PP-OCRv6 / MinerU 通常约 5~30 秒）；期间任务状态为 `processing`，请耐心轮询，不要重复提交
- 认证方式：请求头 `X-API-Key`
- 文件上传使用 `multipart/form-data`
- JSON 接口返回 JSON，下载接口返回文件流

---

## 1. API Key

调用本服务需要携带 API Key：

```http
X-API-Key: YOUR_API_KEY
```

请妥善保管 API Key，不要转交无关人员。若 Key 泄露，请联系管理员吊销并重新生成。

> 传输安全：当前为内网 HTTP，API Key 以明文传输，仅限可信内网使用。

---

## 2. 提交识别任务

```http
POST /api/v1/tasks
```

表单字段：

| 字段 | 必填 | 说明 |
|---|---|---|
| `file` | 是 | 待识别文件，最大 1GB |
| `task_type` | 否 | 固定 `ocr` |
| `output_formats` | 否 | 输出格式 JSON 数组，默认 `["markdown"]`；可选 `markdown`、`json`、`txt`、`docx`、`dwg` |
| `engine` | 否 | `mineru`（默认）/ `vl16` / `vl18`（同 `vl16`）/ `ppocrv6`；未知引擎返回 400，`ppocrv6` 被禁用时返回 409 |
| `high_precision` | 否 | `"true"` / `"false"`，仅对 `vl16`/`vl18` 生效 |
| `merge_pdf` | 否 | DWG 多页合并，`"true"` / `"false"`，默认 `"false"` |
| `force_ocr` | 否 | `"true"` / `"false"`，默认 `"false"`；设置为 `"true"` 时强制由所选引擎生成结果 |

返回：

```json
{
  "task_id": 123,
  "message": "任务已提交"
}
```

### 示例：PDF 解析为 Markdown

```bash
curl -X POST http://192.168.0.8:5553/api/v1/tasks \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@招标文件.pdf" \
  -F 'output_formats=["markdown"]' \
  -F "engine=mineru"
```

### 示例：PDF 解析为 DOCX

```bash
curl -X POST http://192.168.0.8:5553/api/v1/tasks \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@招标文件.pdf" \
  -F 'output_formats=["docx"]' \
  -F "engine=mineru"
```

### 示例：图片 / PDF 使用 PaddleOCR-VL

```bash
curl -X POST http://192.168.0.8:5553/api/v1/tasks \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@page.png" \
  -F 'output_formats=["markdown","json"]' \
  -F "engine=vl16"
```

### 示例：图片 / PDF 使用 PP-OCRv6

```bash
curl -X POST http://192.168.0.8:5553/api/v1/tasks \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@page.png" \
  -F 'output_formats=["markdown"]' \
  -F "engine=ppocrv6"
```

### 查询可用引擎

```bash
curl http://192.168.0.8:5553/api/v1/engines/capabilities \
  -H "X-API-Key: YOUR_API_KEY"
```

返回：

```json
{ "ppocrv6_enabled": true }
```

`ppocrv6_enabled=false` 时，提交 `engine=ppocrv6` 返回 409。

---

## 3. DWG / DXF 图纸

### DWG → PDF + 识别

```bash
curl -X POST http://192.168.0.8:5553/api/v1/tasks \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@drawing.dwg" \
  -F 'output_formats=["markdown","json"]' \
  -F "merge_pdf=true"
```

### DWG / DXF 仅转换 PDF

```bash
curl -X POST http://192.168.0.8:5553/api/v1/tasks \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@drawing.dwg" \
  -F 'output_formats=["dwg"]'
```

> 对 DWG/DXF 输入，`output_formats=["dwg"]` 表示仅转换为 PDF。

### PDF → DWG

```bash
curl -X POST http://192.168.0.8:5553/api/v1/tasks \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@drawing.pdf" \
  -F 'output_formats=["dwg"]'
```

---

## 4. 查询任务

### 查询单个任务

```bash
curl http://192.168.0.8:5553/api/v1/tasks/123 \
  -H "X-API-Key: YOUR_API_KEY"
```

返回示例：

```json
{
  "task": {
    "id": 123,
    "status": "completed",
    "engine": "mineru",
    "progress": 100,
    "page_total": 10,
    "processing_time": 30,
    "error_message": null
  },
  "result": "# Markdown 结果...",
  "result_json": "{...}",
  "ppocr_data": null
}
```

任务状态：`pending` / `queued` / `processing` / `completed` / `failed` / `cancelled`。

只取元数据可加 `?include_results=false`：

```bash
curl "http://192.168.0.8:5553/api/v1/tasks/123?include_results=false" \
  -H "X-API-Key: YOUR_API_KEY"
```

### 查询任务列表

```bash
curl "http://192.168.0.8:5553/api/v1/tasks?page=1&size=20" \
  -H "X-API-Key: YOUR_API_KEY"
```

### 只查询结果

```bash
curl http://192.168.0.8:5553/api/v1/tasks/123/result \
  -H "X-API-Key: YOUR_API_KEY"
```

### 取消任务

```bash
curl -X DELETE http://192.168.0.8:5553/api/v1/tasks/123 \
  -H "X-API-Key: YOUR_API_KEY"
```

仅 `pending` / `queued` 状态可取消。

---

## 5. 下载结果

### 下载单个任务结果

```bash
curl -OJ "http://192.168.0.8:5553/api/v1/files/123/download?format=zip" \
  -H "X-API-Key: YOUR_API_KEY"
```

`format` 可选值：

| format | 返回内容 |
|---|---|
| `zip` / `md` | 整个结果目录 ZIP |
| `txt` | 纯文本 |
| `json` | JSON 结果 |
| `docx` | Word 结果（未生成时按 Markdown 即时生成） |

### 下载原文件

```bash
curl -OJ http://192.168.0.8:5553/api/v1/files/123/original \
  -H "X-API-Key: YOUR_API_KEY"
```

### 批量下载结果

```bash
curl -X POST http://192.168.0.8:5553/api/v1/files/batch-download \
  -H "X-API-Key: YOUR_API_KEY" \
  -H "Content-Type: application/json" \
  -d '{"file_ids":[123,124]}' \
  -o ocr_results.zip
```

### 网页管理结果

浏览器打开 `http://192.168.0.8:5553/`，登录后可查看任务列表、预览结果、下载原文件/结果，以及删除文件。

### 文件列表

```bash
curl "http://192.168.0.8:5553/api/v1/files?page=1&size=20" \
  -H "X-API-Key: YOUR_API_KEY"
```

---

## 6. 文档转换专用接口

### DOCX / DOC → Markdown（同步返回）

```bash
curl -X POST http://192.168.0.8:5553/api/v1/convert/markdown \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@报告.docx"
```

返回：

```json
{
  "markdown": "# 标题\n\n正文...",
  "format": "docx",
  "engine": "pandoc",
  "chars": 12345,
  "filename": "报告.docx"
}
```

### PDF → Markdown（异步任务）

```bash
curl -X POST http://192.168.0.8:5553/api/v1/convert/markdown \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@招标文件.pdf" \
  -F "engine=mineru"
```

返回：

```json
{
  "task_id": 9001,
  "status": "queued",
  "format": "pdf",
  "engine": "mineru",
  "poll": "/api/v1/tasks/9001",
  "message": "PDF 解析为异步任务，请轮询任务结果"
}
```

随后轮询 `GET /api/v1/tasks/9001` 获取结果。

### DOC / DOCX / ODT / RTF → DOCX（同步返回）

```bash
curl -X POST http://192.168.0.8:5553/api/v1/convert/docx \
  -H "X-API-Key: YOUR_API_KEY" \
  -F "file=@旧文档.doc" \
  -o 旧文档.docx
```

---

## 7. 状态与错误

常见 HTTP 状态码：

| 状态码 | 说明 |
|---|---|
| 200 | 请求成功 |
| 400 | 参数错误、文件类型不支持、任务未完成或文件超限 |
| 401 | 缺少或无效的 API Key |
| 404 | 任务 / 文件不存在 |
| 409 | 所选引擎当前被禁用（如 `ppocrv6`） |

错误响应示例：

```json
{ "detail": "错误说明" }
```

---

## 8. 服务状态

```bash
curl http://192.168.0.8:5553/health
curl http://192.168.0.8:5553/api/version
```

版本响应示例：

```json
{
  "ui_version": "1.8.4",
  "engine_version": "PaddleOCR-VL-1.8-0.9B"
}
```
