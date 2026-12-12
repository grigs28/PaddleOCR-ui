# 三栏 OCR 工作台与联动 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在不改变现有任务/结果/OCR 接口的前提下，把上传工作区重构为左队列、中 PDF、右 Markdown/JSON，并实现可靠的页码和块级联动。

**Architecture:** 现有任务详情继续提供 `result/result_json/ppocr_data`，前端适配器统一为页/块模型。PDF.js 使用单页受控渲染和坐标 overlay；Vue 组件通过 Pinia 中的当前页和活动块联动，无法映射的旧结果安全降级。

**Tech Stack:** Vue 3、Pinia、Element Plus、Vite、已有 pdfjs-dist 5.6.205、markdown-it、Node.js node:test。

**Spec:** `docs/superpowers/specs/2026-12-12-three-pane-workbench-design.md`。

## Global Constraints

- 不修改 `backend/api/ocr_router.py`、`backend/api/file_router.py` 或外部 OCR 服务接口。
- 不新增页级结果 API、`include_raw` 参数、结果图片端点或无鉴权静态路径。
- 保留 MainView 的文件管理、API 说明、管理员后台、SSO、版本日志和现有权限。
- 保留全部上传规则、队列批操作、WebSocket 单连接、Markdown/JSON/纯文本/PP-OCR 可视化。
- 不做连续双向滚动同步，不做 JSON 节点级定位，不用文本相似度伪造块关联。
- 只使用现有 `pdfjs-dist`，不引入 React、Tailwind 或新组件库。
- 当前分支 `feature/three-pane-workbench`；本计划完成版本为 1.4.0，不直接部署 08。
- 所有 git commit 末尾添加 `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## Review Focus

- 快速 A→B 切换且 A 后返回：预期只显示 B，由 Task 2 的 deferred Promise 测试覆盖。
- 空页、0/1 基页码、缺 bbox/页尺寸：预期不丢页、不报错、不画假高亮，由 Task 1 的适配器和几何测试覆盖。
- 缩放后坐标错位：预期使用原页坐标百分比换算，由 Task 1 几何测试和 Task 4 浏览器检查覆盖。
- 未打开 JSON 仍全量 `JSON.stringify`：预期只解析必要结构、按需格式化当前页，由 Task 5 的惰性计算检查覆盖。
- MinerU/旧结果缺页块映射：预期回到兼容结果视图，由 Task 1 的 malformed/legacy 测试和 Task 5 的降级检查覆盖。
- 大文档所有页 DOM/canvas 常驻：预期 PDF 仅一个当前页 canvas、PP-OCR 仅当前页，由 Task 4/5 的 DOM 检查覆盖。

---

### Task 1: 三引擎结果适配器与坐标几何

**Files:**
- Create: `frontend/src/utils/ocrResult.js`
- Create: `frontend/src/utils/pdfGeometry.js`
- Create: `frontend/tests/ocrResult.test.js`
- Create: `frontend/tests/pdfGeometry.test.js`

**Interfaces:**
- Produces: `normalizeOcrResult({ engine, resultJson, ppocrData }) -> { pages, mode, raw, error }`。
- `mode` 为 `'blocks' | 'lines' | 'legacy'`；页使用 1 基 `pageNumber`，块结构为 `{ key, label, content, bbox, quad, order, raw }`，页含 `{ pageNumber, width, height, blocks, raw }`。
- Produces: `bboxToPercentRect(bbox, pageWidth, pageHeight) -> { left, top, width, height } | null`，数值均为百分比数。
- Produces: `quadToBbox(quad) -> [xmin, ymin, xmax, ymax] | null`。

- [ ] **Step 1: 写 VL/PP-OCRv6 失败测试**

`ocrResult.test.js` 使用 `node:test` 和 `assert/strict`：
- VL 两页样本含一个空页；断言页数为 2、空页保留、`block_id/block_bbox/block_content/block_order` 正确映射，key 含页码和块下标。
- PP-OCRv6 两页样本含一个空页；断言 `pageIndex + lineIndex` 形成 key，四点框转 bbox，空页仍保留。
- 断言每页 `raw` 可供 JSON 当前页显示，不要求复制完整 raw。

- [ ] **Step 2: 写 MinerU、异常输入和几何失败测试**

- MinerU 扁平 `content_list` 使用 `page_idx` 分组，覆盖跳页/空页、`text` 内容和 bbox；缺 `page_idx` 时返回 `mode='legacy'`。
- 非法 JSON、null、缺页宽高均不抛异常；无法可靠定位的块 `bbox=null`。
- 几何测试断言 200×400 页中 `[20,40,60,140]` 转为 `{left:10,top:10,width:20,height:25}`；零尺寸、越界非有限值和空 bbox 返回 null。
- `quadToBbox` 覆盖四点框和非法点。

- [ ] **Step 3: 验证测试先失败**

Run: `cd frontend && node --test tests/ocrResult.test.js tests/pdfGeometry.test.js`  
Expected: FAIL，模块不存在。

- [ ] **Step 4: 实现纯函数适配器**

`normalizeOcrResult` 接受 JSON 字符串或已解析对象；只读不改原始对象。VL 使用 `layoutParsingResults/prunedResult.parsing_res_list`，PP 使用 `ppocrData`，MinerU 使用实际 `page_idx/bbox` 字段；所有引擎专属判断集中在该文件。key 统一为 `pageNumber:blockIdOrLineIndex:blockIndex`，避免跨页冲突。

- [ ] **Step 5: 验证测试通过**

Run: `cd frontend && node --test tests/ocrResult.test.js tests/pdfGeometry.test.js`  
Expected: 全部 PASS。

- [ ] **Step 6: Commit**

```bash
git add frontend/src/utils/ocrResult.js frontend/src/utils/pdfGeometry.js frontend/tests/ocrResult.test.js frontend/tests/pdfGeometry.test.js
git commit -m "feat: 增加三引擎结果适配与坐标换算"
```

### Task 2: 任务选中状态、防串和共享联动状态

**Files:**
- Modify: `frontend/src/stores/task.js:24-123`
- Create: `frontend/tests/taskStore.test.js`

**Interfaces:**
- Consumes: 现有 `GET /api/v1/tasks/{id}`，响应不变。
- Produces: state `selectedTask`、`selectionLoading`、`currentPage=1`、`activeBlockKey=null`、`syncSource=null`、`pdfScale=1`。
- Produces: `clearSelectedTask()`、`setCurrentPage(pageNumber, source)`、`setActiveBlock(key, source)`、`setPdfScale(scale)`。
- `selectTask(taskId)` 使用单调递增请求序号，只允许最新请求写选中状态。

- [ ] **Step 1: 写快速切换失败测试**

用 `createPinia/setActivePinia` 和 `t.mock.method(axios, 'get')` 创建两个可手动 resolve 的 deferred 响应：
- 调用 `selectTask(A)` 后调用 `selectTask(B)`；先 resolve B 再 resolve A。
- 最终断言 `selectedTaskId/selectedResult/selectedResultJson/selectedPpocrData/selectedPreview` 全部属于 B。
- `selectTask(null)`、`removeTask`、`clearTasks` 均清空所有结果字段、当前页和活动块。
- `setCurrentPage(0)` 等非法值不改变状态；合法翻页清除旧活动块并记录 source。

- [ ] **Step 2: 验证测试先失败**

Run: `cd frontend && node --test tests/taskStore.test.js`  
Expected: A 的迟到响应覆盖 B，且新增状态/动作不存在。

- [ ] **Step 3: 实现统一清理和请求序号**

在 store 内使用单一清理动作；每次选择先递增序号、清旧状态，再发请求。响应和 catch/finally 均检查序号及当前 taskId。保留现有进度排序、WebSocket 更新和预览 URL 规则。

- [ ] **Step 4: 验证测试通过**

Run: `cd frontend && node --test tests/taskStore.test.js tests/ocrResult.test.js tests/pdfGeometry.test.js`  
Expected: 全部 PASS。

- [ ] **Step 5: Commit**

```bash
git add frontend/src/stores/task.js frontend/tests/taskStore.test.js
git commit -m "fix: 防止任务快速切换串结果"
```

### Task 3: 三栏布局、紧凑队列与 BiaoShu 视觉

**Files:**
- Modify: `frontend/src/views/TaskWorkspace.vue`
- Modify: `frontend/src/components/UploadArea.vue`
- Modify: `frontend/src/components/TaskQueue.vue`
- Modify: `frontend/src/style.css`

**Interfaces:**
- Consumes: 现有 upload/task/file stores 和强制 OCR 计划已接入的 `forceOcr`。
- Produces: `.ocr-workbench`、`.ocr-queue-pane`、`.ocr-source-pane`、`.ocr-result-pane` 命名空间；三栏 Grid 为约 `280px minmax(0,1fr) 380px`。

- [ ] **Step 1: 重排 TaskWorkspace**

左栏依次放 UploadArea 和 TaskQueue，中栏 FilePreview，右栏 MarkdownPreview；每栏有固定栏头和独立滚动正文。保持 `useWebSocket()` 只在此处调用一次，保留 mounted 恢复逻辑。

- [ ] **Step 2: 改造上传和队列展示**

UploadArea 改为窄栏分组/折叠设置，保留文件校验、格式互斥、CAD、引擎、高精度和强制 OCR 控件。TaskQueue 改为纵向紧凑任务项，保留引擎徽章、状态、进度、单选/全选、打包下载和删除；低频批操作可放更多菜单。

- [ ] **Step 3: 提取视觉变量和响应式样式**

在 `style.css` 使用设计指定颜色、圆角和选中条；Grid 子项 `min-width:0; min-height:0`。约 1180px 以下队列置顶，中右两栏；约 820px 以下单栏或 PDF/结果页签。不得复制 `/opt/BiaoShu` 整份 CSS。

- [ ] **Step 4: 构建与功能回归**

Run: `cd frontend && npm run build`  
Expected: build 成功。
用可用浏览器/E2E 工具检查：上传规则、强制 OCR 开关、队列选择、批下载/删除、文件管理、API 说明、管理员后台和 SSO 导航。若浏览器工具不可用，明确记录未执行项，不能用 build 代替交互验收。

- [ ] **Step 5: Commit**

```bash
git add frontend/src/views/TaskWorkspace.vue frontend/src/components/UploadArea.vue frontend/src/components/TaskQueue.vue frontend/src/style.css
git commit -m "feat: 重构三栏OCR工作台"
```

### Task 4: 受控 PDF.js 单页查看器与坐标 overlay

**Files:**
- Create: `frontend/src/components/PdfViewer.vue`
- Modify: `frontend/src/components/FilePreview.vue`
- Modify: `frontend/src/views/TaskWorkspace.vue`
- Modify: `frontend/src/stores/task.js`
- Test: `frontend/tests/pdfGeometry.test.js`

**Interfaces:**
- Consumes: Task 1 的 `pages` 和 `bboxToPercentRect`，Task 2 的共享页码/活动块。
- Produces: `PdfViewer` props `{ src:String, taskId:Number, pages:Array, currentPage:Number, activeBlockKey:String, scale:Number }`。
- Produces: emits `page-change(pageNumber)`、`scale-change(scale)`、`block-select(key)`。
- `FilePreview` 对 PDF 使用 PdfViewer；图片和空态保持原行为。

- [ ] **Step 1: 补查看器状态测试**

在 `pdfGeometry.test.js` 或新增纯函数测试固定：scale 变化只改变 canvas 显示尺寸，percent rect 不变；切换 taskId 后旧活动块不产生 overlay。若该状态需要纯 helper，则先写失败测试再实现。

- [ ] **Step 2: 实现 PDF.js 生命周期**

使用项目现有 pdfjs-dist 5.6.205 配置 Vite worker；每个 taskId/src 创建加载任务，只渲染 `currentPage` 的一个 canvas。实现上一页/下一页、页码输入、缩放、适应宽度、加载/失败/空态。切换页面前取消旧 render，切换任务/卸载时 destroy loading task/document 并清空 canvas。

- [ ] **Step 3: 实现 overlay 和事件**

在当前页 canvas 上覆盖绝对定位层；仅为 `bboxToPercentRect` 成功的块创建热点。热点和右栏共用 `activeBlockKey`；点击只发 `block-select`，页码只发 `page-change`，不直接修改另一组件内部状态。无 bbox 不创建热点。

- [ ] **Step 4: 构建和真实 PDF 检查**

Run: `cd frontend && npm run build && node --test tests/pdfGeometry.test.js`  
Expected: 全部成功。
浏览器检查多页 PDF：页码、缩放、坐标框、快速切页、快速切任务；DOM 中始终只有当前页 canvas，旧 PDF 请求不会覆盖新任务。工具不可用时记录未执行项。

- [ ] **Step 5: Commit**

```bash
git add frontend/src/components/PdfViewer.vue frontend/src/components/FilePreview.vue frontend/src/views/TaskWorkspace.vue frontend/src/stores/task.js frontend/tests/pdfGeometry.test.js
git commit -m "feat: 增加受控PDF查看与坐标高亮"
```

### Task 5: Markdown/JSON/PP-OCR 页级与块级联动

**Files:**
- Modify: `frontend/src/components/MarkdownPreview.vue`
- Create: `frontend/src/components/ResultJsonView.vue`
- Modify: `frontend/src/components/PPOCRPreview.vue`
- Modify: `frontend/src/views/TaskWorkspace.vue`
- Modify: `frontend/src/stores/task.js`
- Modify: `frontend/tests/ocrResult.test.js`

**Interfaces:**
- Consumes: Task 1 `normalizeOcrResult`、Task 2 联动状态、Task 4 PDF 事件。
- Produces: TaskWorkspace 中同一 computed `normalizedResult` 同时传给 PDF 和结果组件，避免重复 JSON.parse。
- Produces: `ResultJsonView` props `{ raw, pages, currentPage }`，只格式化当前页 `raw`；legacy 无页数据时最多显示 200,000 字符并提示下载完整 JSON。
- Produces: Markdown/PP-OCR emits `page-change(pageNumber)`、`block-select(key)`。

- [ ] **Step 1: 补 JSON 页选择和降级失败测试**

在适配器测试中固定：VL/PP/MinerU 当前页 raw 与页码一致；legacy 不产生伪造页 raw；300 页合成样本只通过页下标取当前 raw，不做整篇缩进字符串化。

- [ ] **Step 2: 接入统一 normalizedResult**

TaskWorkspace 根据当前任务的 `engine/resultJson/ppocrData` 计算一次 `normalizeOcrResult`，将同一 pages 传给 PdfViewer 和 MarkdownPreview。切换任务由 Task 2 保证回到第 1 页、清活动块。

- [ ] **Step 3: 实现 Markdown 块视图和兼容视图**

VL `mode='blocks'` 时只渲染当前页块，每个 section 带 `data-page/data-block-key`，内容使用现有 markdown-it 配置；点击/聚焦更新活动块，活动块滚动到视口中部。`mode='legacy'` 保留现有完整 `result` 视图，不做模糊匹配。纯文本和完整 Markdown 复制仍使用原 `result`。

- [ ] **Step 4: 实现惰性 JSON 和受控 PP-OCR**

只有 JSON 页签激活时创建当前页格式化字符串；legacy 截断并保留下载入口。切换 taskId 时重算默认 viewMode，复制按钮复制当前模式内容。
PPOCRPreview 改为消费 normalized pages，只创建当前页行 DOM，保留空页；页码、缩放和活动行由 props/emits 受控。

- [ ] **Step 5: 自动验证和双向联动验收**

Run: `cd frontend && node --test tests/*.test.js && npm run build`  
Expected: 全部成功。
浏览器分别检查 VL、PP-OCRv6、MinerU/legacy：PDF→结果和结果→PDF 点击定位，页码同步，JSON 无块级联动，无坐标时无假高亮，连续操作不出现滚动回环。

- [ ] **Step 6: Commit**

```bash
git add frontend/src/components/MarkdownPreview.vue frontend/src/components/ResultJsonView.vue frontend/src/components/PPOCRPreview.vue frontend/src/views/TaskWorkspace.vue frontend/src/stores/task.js frontend/tests/ocrResult.test.js
git commit -m "feat: 实现PDF与识别结果双向联动"
```

### Task 6: 长文档回归、文档、审查和推送

**Files:**
- Modify: `CHANGELOG.md`
- Modify: `NOTICE`
- Modify: `CLAUDE.md`
- Create: `docs/superpowers/2026-12-12-三栏工作台验证记录.md`

**Interfaces:**
- Consumes: 前五个任务的实现和测试证据。

- [ ] **Step 1: 长文档和权限回归**

使用可用的 195/298 页真实结果；无法取得时使用 300 页合成 fixture 并明确标注。检查当前页 canvas/DOM 数量、JSON 惰性格式化、任务快速切换和内存释放。回归普通用户/管理员、文件管理、API 说明、后台、上传格式和 WebSocket 单连接。未实际执行的浏览器项必须写入验证记录。

- [ ] **Step 2: 完整自动验证**

Run: `python -m unittest discover -s backend/tests -p 'test_*.py' -v`  
Run: `cd frontend && node --test tests/*.test.js && npm run build`  
Run: `git diff --check`  
Expected: 全部成功；后端测试保持强制 OCR 计划已有结果。

- [ ] **Step 3: 更新版本和归属**

`CHANGELOG.md` 顶部新增 `## [1.4.0] - 2026-12-12`，记录三栏、联动、性能和降级边界。NOTICE 明确 PDF.js 的使用及许可证，并记录 UI 变更；CLAUDE.md 更新预览组件分工。验证记录写明 raw JSON 传输和结果图片 404 未由本期解决。

- [ ] **Step 4: 独立代码审查**

新 reviewer 重点检查：异步 PDF 生命周期、旧任务响应覆盖、页码/坐标错误、XSS/既有 v-html 行为、内存泄漏、API 零改动、权限回退和文案过度承诺。修复问题后重跑 Step 2。

- [ ] **Step 5: Commit 和 push**

```bash
git add CHANGELOG.md NOTICE CLAUDE.md docs/superpowers/2026-12-12-三栏工作台验证记录.md
git commit -m "docs: 发布三栏工作台 1.4.0"
git push origin feature/three-pane-workbench
```

不直接部署 08；向用户报告实际测试、未执行项和部署前回滚点。
