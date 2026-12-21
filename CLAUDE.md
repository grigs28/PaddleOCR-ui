# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 快速命令

```bash
# 后端
pip install -r requirements.txt
python -m backend.init_db                                  # 初始化数据库（建表 + 默认配置）
python -m backend.main                                     # 开发模式（reload=True，端口取 APP_PORT）
uvicorn backend.main:app --host 0.0.0.0 --port 5553        # 生产模式

# 前端
cd frontend && npm install
npm run dev                                                # 开发服务器 :3000，Vite 代理 /api /auth /ws 到 :5553
npm run build                                              # 产物输出到 frontend/dist/

# Docker（构建镜像前必须先生成 frontend/dist/，Dockerfile 会 COPY 到 /app/static）
# 镜像同时 COPY .env.example 供容器内测试/首次启动使用；真实 .env 由运行时挂载，绝不进镜像。
# 本机网络经过 TLS 代理，构建时需注入代理根 CA（BuildKit secret）：
cd frontend && npm run build
docker build --secret id=tproxy_ca,src=/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem \
  -t paddleocr-ui:latest -f docker/Dockerfile .
cd docker && docker compose up -d

# 一键启动：检查 .env、构建前端、初始化数据库，最后以单 worker 启动
bash start.sh
```

**测试**：`cd frontend && node --test tests/*.test.js`（Node `node:test`，覆盖主题 token、PDF 几何、结果归一化、store 与组件源码契约）；`python -m unittest discover -s backend/tests -v`。仓库无 lint/类型检查配置；`.test/` 目录只是临时试算脚本（被 `.gitignore` 排除），真实浏览器验收需另行用 Playwright 对生产构建执行。

## 运行硬约束

- **必须单 worker**（`--workers 1`）。Session 存在进程内字典 `_sessions`（`backend/auth/session.py`），任务引擎、信号量、WebSocket 连接表也都是进程内单例。多 worker 会造成登录态丢失、进度推送串不到、队列重复消费。
- **`.env` 是唯一运行时配置源**。启动时 `main.py::_sync_env_file()` 把 `Settings` 中缺失的字段补写进 `.env`；管理面板改配置直接写回 `.env`（Docker 中 `../.env` 挂载到 `/app/.env`，容器重建不丢）。
- **前后端同源部署**。`backend/main.py` 在所有路由之后挂载静态目录：优先 `static/`，不存在则回退 `frontend/dist/`，并强制 `Cache-Control: no-cache`。`static/`、`frontend/dist/` 都被 gitignore。

## 技术栈

| 层 | 技术 |
|---|------|
| 后端 | FastAPI (Python 3.12+) — `backend/main.py` |
| 数据库 | PostgreSQL / openGauss-lite，SQLAlchemy 2.0 async + asyncpg |
| 前端 | Vue 3 + Element Plus + Pinia + Vue Router + Vite — `frontend/` |
| OCR 引擎 | 三选一：MinerU（默认）/ PaddleOCR-VL-1.8（PaddleX Serving，兼容 HPS `/layout-parsing`）/ PP-OCRv6 |
| CAD 转换 | ACADxPDF 服务（异步轮询）→ PDF + DXF；本地 `bin/cad2x` 回退 |
| DXF 文字 | ezdxf 直接提取文字实体（不走 OCR） |
| 文档转换 | LibreOffice headless → PDF；无 LO 时 docx/xlsx 降级 Python 提取 |
| 登录 | OOS SSO（Cookie session）+ API Key 双认证 |
| 实时推送 | WebSocket（仅 Cookie 会话）+ HTTP 轮询降级 |

## 架构核心

### 任务引擎 (`backend/services/task_engine.py`)

- `asyncio.PriorityQueue`，入队元素 `(-priority, 入队序号, task_id)`，数字越大优先级越高：管理员 2 > API Key 1 > 普通用户 0；同优先级 FIFO。
- 一个 `_worker` 循环出队后 `asyncio.create_task` 立即派发，真正的并发上限由三个 `asyncio.Semaphore` 控制：`image_semaphore`、`pdf_semaphore`、`acad_semaphore`。CAD 任务和「PDF→DWG 纯转换」都走 ACAD 信号量。
- 启动时 `_recover_stuck_tasks()` 把数据库中 `pending/queued/processing` 的任务重新入队。
- 两条处理路径：
  - `_process_task()` — `vl16`/`vl18`（PaddleOCR-VL-1.8）流程，含 Office/CAD 转 PDF、DXF 提取、图片提取、多格式导出。
  - `_process_engine_task()` — `mineru` / `ppocrv6` 流程，先把 Office/CAD 转成 PDF，再交给对应引擎。
- `priority == 1` 的任务（API Key 提交、且非管理员）完成后按 `API_TASK_RETENTION_SECONDS`（默认 30 秒，0=不自动清理）延迟删除结果目录、上传目录和数据库记录；覆盖 VL 主路径、VL PDF→DWG、Office/PDF 直转与 MinerU/PP-OCRv6 引擎路径；管理员 API 任务（priority=2）与普通 Web 任务（priority=0）不清理。08 设为 0 以保留 API 任务原文件与结果。
- 单例 `task_engine` 在 `main.py` lifespan 中 `start()`/`stop()`。

### 文件处理流水线

```
上传（4MB 分片写盘）→ 校验扩展名/大小 → 建 tasks 记录 → 入队
├── 图片 → vl16: OCR；mineru/ppocrv6: 直接送引擎
├── PDF  → vl16: OCR；若 output_formats 含 "dwg" 则 PDF→DWG 纯转换
├── Office → LibreOffice → PDF → 引擎
│   └── 无 LO/失败：docx→python-docx、xlsx→openpyxl 文本提取（仅 vl16 路径）
└── CAD (dwg/dxf) → ACADxPDF → PDF+DXF → PDF 走引擎；vl16 路径额外提取 DXF 文字
    └── ACAD 失败 → bin/cad2x → 单页 PDF
```

