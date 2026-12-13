# 新建解析整页与文字提亮实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 左栏只留任务队列，顶栏“新建解析”打开一整页上传与参数页；深色文字整体提亮为主文字纯白。

**Architecture:** 工作台内部用 upload store 的 `parseOpen` 切换“队列视图 / 解析页”，不新增路由，保留 WebSocket 与阅读状态；`UploadArea.vue` 重构为左侧上传、右侧参数的两栏整页；`startUpload()` 返回提交结果，页面据此返回队列并选中首个新任务。

**Tech Stack:** Vue 3、Pinia、Element Plus、Vite、node:test + jsdom、Python Playwright + 本机 Chrome。

**Spec:** `docs/superpowers/specs/2026-12-13-parse-page-design.md`

## Global Constraints

- 左栏只保留任务队列，不再挂载上传区；标题和折叠标签改为“任务队列”。
- 顶栏“＋ 新建解析”位于主题按钮左侧；点击切到工作台并打开解析页。
- 解析页整页在工作台内切换，不新增路由、不卸载工作台。
- 参数全部在右侧：引擎、PP-OCRv6、高精度、强制 OCR、合并/单页 PDF、导出格式、开始解析。
- 左右两侧“选择文件”共用同一 upload store，不维护第二套文件状态。
- 深色文字：`--ocr-text:#ffffff`、`--ocr-muted:#cfd9e8`、`--ocr-muted-weak:#b6c4d8`；浅色主题不变。
- 提交成功回队列并选中本次第一个任务；部分失败留在页面并保留失败文件。
- 不新增链接解析、不改 OCR API、任务模型、权限、上传规则、参数语义、中右栏联动。
- 不升级依赖、不改后端、不写入凭据/.env/token。
- 分支保持 `feature/preview-performance`，不合并 master。
- 每任务：实现 → 独立审查 → 前端全量测试 + 后端测试 → 生产构建 → push → 部署 08 冒烟 → CHANGELOG/NOTICE/验证记录。实现串行，审查/验证可并行。
- 版本从 `1.7.0` 起逐任务递增；08 部署前确认在途任务为 0。

## Review Focus

1. **解析页开关不丢状态**：打开/关闭解析页不能重置已选任务、页码、联动或 WebSocket；由 Task 3 的组件测试和浏览器覆盖。
2. **提交边界**：全部成功、部分失败、全部失败三种结果都要处理；失败文件不能丢。由 Task 4 的 store 测试与浏览器覆盖。
3. **参数唯一来源**：右侧参数必须直接绑定 upload store，不能出现第二套副本。由 Task 2 契约测试覆盖。
4. **文字层级**：提亮后主/次/弱文字仍可区分，状态色不被刷白，浅色主题无变化。由 Task 1 测试与最终浏览器覆盖。
5. **窄屏布局**：设置面板在窄屏落到上传区下方，无横向滚动。由 Task 2 样式契约与 Task 5 浏览器覆盖。

---

### Task 1: 深色文字提亮

**Files:**
- Modify: `frontend/src/style.css`（`html[data-theme='dark']` 文字 token）
- Modify: `frontend/tests/uiTheme.test.js`
- Modify: `CHANGELOG.md`（1.7.0）、`NOTICE`、验证记录
- Create: `docs/superpowers/2026-12-13-新建解析整页验证记录.md`

**Interfaces:**
- Consumes 现有 `--ocr-text`、`--ocr-muted`、`--ocr-muted-weak`。
- Produces 深色新值：`#ffffff`、`#cfd9e8`、`#b6c4d8`；浅色保持 `#16283f`、`#5d6b7e`、`#9aa7b4`。

- [ ] **Step 1: 写失败测试**：在 `uiTheme.test.js` 断言深色块三个文字 token 为新值，浅色三个值不变；断言深色状态色 token 未被改成白色。
- [ ] **Step 2: 运行确认失败**：`cd frontend && node --test tests/uiTheme.test.js`。
- [ ] **Step 3: 修改 `style.css`**：只改深色块三个 token，不改编排、状态色和浅色块。
- [ ] **Step 4: 全量测试与构建**：`node --test tests/*.test.js && npm run build`。
- [ ] **Step 5: 浏览器抽查**：深色下任务名、文件大小、耗时、提示文字 computed color 分别为 `rgb(255,255,255)`、`rgb(207,217,232)`、`rgb(182,196,216)`；浅色与 1.6.6 一致。
- [ ] **Step 6: 独立审查、提交、push、部署 1.7.0、更新 docs**。

