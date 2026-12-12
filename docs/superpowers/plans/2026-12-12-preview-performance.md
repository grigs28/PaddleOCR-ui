# 原文件与长结果预览性能实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 原文件首屏不再等待识别结果，DOC/DOCX 可异步生成并缓存 PDF 预览，长 Markdown 首屏分批显示。

**Architecture:** 保持现有 FastAPI/Vue/PDF.js 体系。任务元数据与重结果拆分请求，Office 预览由进程内单飞服务原子生成缓存，legacy Markdown 按块边界逐段消毒和挂载。

**Tech Stack:** FastAPI、SQLAlchemy async、asyncio、LibreOffice、Vue 3、Pinia、Axios、PDF.js 5.6.205、MarkdownIt、DOMPurify、Node test、Python unittest。

**Spec:** `docs/superpowers/specs/2026-12-12-preview-performance-design.md`

## Global Constraints

- 不改变外部 OCR API、现有任务详情默认行为、结果下载、权限和强制 OCR 语义。
- 不新增数据库字段、组件库或运行时第三方依赖。
- 原文件加载不得等待重结果；Office GET preview 绝不同步转换。
- DOC/DOCX 转换每 task 单飞、全局并发 1、原子发布，失败不泄露路径/stderr。
- PDF 只渲染当前页，并同时设置 `disableAutoFetch:true`、`disableStream:true`。
- 长 Markdown 仅在 legacy 且超过 200,000 字符时分段；所有 HTML 继续消毒。
- 每任务独立审查、测试、push、部署 08、写 NOTICE/CHANGELOG/验证记录；不合并 master，不修改 Aster/MinerU。

## Review Focus

- 快速 A→B 选择：两个请求和 Office 轮询都必须取消/防串，旧响应不能覆盖新任务；由 Task 1/2 测试。
- 越权与旧客户端：轻量/结果/预览端点都执行任务归属过滤，旧详情默认响应不变；由 Task 1/2 后端测试。
- 转换失败和重启：不能发布部分 PDF，进程内状态丢失后可重新 ensure，已有缓存直接 ready；由 Task 2 测试。
- Markdown 块边界：表格、代码围栏和单个超大块不能被截断，所有分段继续消毒；由 Task 3 测试。
- Range 回退：生产必须看到 206，不得只凭设置参数声称按需下载；由 Task 1/2 生产验证。

---

### Task 1：原文件优先、结果独立请求与 PDF Range（1.5.5）

**Files:**
- Modify: `backend/api/ocr_router.py`
- Modify: `frontend/src/stores/task.js`
- Modify: `frontend/src/components/PdfViewer.vue`
- Modify: `frontend/src/components/MarkdownPreview.vue`
- Modify: `frontend/src/views/TaskWorkspace.vue`
- Create: `frontend/src/utils/pdfDocumentOptions.js`
- Test: `backend/tests/test_task_result_api.py`
- Test: `frontend/tests/taskStore.test.js`
- Test: `frontend/tests/pdfDocumentOptions.test.js`
- Docs: `CHANGELOG.md`、`NOTICE`、`docs/superpowers/2026-12-12-预览性能验证记录.md`

**Interfaces:**
- `GET /api/v1/tasks/{id}?include_results=false -> {task, result:'', result_json:'', ppocr_data:null}`
- `GET /api/v1/tasks/{id}/result -> {result, result_json, ppocr_data}`
- `createPdfDocumentOptions({url, assetBase}) -> DocumentInitParameters`