扩展名分类集中在 `backend/utils/file_utils.py`（`IMAGE_EXTENSIONS` / `PDF_EXTENSIONS` / `CAD_EXTENSIONS` / `DOC_EXTENSIONS`）。

### Office 原文件预览缓存 (`backend/services/preview_service.py`)

- 只管理 DOC/DOCX：缓存固定为 `data/results/<task_id>/.preview/preview.pdf`，同时兼容 VL 流程保留的 `<basename>.pdf`。
- `POST /api/v1/files/{id}/preview/ensure`（ready 200、转换中 202、不支持 409）、`GET .../preview/status`、`GET .../original`；原 `GET .../preview` 对 Office 仅在 ready 时返回缓存 PDF，未 ready 返回 409 且绝不同步转换。
- 每 task 单飞、全局转换并发 1；用户 ensure 优先于后台预热；只允许 completed 任务，`priority=1`（API 任务）不预热。
- 独立超时 `office_preview_timeout`（默认 180 秒，已加入管理面板白名单）；转换在结果目录内独立临时目录完成，校验非空与 `%PDF` 头后 `os.replace` 原子发布，失败/取消会 kill 并等待 LibreOffice 子进程、清理 profile。
- Office 直转完成后后台预热，不延迟任务完成；MinerU / PP-OCRv6 的 DOC/DOCX 转换 PDF 删除前发布到 `.preview/preview.pdf`（仅此格式，不向结果目录或 ZIP 新增文件）。结果 ZIP 与批量下载排除 `.preview`。
- 状态只存进程内，不新增数据库字段；进程重启后已有缓存仍为 ready，无缓存可由用户 ensure 重新生成。

### 三引擎路由

任务级 `engine` 字段（前端下拉，默认 `mineru`）。提交时由公共 `backend/utils/engine_utils.py::validate_engine()` 在写上传文件之前校验：空值保持兼容回落 `mineru`，未知引擎返回 400，禁用 v6 返回 409，**不再静默降级 MinerU**。

| engine | 客户端 | 说明 |
|--------|--------|------|
| `mineru` | `services/mineru_client.py` | 异步三步：确保队列 running（仅 200 且 `queue_status` 为明确非 running 字符串才 POST start；50 `/ocr/mineru/api/queue/status` 404 直接跳过）→ `upload_with_progress` → 轮询 `/api/task/{id}` → 下载 ZIP 全量解压到结果目录。Aster 50 中心模式使用全局对象 ID（`object_ids` 优先、`task_ids` 兼容），ZIP 用 `zip_ids` → `/api/download_zip?object_id=<zip_id>`（同源 `zip_urls` / 旧 `task_id` 兼容）；流式写临时文件并校验 ZIP 非空/完整性/成员路径后解压，禁 zip slip。所有请求按 `pa_auth_headers` 仅对白名单 HTTPS origin 附带 `X-Api-Key`（MinerU 用 `MINERU_API_KEY`），禁重定向，错误/日志脱敏。连续 10 次轮询 404 立即判定服务端任务丢失。原生进度映射到任务进度 10%~90%。 |
| `vl16` / `vl18` | `services/ocr_client.py` | 调 PaddleOCR-VL `/layout-parsing`（兼容 HPS），`fileType=0`(PDF)/`1`(图片)，分片 base64。受 `high_precision` 影响。`vl18` 是 `vl16` 的别名，走同一流程。 |
| `ppocrv6` | `services/ocr_client.recognize_ppocrv6()` | 零幻觉文字行，结果坐标另存 `ppocrv6_data.json` 供前端文字层渲染。受全局 `PPOCRV6_ENABLED`（默认 `false`）约束；复用 VL 的 503/504 退避重试与总预算，覆盖 5562 冷启动。 |

`ppocrv6_enabled` 是全局开关：新安装默认 `false`；开启只开放新任务、不触发 ensure/load；关闭只禁止新任务，不中断在途，历史/已完成结果不受影响。管理员可在管理后台或上传区勾选修改，普通用户只读。`GET /api/v1/engines/capabilities` 仅返回该布尔值，不暴露服务地址/token。

`high_precision`（默认开启，任务级）**只对 `vl16`/`vl18` 生效**：`maxPixels` 从 `ocr_vlm_max_pixels`（~1.6MP）切到 `ocr_vlm_max_pixels_high`（~10MP），表格区域同步放大，耗时约 +50%。仅适用于 CAD 图纸、密集小字表格。

### PDF→DOCX 分流