---

### Task 2: 解析页两栏重构

**Files:**
- Modify: `frontend/src/components/UploadArea.vue`
- Create: `frontend/tests/parsePage.test.js`
- Modify: `CHANGELOG.md`（1.7.1）、`NOTICE`、验证记录

**Interfaces:**
- Consumes `useUploadStore()` 现有字段：`files`、`outputFormats`、`engine`、`highPrecision`、`forceOcr`、`mergePdf`、`singlePagePdf`、`ppocrv6Enabled`、`pendingFiles`、`hasCadFiles`、`hasMixedCadPdf`、`uploading`；动作 `addFiles`、`removeFile`、`toggleFormat`、`startUpload`、`setPpocrv6Enabled`、`fetchEngineCapabilities`。
- Produces 组件事件：
  - `close`：用户点击“返回任务队列”。
  - `submitted` 事件与提交结果 payload 留到 Task 4 接入，避免本任务引入占位数据。
- 组件根类名 `.ocr-parse-page`；左列 `.ocr-parse-main`；右列 `.ocr-parse-settings`。

- [ ] **Step 1: 写失败测试**：源码契约断言根布局含 `.ocr-parse-page`、`.ocr-parse-main`、`.ocr-parse-settings`；右侧含引擎、PP-OCRv6、高精度、强制 OCR、合并/单页 PDF、导出格式、开始解析；左侧含拖拽区和文件列表；不再有旧的纵向“吸底条 + 设置折叠”结构；`@media` 窄屏规则为单列。
- [ ] **Step 2: 运行确认失败**：`node --test tests/parsePage.test.js`。
- [ ] **Step 3: 重排模板**：根改为整页 grid；顶部返回按钮与标题；左列介绍、`el-upload` 拖拽区、混合格式错误、文件列表；右列文件摘要与“选择文件”、引擎、PP-OCRv6、高精度、强制 OCR、合并/单页、格式、提交。
- [ ] **Step 4: 右侧“选择文件”复用同一输入**：用一个隐藏 `<input type="file" multiple>` 或调用现有 upload 的输入，`change` 后走 `uploadStore.addFiles`；不得复制文件数组。
- [ ] **Step 5: 样式**：桌面 `grid-template-columns: minmax(0,1fr) 360px`；右列 sticky 提交；窄屏 `max-width: 1000px` 单列；沿用主题 token。
- [ ] **Step 6: 全量测试与构建**。
- [ ] **Step 7: 独立审查、提交、push、更新 docs**。本任务不改左栏挂载点，单独部署会在 280px 左栏内显示两栏页；**1.7.1 不单独部署**，等 Task 3 接入整页入口后随 1.7.2 发布。

---

### Task 3: 队列化左栏、顶栏入口与视图切换

**Files:**
- Modify: `frontend/src/stores/upload.js`
- Modify: `frontend/src/views/TaskWorkspace.vue`
- Modify: `frontend/src/views/MainView.vue`
- Create: `frontend/tests/parseEntry.test.js`
- Modify: `CHANGELOG.md`（1.7.2）、`NOTICE`、验证记录

**Interfaces:**
- upload store 新增：
  - `parseOpen: false`
  - `openParse()`：`parseOpen = true`
  - `closeParse()`：`parseOpen = false`
- `TaskWorkspace` 在 `parseOpen` 时渲染 `<UploadArea @close="uploadStore.closeParse()" />`，否则渲染现有三栏工作台。
- `onParseSubmitted(payload)` 与提交选中逻辑留到 Task 4 接入，本任务不引入未使用处理器。
- MainView 按钮：切到 `activeTab='workspace'` 后 `uploadStore.openParse()`。

- [ ] **Step 1: 写失败测试**：
  - upload store 的 `openParse/closeParse` 状态切换。
  - `TaskWorkspace.vue` 不再包含 `<UploadArea />` 于左栏，左栏标题为“任务队列”，存在 `parseOpen` 分支。
  - `MainView.vue` 顶栏含“新建解析”，点击处理器先切 workspace 再 `openParse`。
- [ ] **Step 2: 运行确认失败**：`node --test tests/parseEntry.test.js`。
- [ ] **Step 3: 实现 store 状态与动作**。
- [ ] **Step 4: 改 `TaskWorkspace.vue`**：删除左栏上传块；标题/折叠标签改“任务队列”；解析页作为整页分支，只接 `@close`；提交处理器留到 Task 4。
- [ ] **Step 5: 改 `MainView.vue`**：主题按钮左侧加入主按钮“＋ 新建解析”；无上传权限差异，所有登录用户可用。
- [ ] **Step 6: 全量测试与构建**。
- [ ] **Step 7: 浏览器验证**：打开/返回不丢选中任务；左栏无上传框；窄屏正常。
- [ ] **Step 8: 独立审查、提交、push、部署 1.7.2、更新 docs**。

