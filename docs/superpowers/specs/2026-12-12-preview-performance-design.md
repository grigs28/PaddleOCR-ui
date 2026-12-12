# 原文件与长结果预览性能设计

日期：2026-12-12  
分支：`feature/preview-performance`

## 背景与目标

当前 PDF.js 只渲染当前页，但任务选中后必须等完整任务详情（Markdown、raw JSON、PP 坐标）返回才创建原文件 URL；DOC/DOCX 则完全没有原文件预览链路。生产样本任务 13097 为 190 页 DOCX，Office 直转 6 秒完成，但没有预览 PDF；诊断性 LibreOffice 转换耗时 26.115 秒，产物约 3.68MB。其 Markdown 约 47 万字、53 个表格，整篇消毒和 DOM 构建会阻塞主线程。

目标：

1. 原文件请求与识别结果加载解耦，点击任务后立即启动可用预览。
2. DOC/DOCX 使用 LibreOffice 转 PDF 并持久缓存，首次生成有真实状态，后续直接复用。
3. PDF.js 保留单页 canvas，同时关闭后续数据预取，使用服务器 Range。
4. 长 legacy Markdown 首屏先显示，后续块分批追加，保持复制、下载和消毒语义。

## 非目标与约束

- 不改变外部 OCR 请求、三引擎结果结构、强制 OCR 和 exactdoc 语义。
- 不使用 Mammoth/docx-preview 建立第二套版式、分页或坐标体系。
- 不引入数据库字段、新组件库或新的运行时第三方依赖。
- 不在预览 GET 请求中同步执行 LibreOffice；转换必须异步、单飞、限量并原子发布缓存。
- 不改变现有 `GET /api/v1/tasks/{id}` 默认响应；兼容性参数或新增内部端点必须保持旧客户端行为。
- 保留现有 Cookie/API Key 权限、任务归属校验、单 worker 约束和完整结果下载。
- 每个任务独立审查、测试、push、部署 08、更新 NOTICE/CHANGELOG 和验证记录；不合并 master，不修改 Aster/MinerU。

## 方案比较

### 方案 A：只在现有组件里调整请求顺序

优点是改动小；但 DOCX 仍无预览，单 worker 仍会被完整结果读取阻塞，不能满足根因修复。

### 方案 B：客户端直接渲染 DOCX

首次无需 LibreOffice，但 190 页复杂文档仍会形成大量 DOM；分页、版式和 PDF 块级联动无法统一，不采用。

### 方案 C：轻量元数据 + 独立结果请求 + 缓存 PDF + 分批 Markdown

原文件、结果和 Office 转换各自独立；已有 PDF.js、FileResponse Range、LibreOffice 和权限体系均可复用。首次 DOCX 转换仍需完整排版，因此通过任务完成后的后台预热和明确状态消除误导，后续访问直接读取缓存。采用本方案。

## Task 1：原文件优先与 PDF 按需加载（1.5.5）

### 后端契约

- `GET /api/v1/tasks/{id}?include_results=false`：只查询并返回任务元数据，结果字段保持空值，不读取结果目录。
- `GET /api/v1/tasks/{id}/result`：使用与现有详情相同的认证和归属过滤，只返回 `result/result_json/ppocr_data`。
- 现有 `GET /api/v1/tasks/{id}` 默认 `include_results=true`，响应和行为不变。
- 结果文件读取移到 `asyncio.to_thread`，避免单 worker 事件循环被大文件同步读取和 JSON 解析阻塞；读取函数不得跨请求共享可变缓存。

### 前端行为

- 选择任务时先使用 `activeTasks` 中已有元数据填充 `selectedTask`，立即为 PDF/图片创建 `selectedPreview`。
- 轻量元数据和重结果使用独立请求，均受现有 `_selectionSeq` 防串；新增 `AbortController`，切换/清空任务时取消旧请求。
- 元数据失败按现有选择失败处理；结果失败只显示结果加载失败，不清空已经可用的原文件。
- 同任务完成刷新保留阅读状态；新任务仍完整重置页码、活动块和结果。
- PDF.js `getDocument` 使用 `disableAutoFetch:true`、`disableStream:true`，保留 cMap、standard fonts、wasm、错误恢复和单页渲染。

### 验收

- 在重结果 Promise 未 resolve 时，PDF 预览 URL 已存在。
- A→B 快速切换时旧请求被 abort，迟到响应仍不能覆盖 B。
- 默认旧详情仍读取结果；轻量详情不触碰结果文件；结果端点无越权。
- 生产 Range 请求返回 206，原文件请求不再等待结果端点完成。

## Task 2：Office 原文件预览缓存（1.5.6）

### 缓存与服务

新增独立 `backend/services/preview_service.py`，仅管理 DOC/DOCX：

- 固定缓存为 `result_dir/.preview/preview.pdf`，ZIP与批下载排除`.preview`；同时兼容查找 VL 已保留的 `<源文件basename>.pdf`。
- MinerU/PP-OCRv6 的 Office 转换 PDF 在删除临时文件前保存到结果目录；Office 直转完成后后台预热缓存。
- 每 task 单飞，全局转换并发 1；复用 `convert_to_pdf(timeout_seconds=...)` 的独立 LibreOffice profile；预览独立配置`office_preview_timeout=180`并加入在线配置白名单。
- 服务提供start/shutdown并接入lifespan，跟踪派生任务；取消/超时必须kill子进程并清理profile和临时目录。priority=1不预热，ensure只允许completed，用户ensure优先于后台预热。
- 输出到结果目录内独立临时目录，转换成功后 `os.replace` 原子发布；失败不留下可被误认为 ready 的 PDF。
- 状态仅存进程内，不新增数据库字段；进程重启后缓存仍在，未完成任务可由用户重新 ensure。
- 状态错误只暴露稳定错误码，不返回命令、路径或 LibreOffice stderr。