- [ ] **Step 1：先写失败测试。** 固定重结果 Promise，断言 PDF preview 在结果返回前已经设置；覆盖 abort、结果失败不清原文件、旧详情默认读取和轻量详情不读文件；断言 PDF 两个加载参数为 true。
- [ ] **Step 2：运行测试确认失败。** 前端 `node --test frontend/tests/*.test.js`；后端 `python -m unittest discover -s backend/tests -v`。
- [ ] **Step 3：实现后端兼容拆分。** 抽取任务结果读取函数并用 `asyncio.to_thread` 调用，增加 `include_results` 与 `/result`，复用同一任务查询和权限。
- [ ] **Step 4：实现前端独立请求。** 从 `activeTasks` 立即填元数据和预览；新增独立结果 action，轻量响应只写 task，结果响应只写结果字段，绝不动 currentPage/activeBlockKey/selectedPreview。`selectionLoading` 只表示元数据，新增 `resultLoading/resultError`；AbortController 只在新选择/清空时取消，工作区重挂载时 `restoreFromApi` 必须能恢复未完成结果。结果晚到不得重置用户已选页签：页签点击记录用户选择，只有 taskId/engine/mode 改变才重置默认页签。保留 VL/PP 双向联动和 MinerU 现有普通展示。
- [ ] **Step 5：实现 PDF 参数工具并接入 PdfViewer。** 固定保留 `cMapUrl/standardFontDataUrl/wasmUrl/cMapPacked:true` 和所有销毁逻辑；补“结果先到、元数据后到”、结果到达后 currentPage/activeBlockKey 不变、重挂载恢复和 MinerU 不启用 overlay 的测试。
- [ ] **Step 6：完整验证。** 前端、后端和 `npm run build` 全部通过；独立审查无 Critical/Important。
- [ ] **Step 7：发布 1.5.5。** 更新文档，提交并 push；构建版本镜像，检查活跃任务后部署 08，验证健康、版本、容器测试和真实 Range 206；记录回滚。

### Task 2：DOC/DOCX 异步预览缓存与状态 UI（1.5.6）

**Files:**
- Create: `backend/services/preview_service.py`
- Modify: `backend/main.py`
- Modify: `backend/config.py`
- Modify: `backend/api/admin_settings_router.py`
- Modify: `backend/services/doc_converter.py`
- Modify: `backend/api/file_router.py`
- Modify: `backend/services/task_engine.py`
- Modify: `frontend/src/stores/task.js`
- Modify: `frontend/src/components/FilePreview.vue`
- Test: `backend/tests/test_preview_service.py`
- Test: `frontend/tests/taskStore.test.js`
- Docs: `CHANGELOG.md`、`NOTICE`、`CLAUDE.md`、`docs/superpowers/2026-12-12-预览性能验证记录.md`

**Interfaces:**
- `POST /api/v1/files/{id}/preview/ensure`
- `GET /api/v1/files/{id}/preview/status -> {status,type?,url?,error?}`
- `GET /api/v1/files/{id}/preview` 对 ready Office 返回 PDF FileResponse。
- 前端 Office 状态：`idle/running/ready/failed/unsupported`。

- [ ] **Step 1：先写失败测试。** 覆盖单飞、全局并发、失败重试、原子发布、缓存复用、权限、未 ready 409；前端固定 DOCX 类型和防串场景。
- [ ] **Step 2：运行测试确认失败。**
- [ ] **Step 3：实现 preview service。** 只管理 DOC/DOCX，缓存 `.preview/preview.pdf`，兼容既有 `<basename>.pdf`，ZIP/批下载排除 `.preview`。使用 `convert_to_pdf(timeout_seconds=...)`、独立临时目录、每 task 单飞和全局 semaphore 1；preview 独立配置 180 秒并加入在线配置白名单。服务提供 start/shutdown 并接入 lifespan，跟踪任务、取消并 kill 子进程、清理 profile/temp；发布前校验非空和 `%PDF`。priority=1 不预热，ensure 只允许 completed，用户 ensure 优先于预热。
- [ ] **Step 4：实现 API 和任务产物保留。** ensure/status/GET 使用同一权限；MinerU/PP 保存 Office 转换 PDF，Office 直转完成后后台预热，不延迟任务完成。
- [ ] **Step 5：实现 Office 状态 UI。** 状态、ensure、有界轮询统一放 store，组件只渲染；工作区卸载停轮询，返回时 restore 能恢复，idle 自动重新 ensure。新增 `GET /api/v1/files/{id}/original` 供失败态下载原文件；ready 后复用 PdfViewer。
- [ ] **Step 6：完整验证与独立审查。** 前端、后端、构建和真实 LibreOffice 样本测试通过。
- [ ] **Step 7：发布 1.5.6。** 更新文档，提交 push，部署 08；使用新上传的 DOCX 测试任务实测首次转换、缓存复用、206 和转换期间结果可读；原13097已被硬删除，不恢复、不伪造复验，记录新样本页数和回滚。