---

### Task 4: 提交结果返回与部分失败

**Files:**
- Modify: `frontend/src/stores/upload.js`（`startUpload` 返回值）
- Modify: `frontend/src/components/UploadArea.vue`（提交后 emit）
- Modify: `frontend/tests/parseEntry.test.js` 或新增 `frontend/tests/parseSubmit.test.js`
- Modify: `CHANGELOG.md`（1.7.3）、`NOTICE`、验证记录

**Interfaces:**
- `startUpload()` 返回 `Promise<{ submitted: string[], failed: (string|number)[] }>`：
  - `submitted` 为成功创建的任务 ID；
  - `failed` 为失败文件的 `id`（数字，与 `removeFile(id)` 身份一致）；
  - 提交范围包含 `pending` 与上次失败的 `error` 文件，再次提交即重试失败项；
  - 混合 DWG/PDF 直接返回 `{ submitted: [], failed: [] }` 并保持现有错误提示。
- `UploadArea` 在 `startUpload()` 完成后 `emit('submitted', result)`；全部成功或部分成功都 emit，由 `TaskWorkspace` 决定关闭与选中。
- `onParseSubmitted` 规则（以已批准设计 §5.4 为准）：
  - `submitted.length > 0 && failed.length === 0`：关闭解析页并选中 `submitted[0]`；
  - 否则：保留解析页，失败文件可见且可直接再次提交重试。

- [ ] **Step 1: 写失败测试**：mock axios，构造 3 个文件，其中 1 个 POST 失败；断言返回 `submitted` 两个任务 ID、`failed` 一个文件 ID，失败文件保留在 `files`，成功文件移除；全部失败时 `submitted=[]`。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 修改 `startUpload()` 收集并返回结果**；保持现有上传与 `taskStore.addActiveTask` 行为。
- [ ] **Step 4: `UploadArea` submit 处理器等待结果并 emit**；部分失败显示错误，不自动关闭。
- [ ] **Step 5: `TaskWorkspace.onParseSubmitted`** 按上述规则关闭与选中；全部失败留在页面。
- [ ] **Step 6: 全量测试与构建**。
- [ ] **Step 7: 浏览器验证**：mock 全成功回队列并选中首个；mock 部分失败留在页面、失败文件可见；全部失败不返回；部分失败后再次提交失败项成功并回队列选中。
- [ ] **Step 8: 独立审查、提交、push、部署 1.7.3、更新 docs**。

---

### Task 5: 全量验收与发布收尾

**Files:**
- Modify: `docs/superpowers/2026-12-13-新建解析整页验证记录.md`
- Modify: `docs/superpowers/specs/2026-12-13-parse-page-design.md`（状态改“已实施”）
- Modify: `CLAUDE.md`（解析页与左栏约定、测试命令）
- Modify: `CHANGELOG.md`（1.7.4）、`NOTICE`

- [ ] **Step 1: 全量扫描**：确认左栏无上传区、无重复文件状态、无硬编码浅色残留。
- [ ] **Step 2: 自动化**：`cd frontend && node --test tests/*.test.js`；`npm run build`；`python -m unittest discover -s backend/tests -v`。
- [ ] **Step 3: 真实浏览器矩阵**：深色首次/浅色持久化；打开解析页；拖拽/选择文件；右侧参数；提交全成功/部分失败/全失败；返回不丢选中；窄屏单列；文字提亮 computed color；无横向滚动；控制台无意外错误。保存截图到 `/tmp/ocr-parse-final/`。
- [ ] **Step 4: 独立最终审查**，无未决 Critical/Important。
- [ ] **Step 5: 文档与版本**：验证记录、设计状态、CLAUDE.md、CHANGELOG 1.7.4、NOTICE。
- [ ] **Step 6: 提交、push、部署 1.7.4**：构建镜像、传输、`docker load`、tag latest、compose up；验证 `/health`、`/api/version`、首页深色与解析页可用；记录回滚镜像 `paddleocr-ui:1.6.6`。
- [ ] **Step 7: 收尾**：清理临时脚本与截图目录，确认工作区干净、分支保留、不合并 master。