- **非图片型 PDF**（有文本层）且 `output_formats` 含 `docx`：使用 exactdoc 直转（`backend/services/pdf_docx.py`），默认 `--refine 3`，保留原版式、图片、页眉页脚和活动页码。
- `output_formats == ["docx"]` 且 PDF 有文本层时走 `_process_pdf_docx` 快速路径，不调用 OCR 引擎；`result.md` 由 DOCX 文本提取，仅用于预览。混合格式请求仍用引擎生成 Markdown/JSON/TXT。
- **DOCX/DOC + 仅 `docx`/`markdown`**：走 `_process_office_direct` 快速路径，不调用 OCR。DOCX→Markdown 用 Pandoc（`backend/services/office_markdown.py`），DOC→DOCX 用 LibreOffice，DOC→Markdown 为 DOC→DOCX→Pandoc。图片内联为 data URI。
- 专用 API：`POST /api/v1/convert/markdown`（DOCX/DOC 同步；PDF 异步任务）、`POST /api/v1/convert/docx`（DOC/DOCX/ODT/RTF → DOCX）。
- **图片型 PDF**（无文本层）：仍走「引擎 OCR → Markdown → `ExportService.md_to_docx`」。
- exactdoc 失败/超时/超过 `pdf_docx_max_pages` 时自动回退 Markdown→DOCX；不影响任务完成。
- `force_ocr`（任务级，默认 0）只跳过本项目 exactdoc 分流（前置 PDF→DOCX 与 VL/非 VL 后置 DOCX 生成），不改变外部 OCR 请求，也不影响 DOCX/DOC 的 Office 直转；MinerU 服务端内部行为不在保证范围内。
- 配置：`PDF_DOCX_DIRECT_ENABLED` / `PDF_DOCX_REFINE_ROUNDS` / `PDF_DOCX_MAX_PAGES` / `PDF_DOCX_TIMEOUT` / `OFFICE_MARKDOWN_TIMEOUT`。
- Office 同步转换 API 最多 2 并发；DOCX→Markdown 图片内联限制单张 20MB、总量 50MB。

### 进度估算 (`backend/services/progress_estimator.py`)

- 用已完成任务的历史平均速度（bytes/sec）估算；样本不足 3 条时用粗略公式（约每 MB 20 秒）。
- 估算值封顶 95%，真正完成时才写 100%。
- Office/CAD 两阶段：0-45% 转换 PDF，50-95% OCR。`_progress_loop` 每 5 秒写库并推送 WebSocket。
- 非 VL 引擎不走估算循环，由引擎回调或阶段点主动 `_push_progress()`。

### 认证

- **Cookie 模式**：`/auth/login` → OOS `?from=<CALLBACK_URL>` → `/auth/callback?ticket=` → 调 OOS `/api/ticket/verify` → 同步 `users` 表 → 创建内存 session → 返回一段用 JS 写 cookie 的 HTML（避免重定向丢 Set-Cookie）。
- 管理员身份：`ADMIN_USERNAMES` 白名单（逗号分隔）在登录时强制设为管理员；白名单外不会自动降权，管理面板可手动改。
- **API Key 模式**：请求头 `X-API-Key: ak_...`。Key 以**明文**存 `api_keys.api_key`（内网场景，且有 `/auth/api-keys/{id}/reveal` 查看完整 Key 的接口）。
- `ocr_router._get_user_id_and_priority()` 统一返回 `(user_id, priority)`；`admin_router._require_admin()` 做管理员校验。
- WebSocket `/ws/progress?session_id=` **只支持 Cookie 会话**（session_id 从 cookie 取出后作为 query 传入）；API Key 客户端只能轮询 `GET /api/v1/tasks/{id}`。

### 数据库与迁移

- 模型：`users`、`tasks`、`api_keys`、`system_config`。
- `tasks` 关键字段：`priority` 0/1/2、`deleted` 0=正常/1=用户软删/2=管理员硬删、`merge_pdf`、`high_precision`、`force_ocr`、`engine`、`processing_time`。
- 启动时 `main.py::_auto_migrate()` 只对 `tasks` 表做增量补列（`ALTER TABLE`）；其他表结构变更不会自动迁移。`system_config` 表仅在 `init_db` 建表/插入默认值，运行时配置实际读 `.env`。
- `database.py` 对 openGauss 的版本字符串做了 `_get_server_version_info` 补丁，不要移除。

### 在线配置热生效

`backend/api/admin_settings_router.py` 的 `EDITABLE_SETTINGS` 是唯一白名单（超时、并发数、MinerU 参数、服务地址、数据库连接、会话时长、`ppocrv6_enabled` 布尔开关等）：

1. 直接改 pydantic `Settings` 单例属性；
2. `_save_to_env()` 写回项目根 `.env`（`bool` 统一写小写 `true`/`false`）；
3. 若改了并发数，调用 `task_engine.refresh_semaphores()` 重建信号量（注意：重建后已持有旧信号量的任务不受影响）。

新增可在线配置项时，必须同时加到 `EDITABLE_SETTINGS`，前端管理面板才可见。

### 结果目录与导出

每个任务结果在 `data/results/<task_id>/`，常见文件：

- `result.md`（前端展示/下载的主结果）
- `result.raw.json`（原始响应）；`result_json` 读取优先级：`result.raw.json` → MinerU 的 `*_content_list.json` → `result.json`
- `result.json` / `result.txt` / `result.docx`（按 `output_formats` 生成）
- `source_<原文件名>`（源文件副本）、`images/`（OCR 提取图片）、`ppocrv6_data.json`
- Office/CAD 转换出的 PDF（仅 vl16 路径保留）；CAD 额外保留 DXF 和 `<base>_dxf.md`

`ExportService` 负责 md→txt/docx；docx 导出前会把 `$...$` LaTeX 转成 Unicode 符号（python-docx 不渲染 LaTeX）。

### 版本与更新日志

- 版本号唯一来源是根目录 `CHANGELOG.md` 中**第一个** `## [x.y.z]` 条目。
- `GET /api/version` 返回 `{ui_version, engine_version}`（引擎版本硬编码在 `main.py`）。
- `GET /api/changelog` 返回原文，前端顶栏点击弹出渲染。
- **改用户可见功能后先更新 `CHANGELOG.md`**，否则顶栏版本号不变。

## API 路由