### Task 3：legacy 长 Markdown 分块首屏（1.5.7）

**Files:**
- Create: `frontend/src/utils/markdownChunks.js`
- Modify: `frontend/src/components/MarkdownPreview.vue`
- Modify: `frontend/src/style.css`（如 scoped 样式不足）
- Test: `frontend/tests/markdownChunks.test.js`
- Test: `frontend/tests/markdownPreview.test.js` 或真实浏览器脚本
- Docs: `CHANGELOG.md`、`NOTICE`、`docs/superpowers/2026-12-12-预览性能验证记录.md`

**Interfaces:**
- `splitMarkdownSource(md, source, {threshold=200000, chunkSize=50000}) -> string[]`
- 小结果返回 `[source]`；空结果返回 `[]` 或组件现有空态，不能伪造内容。

- [ ] **Step 1：先写失败测试。** 覆盖阈值、表格/围栏/HTML 块边界、单个超大块、内容无丢失无重复、恶意 HTML 每段消毒和切换取消。
- [ ] **Step 2：运行测试确认失败。**
- [ ] **Step 3：实现按 token.map 分块。** 只在顶层块边界按原始行区间切分，保留块间空行，不先整篇 `md.render`；整篇解析收集 `env.references`，每段渲染传入同一 references，覆盖跨段引用链接；按 result 缓存源分段，调度取消键包含 taskId+viewMode+result 版本。
- [ ] **Step 4：实现逐段挂载。** 仅 `viewMode==='md' && mode==='legacy' && result.length>200000` 启用；首段后立即调度后续段，rAF/timeout 可取消；首屏外段使用 content-visibility 和 contain-intrinsic-size；大 VL/PP 结果仍只渲染当前页块且不产生分块 DOM。
- [ ] **Step 5：完整验证与独立审查。** 全部前端/后端测试、构建、真实浏览器首屏与最终完整性、复制和 XSS 回归通过。
- [ ] **Step 6：发布 1.5.7。** 更新文档，提交 push，部署 08；使用任务 13097 验证原文件与结果首屏，记录实测和未验证边界；继续 Task 4。

### Task 4：MinerU 0–1000 坐标与块级双向联动（1.5.8）

**Files:**
- Modify: `frontend/src/utils/ocrResult.js`
- Modify: `frontend/src/utils/pdfGeometry.js`
- Modify: `frontend/src/views/TaskWorkspace.vue`
- Modify: `frontend/src/components/MarkdownPreview.vue`
- Test: `frontend/tests/ocrResult.test.js`
- Test: `frontend/tests/pdfGeometry.test.js`
- Test: 真实浏览器 MinerU 联动脚本
- Docs: `CHANGELOG.md`、`NOTICE`、`CLAUDE.md`、`docs/superpowers/2026-12-12-预览性能验证记录.md`

**Interfaces:**
- MinerU page 增加 `coordinateSpace:'mineru-1000'`。
- `pageOverlayBlocks` 对该空间以 1000×1000 为坐标分母；其他引擎逻辑不变。

- [ ] **Step 1：先写失败测试。** 覆盖 MinerU 0/1000 边界、非法/越界 bbox、跳页/空页、table_body、PDF/文本双向 key、旋转和缩放不影响百分比；无 page_idx 继续 legacy。
- [ ] **Step 2：运行测试确认失败。**
- [ ] **Step 3：标记 MinerU 坐标空间并实现几何转换。** 不套用 VL 像素或 PP 四点框；无法定位的块不生成热点。
- [ ] **Step 4：开放 MinerU 块视图和 PDF overlay。** 复用同一 scopedPages、currentPage、activeBlockKey、syncSource，保持 VL/PP 和 legacy Markdown 行为不变。
- [ ] **Step 5：完整验证与独立审查。** 全部测试、构建和真实 content_list+PDF 样本双向点击、坐标、跳转、居中、跨任务防串通过；旋转真实样本缺失时明确记录。
- [ ] **Step 6：发布 1.5.8。** 更新文档，提交 push，部署 08，验证生产健康、版本、容器测试与 MinerU 联动；最终全分支审查。