### API 契约

- `POST /api/v1/files/{id}/preview/ensure`：同一任务归属校验；ready 返回 200，新建或正在转换返回 202，不支持返回 409。
- `GET /api/v1/files/{id}/preview/status`：返回 `idle/running/ready/failed/unsupported`；ready 时包含 `type:'pdf'` 和现有 preview URL。
- 现有 `GET /api/v1/files/{id}/preview`：原生 PDF/图片行为不变；DOC/DOCX ready 时以 `application/pdf` 返回缓存 FileResponse，未 ready 返回 409，绝不同步转换。
- 所有端点沿用 `_get_user_id_and_role`，普通用户只能访问自己的任务。

### 前端行为

- DOC/DOCX 使用 `type:'office'` 预览状态；状态、ensure、有界轮询统一放store，`FilePreview`只渲染；工作区卸载停止轮询，返回时restore可恢复，idle自动重新ensure。
- running 显示“首次生成可能需要几十秒，识别结果可先行查看”；failed 显示重试和下载原文件入口；新增`GET /api/v1/files/{id}/original`提供真实原文件；ready 后才挂载 PDF.js。
- 不让 Office 状态请求阻塞右侧结果，也不把异步组件 30 秒超时误当文件转换超时。

### 验收

- 同任务并发 ensure 只启动一次转换；失败可重试；临时文件不会作为完整 PDF 提供。
- 未授权用户不能 ensure、查询状态或读取缓存。
- 生产任务 13097 可生成并显示 190 页 PDF；第二次 ensure 直接 ready，不再次转换；Range 返回 206。
- 转换期间识别结果可阅读，切换任务后无旧状态覆盖或后台轮询泄漏。

## Task 3：长 Markdown 分批渲染（1.5.7）

- 仅对 `mode='legacy'` 且源文本超过 200,000 字符的 Markdown 启用；VL/PP 当前页块和 PP 文字层保持原实现。
- 使用 MarkdownIt block token 的 `map` 按顶层块边界分段，目标每段不超过约 50,000 源字符；单个超大块保持完整，不能切断表格、代码围栏或 HTML 块。
- 首帧只渲染和消毒第一段；后续段通过 `requestAnimationFrame`（无 rAF 环境用 timeout）逐段追加，切换任务/页签时使旧调度失效。
- 每段独立经过现有 `sanitizeHtml`；首屏之外的段使用 `content-visibility:auto` 与 `contain-intrinsic-size:auto ...`，不应用到首段。
- 复制仍使用原始完整 Markdown，下载不变；不缓存未消毒 HTML，不伪造分页。

### 验收

- 表格、围栏代码、行内图片和恶意 HTML 跨段语义不漂移。
- 首段立即包含开头内容且不含结尾标记；调度结束后完整内容恰好出现一次。
- 快速切换任务后旧段不追加；纯文本/JSON/块视图不触发长 Markdown 调度。
- 用任务 13097 的真实结果验证首屏和完整展开，记录真实浏览器耗时与未验证边界。

## Task 4：MinerU 块级双向联动（1.5.8）

用户明确追加 MinerU 联动，取代此前“MinerU 仅普通展示”的范围限制。

- 复用 `normalizeMineru` 的 `page_idx` 分组、空页保留和块 key；为 MinerU 页明确标记 `coordinateSpace:'mineru-1000'`。
- MinerU bbox `[xmin,ymin,xmax,ymax]` 按 `1000×1000` 归一化坐标空间转换为百分比矩形，不把 0–1000 数值误当 VL 像素或 PP 四点框。
- `pageOverlayBlocks` 对该坐标空间直接使用 1000 为分母；非法、零面积、越界 bbox 不生成热点。页面显示尺寸和缩放只影响 canvas，不影响百分比位置。
- 开放 MinerU 块视图和 PDF overlay，复用 VL 的 PDF↔文本双向点击、高亮、跳页和 bbox 中心定位；PP 文字层不变。
- MinerU `text/table_body` 等内容经现有 MarkdownIt + DOMPurify；无可靠 `page_idx` 时继续 legacy，无 bbox 的块只显示内容，不伪造定位。
- 真实样本核对原生 PDF 与旋转 PDF 的页方向；若样本没有可靠坐标或旋转映射无法确认，相关页不开启热点并明确记录，不能用“点到了错误位置”冒充完成。
- 外部 OCR API、MinerU 服务、调度、结果下载不变；不修改 MinerU 域。

### 验收

- 0/1000 边界、越界、缺 bbox、跳页/空页、旋转页和页面缩放测试。
- PDF 点击块定位右侧，右侧块点击跳 PDF 并居中；跨任务 key 不串色。
- 至少一个真实 MinerU content_list + PDF 样本做坐标与双向点击验证；无旋转真实样本时明确记录仅合成覆盖。

## 发布与回滚

- 版本依次为 1.5.5、1.5.6、1.5.7、1.5.8；每步构建带版本号镜像并保留上一镜像作为回滚。
- 部署前检查活跃任务和预览转换，避免重启打断用户任务；生产健康、版本和容器内回归均通过后才记录完成。
- 根目录 `static/` 是开发机旧构建，不作为生产行为证据；生产以镜像 `/app/static` 为准。
- 真实 SSO/OOS 回调、其他浏览器、复杂损坏 DOCX、加密 PDF 不在本计划验证范围内，需明确记录。