| 路由 | 说明 |
|------|------|
| `POST/GET /api/v1/tasks` | 提交 / 列出任务（表单字段含 `engine`、`high_precision`、`force_ocr`、`merge_pdf`、`output_formats`）；禁用 v6 409、非法引擎 400 |
| `GET /api/v1/engines/capabilities` | 引擎能力（仅 `{ppocrv6_enabled}`，需登录，不含地址/token） |
| `GET/DELETE /api/v1/tasks/{id}` | 详情（含 `result`、`result_json`、`ppocr_data`）/ 取消 |
| `GET /api/v1/files` | 文件管理分页列表 |
| `GET /api/v1/files/{id}/preview` | 原文件预览（图片/PDF）；DOC/DOCX 仅在预览缓存 ready 时返回 PDF，否则 409 |
| `POST /api/v1/files/{id}/preview/ensure` | 请求生成 DOC/DOCX 预览：ready 200、转换中 202、不支持 409 |
| `GET /api/v1/files/{id}/preview/status` | DOC/DOCX 预览状态 `idle/running/ready/failed/unsupported`（不触发转换） |
| `GET /api/v1/files/{id}/original` | 下载真实上传的原文件（预览失败时使用） |
| `GET /api/v1/files/{id}/download?format=` | zip（默认；`md` 同样返回整目录 zip）/ txt / json / docx |
| `POST /api/v1/files/batch-download` | 批量打包结果目录 |
| `DELETE /api/v1/files/{id}` | 管理员硬删（删文件 + `deleted=2`）/ 用户软删 |
| `/auth/*` | SSO 登录、回调、登出、`/auth/me`、API Key CRUD |
| `/api/v1/admin/*` | 用户管理、在线设置、`test-connection`、`clear-tasks`、`logs` |
| `POST /api/v1/convert/markdown` | DOCX/DOC 同步转 Markdown（忽略 `engine`，Office 直转）；PDF 创建异步任务，`engine` 仅对 PDF 校验/生效 |
| `POST /api/v1/convert/docx` | DOC/DOCX/ODT/RTF 转 DOCX，直接返回文件 |
| `/ws/progress` | WebSocket 进度推送 |
| `GET /health`、`/api/version`、`/api/changelog` | 健康检查与版本信息 |

静态文件挂载在最后，因此新增 API 路由必须在 `app.mount("/")` 之前注册。

## 前端

- 入口 `frontend/src/main.js`：Pinia + Router + Element Plus，注册了全局 axios 401 拦截（跳 `/auth/login`）。
- 路由只有 `/login` 和 `/`；`/` 由 `MainView.vue` 用 `activeTab` 切换子视图：`TaskWorkspace`（任务队列 + 整页解析）、`FileManagement`、`ApiGuide`（API 调用说明，含 DWG/DXF）、`AdminPanel`（仅管理员）。
- 左侧任务队列是跨页签常驻栏：`MainView` 的 `ocr-app-shell` 始终渲染 `QueuePane`（含 `TaskQueue`、折叠展开、文件管理/打包下载/删除选择/清空图标按钮与 WebSocket），右侧 `ocr-app-content` 按 `activeTab` 切换 `TaskWorkspace` / `FileManagement` / `ApiGuide` / `AdminPanel`；因此文件管理、API 说明、管理后台、新建解析页都保留左栏。`TaskWorkspace` 在 `uploadStore.parseOpen` 为真时只渲染右侧 `UploadArea`，否则渲染原文件/识别结果两栏（`ocr-workspace-panes`）；队列勾选状态在 `task.queueSelectedIds`，删除/清空/刷新自动裁剪；折叠偏好存 `localStorage`。
- 解析页提交走 `uploadStore.startUpload()`：`try/finally` 保证 `uploading` 复位；返回 `{ submitted, failed }`（成功按待提交顺序，失败为文件内部 id）。只有带 `task_id` 的响应才算成功并进入队列；全部成功才关闭解析页并选中首个新任务，部分/全部失败留在页面并保留失败文件与错误。
- 路由守卫检查 `document.cookie` 里是否有 `paddleocr_session`。
- Pinia stores：`upload`（待上传文件、outputFormats、engine、highPrecision、mergePdf、ppocrv6Enabled）、`task`（任务列表与选中结果）、`file`（文件管理分页）、`user`。上传区在引擎选择前显示“启用 PP-OCRv6”勾选：管理员可写全局设置，普通用户只读；关闭时 v6 选项禁用并把已选引擎复位 `mineru`，开启/关闭都不触发 ensure/load。
- 预览组件分工：`FilePreview.vue` 负责源文件空态/图片/Office 状态文案（仅渲染，ensure 与有界轮询在 `stores/task.js`）；`PdfViewer.vue` 负责 PDF.js 单页渲染、缩放、坐标 overlay 和滚动定位；`MarkdownPreview.vue` 渲染识别结果并处理页码/块联动；`ResultJsonView.vue` 负责按需、按页 JSON；`PPOCRPreview.vue` 负责 PP-OCRv6 文字行。工作区卸载会停止 Office 轮询，`restoreFromApi` 在未 ready 时恢复。
- MinerU content_list 的页带 `coordinateSpace: 'mineru-1000'`（0–1000 归一化 bbox），`pageOverlayBlocks` 对该空间固定以 1000×1000 为分母，其他引擎仍按页宽高/PDF 视口回退；MinerU 与 VL 共用块视图和 PDF 双向联动。只有全部条目都有合法 `page_idx` 才进入 blocks，部分缺失/非法时整篇 legacy 并保留 raw，避免静默丢块。表格按 caption/`table_body`/footnote 顺序保留，图片/图表保留 caption+content，均经 MarkdownIt+DOMPurify 且不伪造 `img_path` URL。
- 任务状态排序权重在 `stores/task.js::STATUS_ORDER`（processing > queued > pending > completed > failed > cancelled）。

### 双主题与字体

- 默认深色，显式切换写入 `localStorage['paddleocr.uiTheme']`（仅 `dark`/`light`）；`frontend/index.html` 的 `<head>` 内联脚本在首帧前同步设置 `data-theme`、`html.dark` 与 `color-scheme`，`main.js::initTheme()` 挂载前再次归一化。主题不进 Pinia/后端。
- 样式顺序固定：`element-plus/dist/index.css` → `element-plus/theme-chalk/dark/css-vars.css` → `style.css`。项目 token 用 `html[data-theme='dark']`，Element Plus 深色用 `html.dark`，二者由同一主题函数同步。
- 颜色统一走 `style.css` 的 `--ocr-*` token；Teleport 浮层（Select/Dropdown/Dialog/MessageBox/Tooltip）必须从根主题继承或显式映射。深色 `.el-popper.is-dark` 单独覆盖为深色面板（EP 默认会用浅色 text-primary 作底而反相），plain 主按钮仅 hover/active 文字用 `--ocr-on-accent`；`:focus` 不改背景，保留主色文字与 focus-visible 焦点环。
- PDF canvas 与原始图片不反色；白纸固定 `--ocr-pdf-page`，热点使用独立的 `--ocr-pdf-overlay-*` 深青绿 token，不随深色外壳变亮。
- 展示字体仅用于品牌名和顶部主导航（`.app-brand`、`.app-nav .el-tabs__item`），正文/表格/表单/代码保持 `--ocr-font-sans`/`--ocr-font-mono`。
- 字体构建注入：`frontend/scripts/copy-theme-font.mjs` 在 `predev`/`prebuild` 执行；源用 `PADDLEOCR_UI_FONT`，目标目录用 `PADDLEOCR_UI_FONT_DIR`（默认 `frontend/public/fonts`）。源缺失时打印警告、删除旧目标并保持退出码 0，确保真正回退系统字体；字体二进制不入库。
- 解析页字体与颜色同样只走 `--ocr-font-*` / `--ocr-*` token，不新增硬编码浅色；深色主文字 `#ffffff`、次要 `#cfd9e8`、弱文字 `#b6c4d8`，浅色三值保持不变。
- 前端测试：`cd frontend && node --test tests/*.test.js`（`node:test` 源码与 store 契约，含 `parseEntry` / `parsePage` / `parseSubmit`）；真实浏览器验收用 Playwright 对 `frontend/dist` 生产构建 + mock API 执行，截图与脚本放临时目录、不入库。Playwright 是开发机环境工具，仓库未声明/锁定该依赖，CI 中不可假定存在。
- `prefers-reduced-motion: reduce` 下全局收敛动画/过渡时长。

## 关键外部依赖

| 服务 | 配置项 | 默认地址 |
|------|--------|----------|
| PaddleOCR-VL（1.8） | `OCR_SERVICE_URL` | `http://localhost:5564` |
| ACADxPDF（DWG↔PDF/DXF） | `ACAD_SERVICE_URL` / `ACAD_SERVICE_APIKEY` | `http://192.168.0.5:5557` |
| PP-OCRv6 | `PPOCRV6_SERVICE_URL` / `PPOCRV6_ENABLED` | `http://192.168.0.71:5561` / 默认 `false` |
| MinerU | `MINERU_SERVICE_URL` / `MINERU_API_KEY` | 代码默认 `http://192.168.0.71:5555`；08 生产指向 Aster 50 中心入口 `https://192.168.0.50:8443/ocr/mineru`，专用 key 仅从 `.env`/env 读取 |
| OOS SSO | `YZ_LOGIN_URL` | `http://localhost:5551` |

## 注意事项

- 08 WebUI 调 PA 服务（`https://192.168.0.50:8443/paddleocr`）与 MinerU（`https://192.168.0.50:8443/ocr/mineru`）需在 08 `.env` 配置 `OCR_API_KEY`、`MINERU_API_KEY` 与 `OCR_API_ALLOWED_ORIGINS=https://192.168.0.50:8443`；密钥仅从 `.env`/env 读取，不进入管理面板/接口/日志；仅 HTTPS 且 origin 命中白名单才附带 `X-Api-Key`，PA/MinerU 请求与健康检查禁重定向。`API_TASK_RETENTION_SECONDS=0` 保留经 08 API 提交的 MinerU 等任务原文件/结果/DB；`MINERU_SERVICE_URL` 指向中心 `/ocr/mineru`。管理面板 MinerU 连接测试走 `{url}/health`。
- 配置文件从 `.env.example` 复制；`.env` 含密码，不要提交。
- `PPOCRV6_ENABLED` 新安装默认 `false`。08 已在用 v6：发布 1.5.10 前必须先在 08 `.env` 写入 `PPOCRV6_ENABLED=true` 并验证 `/api/v1/engines/capabilities`，否则升级后默认关闭会阻止新的 v6 任务；部署后由管理员通过勾选决定是否停用。
- 旧 1.5.9 不认识 `PPOCRV6_ENABLED`，提前写入会导致旧进程无法重启；必须在切换到 1.5.10 镜像时再写入（或在旧版本恢复备份）。
- Docker 镜像必须包含 `/app/.env.example`（`COPY .env.example .env.example`），否则容器内 `test_env_example_defaults_to_false` 失败；不得 COPY 真实 `.env`。
- `SECRET_KEY` 用于 session token 加密，生产环境务必更换。
- LibreOffice 并发转换使用独立 `UserInstallation` profile 避免锁冲突；超时由 `libreoffice_timeout` 控制。
- Docker 镜像已内置 `fonts-wqy-microhei`，并 COPY `.fonts/` 下的工程字体；`.fonts/` 不入 git。**构建镜像时 `.fonts/` 目录必须存在**，否则 `COPY .fonts/` 会直接失败。
- 容器时区通过 `TZ=Asia/Shanghai` + 挂载 `/etc/localtime` 固定，日志与任务时间才与宿主机一致。
- 日志写 `data/logs/app.log`（10MB × 5 轮转），管理面板 `/api/v1/admin/logs` 只 tail 最近 N 行。
- 端口 5553（后端）/ 3000（前端 dev）；`bin/cad2x` 是 3.5MB 第三方二进制，被 gitignore。
- 数据库连接参数修改后需要重启进程——SQLAlchemy engine 在模块导入时创建，热更新只改 `.env` 不重建连接池。
- 开发机构建 Docker 镜像时必须传 `--secret id=tproxy_ca,src=/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem`（TLS 代理根 CA），否则 pip 安装会 SSL 校验失败。
- 外部服务接口细节见 `docs/`：`PP-OCRv6部署与API说明.md`、`ACADxPDF API说明文档.md`、`API.md`；早期设计与压测记录在 `docs/superpowers/`。

## 独立 PaddleOCR 域控制器（71 legacy / 70 多卡）

- 顶层 `controller/` 是独立进程，不 import `backend.*`，不进入 UI 镜像、数据库或 compose；安装 `requirements-controller.txt` 中的轻量依赖即可。控制器当前版本 **0.4.2**。
- 两种模式由 `PADDLEOCR_CTRL_MULTICARD` 选择：默认 `0` 为 legacy 单卡；**70 与 71 生产均已切为 `1` 多卡按需模式（`MultiCardService` + `FrontProxy` + PA ingress）**。多卡模式启动要求 `PADDLEOCR_CTRL_CARD_SPECS_FILE`、中心/Agent URL 与 token 文件均存在，缺失 fail-closed。
- 71 部署目录为 `/opt/paddleocr-controller`，独立 `.venv`；控制面仅 `127.0.0.1:7870`，unit 为 `paddleocr-controller.service`，watchdog 为 `paddleocr-controller-watchdog.timer`。
- 配置位于 `/etc/paddleocr/controller.env`（0600），模板默认 `ENABLED=1,DRY_RUN=1,TAKEOVER=0`；真实接管必须另行明确授权并满足 owner 健康信号与 `takeover.ok`，禁止直接开启。70/71 当前 `DRY_RUN=0,TAKEOVER=1`，`takeover.ok` 写闸门开启；Aster 旧 5562 gateway 已停用禁用，由控制器自带 PA ingress 监听 5562，控制器统一管理 VL/v6。
- 控制器管理 VL 两容器与旧 v6 `paddleocr-gpu/5561`；旧 v6 与 VL 服务仅本机监听且 `RestartPolicy=no`，平时不加载，请求时启动，空闲按引擎回收。Agent 地址为 `http://192.168.0.71:5578`，只使用本机接口字面 IP，并在实际连接上验证服务端 root 进程。
- legacy 模式（`controller/service.py`）：每引擎独立 `EngineRuntime`，`lock + generation` 串行该引擎 stop/start；某引擎 `waiters+inflight` 归零后按 `max(last_activity,last_waiter_left,load_done,recovery_until,warmup_until)+5s` 回收，ready hold ≤5s，warmup 取消/重算 timer。引擎 stop 失败只置该引擎 `degraded` 并退避重试，不写域 error。仅当 VL/v6 全部回收、全队列清空且整卡 GPU `used_mb<=1024` 才 release 域租约；GPU busy 用 `release_retry_at` 持续重查，不强制 release。`lease_lost` 需租约为空、清理完成、引擎已停且 GPU 达标才回 idle 重新 acquire；`owner_mismatch` 拒绝新动作但既不 release 也不自动 stop。
- 多卡模式（70）：中心配置由 `controller/center_config.py` 每 `CONFIG_TTL_S`（默认 60s）从 `GET /api/cluster/config` 拉取 `domains.PADDLEOCR` 的 `models.vl/v6.gpus` 或域级 `gpus`，兼容字符串/整数 `epoch`，只接受非负整数、去重且本机 `cards.json` 存在的卡；失败保留 last-known-good 并记录 `last_error`。`/etc/paddleocr/cards.json` 必须 **0600**（控制器以 `O_NOFOLLOW` 校验权限/大小 ≤64KB），定义 `front.vl/v6.listen` 与每张卡的 `containers` / `health_urls` / `upstream`。
- 租约后清卡（`controller/card_cleanup.py::CardCleaner`）：多卡与 legacy 模式拿到租约后、启动任何容器前读取目标物理 GPU 已用显存；超过 `gpu_free_mb_threshold`（默认 1024 MiB）时调用 `PADDLEOCR_CTRL_CARD_CLEANUP_URL`（70/71 为 ImageHub `https://127.0.0.1:5569/api/internal/image/release`，`X-Node-Token` 读取 0600 token 文件，CA 一次性安全加载为 SSLContext、禁重定向）清空分配的 GPU，轮询至显存达标才加载模型；清卡失败/超时/取消/期间租约过期不启动容器并释放刚拿到租约（404/409 视为已释放；真实失败 fail-closed：多卡该卡 `error` 且整体 `degraded`，legacy 保留 lease 进入 `error`）。已持有租约卡上加载 VL/v6 第二引擎不重复清卡；未配置清卡 URL 时 GPU 空闲可通过、被占用按 `card_occupied_no_cleaner` 拒绝加载并忽略遗留 CA/超时环境变量。
- 多卡租约为每卡一份中心域级 GPU 组租约：`gpus:[gpu]`、`workers:1`、`group_id=grp-` + `sha256(json.dumps(["PADDLEOCR", sorted(gpus)], ensure_ascii=False, separators=(",", ":")))[:40]`（`controller/center_config.py`）；VL/v6 共卡共享同一 `lease_id/epoch`。每卡最多 1 VL + 1 v6；**整卡**两引擎均无 active/proxy/加载/等待且空闲满 `IDLE_GRACE_S`（上限 300，70/71 配 15）→ 先停 v6 再逆序停 VL 全部容器 → Agent 确认 `gpu_used_mb<=1024` → 整组 release（不带 gpus）；停止/显存确认/release 失败保留租约并指数退避留入残余租约队列持续重试直到最终退租（404/409/410/Conflict 视为释放）；某卡失败只影响该卡，其它卡独立；`shutdown` 统一停止全部卡容器并释放残余租约。热退租（`PADDLEOCR_CTRL_WARM_RELEASE=1`，默认关）时整卡空闲满 `IDLE_GRACE_S` 只调用中心 `/api/cluster/lease/release`，不停容器/不查显存，成功后 `lease=None`、`lease_state=idle`、`warm=true`、slots 保持 ready 并停止续租（失败恢复 held 退避重试）；工作卡绝不 warm/release。同域 placement/adopt/ensure 仅在 `domain=PADDLEOCR + group_id + [gpu]` 完全一致且 warm 容器 running/健康时跳过 CardCleaner/不重启复用容器，用新 `lease_id/epoch` 重绑；不匹配/不健康/外部 stop 时 PA 自行停旧 warm 容器并冷加载；支持单引擎 ready 时另一引擎并发 co-location 加载；tick 批量快照+并发健康探测（5s 间隔、两次失败）清 stale warm；yield/开关关闭/配置变化回滚清理；startup 清虚假 warm。
- Aster PA placement/adopt（`controller/lease.py`、`multicard.py`、`pa_ingress.py`）：`PADDLEOCR_CTRL_INGRESS_LISTEN=127.0.0.1:5562` 启动本机 ingress（替代 Aster gateway），`POST /layout-parsing`(vl) / `POST /ocr`(v6) 校验 `X-Aster-Placement-*` 头 → `POST /api/cluster/lease/adopt`（严格 9 字段、`X-Agent-Token`、canonical `lease_shape` 校验、adopt 前拒绝返回严格 not_admitted、adopt 成功后失败普通错误）→ 绑定指定卡 adopt 租约（同卡已有同 lease 直接复用，不重复清卡）→ 加载/排队目标引擎 → 流式转发。`stopping/releasing/cleaning/error` 阶段新 placement 在中心 adopt 前直接拒绝；宽限期/held 内新请求可取消空闲停止并复用；慢 adopt 用 `adopting_inflight` 阻止 tick 停止/退租。非 placement 直连兼容旧 ensure/touch。
- 模型级心跳（`controller/pa_heartbeat.py`，默认 5s 绝对节拍）：POST `/api/cluster/lease/heartbeat`，`domain=PADDLEOCR`、`lease_id=""`、`epoch=0`、`active_jobs/queue_depth/oldest_wait_s/loaded_models/gpu_usage/models[]`；每允许卡的 vl/v6 各一条（同卡同 `group_id`、`workers=1`、严格 bool `available/loaded`、`actual_gpus=[gpu]`（loaded）或 `[]`、`placement_adopt=1/center_placement=1`）；失败脱敏不影响主流程。
- ingress `/health` 保留 `ok/gateway/domain/lifecycle_owner=paddleocr-controller/lease_management=false/container_management=false/controller{ok,state}/engines{vl,v6}/engines_state=known/serving/waiting/oldest_wait_s`，兼容节点 BFF 观测与 owner 探测；不暴露 lease/token/详细错误。
- 让路 `yield_leases`（Aster 0.40.24）：心跳成功响应顶层列表按 server_id/domain/group_id/gpus/lease_id/epoch 匹配本卡时置 yielded：新 placement 在 adopt 前返回严格 not_admitted（不调用中心）、direct ensure 不新加载；已有在途/已接单排队继续完成；心跳 vl/v6 两行 available=false、loaded/active/queue/oldest_wait_s 真实；vl/v6 引用归零后沿用整卡 15s→停容器→显存≤1024→整组 release（失败持续重试），释放前保持不可用，空/不含本组响应且本地空闲（无租约/idle/无 pending/容器停止）后清除恢复；缺失字段保持状态并清陈旧错误；FrontProxy 用内部 `X-PA-Internal-Request-Id` 绑定 ensure 预约，yield 后新请求不会落到 yielded 卡。
- `FrontProxy`（`controller/front_proxy.py`）在 `cards.json` 的 `front.vl`（70 为 `127.0.0.1:7862`）和 `front.v6`（`127.0.0.1:5561`）上监听回环 HTTP，按引擎选已加载且未满容量实例（最少 active 优先）流式转发到实例 `upstream`；无实例最多等 5 秒后返回 503 `engine_not_loaded`。只允许回环 `http://` upstream 和 origin-form 路径。
- 70（ai01）部署：`PADDLEOCR_CTRL_MULTICARD=1`，6 个按卡容器 `paddle-vlm-server-0/1`、`paddle-vl18-0/1`、`paddleocr-gpu-0/1` 预创建且 `RestartPolicy=no`；内部端口 VL `17862/17863`、vLLM `18118/18119`、v6 `15561/15562`。因 Agent manifest 不含每卡容器名，70 设 `PADDLEOCR_CTRL_CONTAINER_BACKEND=docker`（容器启停走本机 Docker CLI），GPU 查询仍走 Agent，并配置 `PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS=192.168.0.70`。70 使用默认 `PADDLEOCR_CTRL_GPU_FREE_MB_THRESHOLD=1024`，VL vLLM `gpu-memory-utilization: 0.4`；清卡配置 `CARD_CLEANUP_URL=https://127.0.0.1:5569/api/internal/image/release`、`CARD_CLEANUP_TOKEN_FILE=/etc/paddleocr/imagehub_node.token`（0600）、`CARD_CLEANUP_CA_FILE=/etc/imagehub/tls/imagehub.crt`、超时/等待 30s。租约后调用 ImageHub 释放接口清空分配的 GPU，不再靠调高阈值与 ComfyUI 共存。
- 70/71 当前部署均为控制器 0.4.2 多卡模式（**热退租已开启：`PADDLEOCR_CTRL_WARM_RELEASE=1`**，env 备份 `.bak-20261221-warm`）：`IDLE_GRACE_S=15`、`INGRESS_LISTEN=127.0.0.1:5562`、`CONTAINER_BACKEND=docker`；原 Aster `paddleocr-gateway.service` 已停用禁用，由控制器 ingress 监听 5562。70 `cards.json` front vl `127.0.0.1:7862` / v6 `127.0.0.1:5561`，卡0/1 容器 `paddle-vlm-server-0/1`、`paddle-vl18-0/1`、`paddleocr-gpu-0/1`（内部 17862/17863、18118/18119、15561/15562）；71 `cards.json` 仅卡0（旧容器 `paddle-vlm-server`/`paddle-vl18` 8118/7862、`paddleocr-gpu` 5561），front 用空闲端口 vl `127.0.0.1:7863` / v6 `127.0.0.1:5563`，legacy watchdog timer 已停用禁用。
- Aster 0.40.24 收口状态（详见外部文档《PaddleOCR 接入 Aster 0.40.21：节点侧改造与 Aster 侧待配合事项》§16）：50 `/paddleocr/*` 需 Aster API Key（08 使用专用 user key `paddleocr-ui-08`）；70/71 已恢复官方签名清单（0.40.24 含 `proxy_ports` 5562、Agent 0.7.4、`AUTO_UPDATE=1`）；节点 BFF drop-in 已切换为正式 `IMAGEHUB_NODE_OBSERVE_SKIP_DOMAINS=PADDLEOCR`；Aster 0.40.23+ 大文件/超时链路已放开（nginx/Agent/spool 无固定大小上限，长超时）；PA 仍可按需协调 `>3600s` VL 时调大 ingress/中心上游超时。
- `/health` 免鉴权且只返回状态/每引擎摘要（多卡下 `engines.vl/v6` 任一实例 loaded 即 ready）及无敏感信息的 `release_scoped` 能力布尔（仅多卡 service 提供 `release_scoped` 时为 true，legacy 为 false），不暴露 lease_id/server_id/gpus/operation/详细错误；完整信息（多卡含 `cards`/`leases`/`config`）只在鉴权 `/status`。多卡 `/release` 支持 `{"force": false, "gpus": [0]}` scoped 清理：仅停目标 GPU warm 空闲容器并确认显存 ≤阈值后返回 `200 {"status":"completed","scoped":true,"gpus":[...]}`（不调用中心 lease release）；busy/in-progress 返回 `409 busy/active` 或 `release_conflict/release_in_progress` 且零修改；清理/显存失败 `503 release_failed/cleanup_failed`；无 gpus 旧调用兼容停全部 warm（任何工作卡返回 409 不清理）；非目标 GPU 完全不动。
- 71 已统一切换为多卡控制器（`MULTICARD=1`、单卡0、`group_id=grp-be1ec…`）；legacy `ControllerService` 代码保留兼容（`MULTICARD=0` 时启用，不装配 ingress/heartbeat/adopt）。
- 已知限制：多卡 `/warmup` 仍返回 503 `unsupported_operation`（`/release` 自 0.4.2 起支持 warm/scoped 清理）；各卡容器由部署预创建；当前大 PDF base64 / 长 VL 请求受 Aster/Agent 64MiB/900s 常量限制；Aster 签名清单与 BFF 心跳改造完成前 Agent 5562 白名单为临时本地配置。
- 控制器测试：`python -m unittest discover -s controller/tests -t . -v`（当前 **708** 项）；后端 `python -m unittest discover -s backend/tests -q`（当前 **139** 项，1 skip；含 WebUI `OCR_API_KEY`/`MINERU_API_KEY`/HTTPS origin 白名单/禁重定向/50 MinerU 全局对象与 ZIP 安全解压/API 任务 retention）。中心配置拉取与按需加载/清卡流程说明见 `docs/PaddleOCR多卡控制器-中心配置拉取与按需加载流程.md`；PA placement/adopt 设计见 `docs/superpowers/specs/2026-12-19-paddleocr-aster-pa-placement-adopt-design.md`；部署验证见 `docs/superpowers/2026-12-19-PaddleOCR-PA接入50验证记录.md`；设计、计划、70 验证与旧部署记录见 `docs/superpowers/specs/2026-12-16-paddleocr-multicard-controller-design.md`、`docs/superpowers/plans/2026-12-16-paddleocr-multicard-controller.md`、`docs/superpowers/2026-12-17-PaddleOCR多卡70验证记录.md`、`docs/superpowers/2026-12-12-域控制器验证记录.md`。
