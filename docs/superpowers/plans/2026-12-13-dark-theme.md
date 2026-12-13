# PaddleOCR 默认深色双主题实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把 PaddleOCR 工作台升级为默认深色、可切浅色并记住选择，采用 BiaoShu 墨蓝/青绿/琥珀视觉与刀隶体品牌字，且不改变 OCR API、权限、上传规则和预览联动。

**Architecture:** 一个纯工具模块 + 一个 Vue composable 管理 `dark/light` 状态，根元素同步 `data-theme`、`html.dark` 和 `color-scheme`；全部颜色收敛为 `--ocr-*` 语义 token，Element Plus 使用官方 `html.dark` 变量并在应用根映射青绿；组件只消费 token，PDF 白纸与原始图片不反色；字体在构建期从受控目录注入，不入 Git。

**Tech Stack:** Vue 3、Pinia、Element Plus 2.9、Vite 6、node:test + jsdom、Python Playwright 1.61 + 本机 Chrome、FastAPI/Starlette。

**Spec:** `docs/superpowers/specs/2026-12-13-dark-theme-design.md`

## Global Constraints

- 默认 `dark`；合法值仅 `dark`、`light`；存储键 `paddleocr.uiTheme`；存储非法/不可读回退 `dark`。
- 根元素必须同时设置 `documentElement.dataset.theme`、`classList.toggle('dark')`、`style.colorScheme`。
- 样式导入顺序：`element-plus/dist/index.css` → `element-plus/theme-chalk/dark/css-vars.css` → `./style.css`。
- 两套主题全应用统一 BiaoShu 青绿：浅色 `#0d7377`，深色 `#2dd4bf`；非工作台页面的 Element Plus 默认蓝属于应消除的旧样式。
- PDF canvas、`.pdf-page` 和原始图片永不反色；`--ocr-pdf-overlay-*` 两套主题都保持以 `#0d7377` 为基线的深青绿，热点几何/坐标不变。
- 刀隶体仅用于 `PaddleOCR` 品牌名和顶部主导航；正文、表格、表单、Markdown、JSON 使用黑体/等宽字体。
- 字体文件不入 Git；真实 `.env`、凭据、token 不进入仓库、日志、截图或文档。
- 不修改 `/opt/BiaoShu`、Aster、71 域控制器、模型服务、数据库结构或 OCR API 契约。
- 分支保持 `feature/preview-performance`，不合并 master。
- 每个任务：实现 → 独立审查 → 完整前端测试 + 后端测试 → 生产构建 → push → 部署 08 冒烟 → 更新 CHANGELOG/NOTICE/验证记录。
- 实现任务串行执行（共享工作树，避免并发提交冲突）；独立审查、探索和浏览器验证可并行派 agent。
- 每任务版本号取 CHANGELOG 第一个 `## [x.y.z]`；本计划从 `1.6.0` 起逐任务递增。
- 08 部署前确认 `pending/queued/processing` 为 0；回滚镜像为部署前的 `paddleocr-ui:latest` 指向版本。

## Review Focus

1. **首屏主题闪烁**：已选浅色用户刷新时，首帧必须是浅色；无存储/非法值必须是深色，不能先深后浅或先浅后深。由 Task 1 的 HTML/初始化测试和浏览器首帧断言覆盖。
2. **存储不可用**：`localStorage` 读取抛异常、写入抛异常、值非法时，页面仍可用且回退深色，不出现未捕获错误。由 Task 1 测试覆盖。
3. **白纸可读性**：深色外壳下 PDF/PP-OCR 白纸、热点、选中高亮、错误遮罩仍清晰，坐标与联动不偏移。由 Task 3 源码契约与 Task 7 真实浏览器覆盖。
4. **动态 Markdown 子元素**：`v-html` 注入的标题、表格、代码、引用必须真正命中双主题样式，不能只因 scoped 选择器失效而保持浅色。由 Task 4 的 `:deep` 契约和浏览器验收覆盖。
5. **Teleport 浮层**：Select、Dropdown、MessageBox、Tooltip、Dialog 在深色下不能出现白底或浅色 hover。由 Task 1 根映射和 Task 7 浏览器逐项覆盖。

---

### Task 1: 主题核心、全局 token 与外壳切换

**Files:**
- Create: `frontend/src/utils/uiTheme.js`
- Create: `frontend/src/composables/useTheme.js`
- Create: `frontend/tests/uiTheme.test.js`
- Modify: `frontend/index.html`
- Modify: `frontend/src/main.js:1-9`
- Modify: `frontend/src/style.css:1-58,157-196,321-346`
- Modify: `frontend/src/views/MainView.vue:1-34,85-111`
- Modify: `frontend/src/views/LoginView.vue`
- Modify: `backend/api/auth_router.py:132-143`
- Create: `backend/tests/test_auth_callback_theme.py`
- Modify: `CHANGELOG.md`（新增 1.6.0）
- Modify: `NOTICE`（版本 1.6.0）
- Create: `docs/superpowers/2026-12-13-默认深色双主题验证记录.md`

**Interfaces:**
- `uiTheme.js` 导出：
  - `THEME_STORAGE_KEY = 'paddleocr.uiTheme'`
  - `DEFAULT_THEME = 'dark'`
  - `normalizeTheme(value) -> 'dark' | 'light'`
  - `readStoredTheme(storage = globalThis.localStorage) -> 'dark' | 'light'`
  - `applyTheme(mode, root = document.documentElement) -> 'dark' | 'light'`
  - `writeStoredTheme(mode, storage = globalThis.localStorage) -> boolean`
  - `toggleTheme(mode) -> 'dark' | 'light'`
- `useTheme.js` 导出 `initTheme()` 和 `useTheme() -> { theme: Readonly<Ref>, isDark: ComputedRef<boolean>, setTheme(mode), toggleTheme() }`；`initTheme()` 幂等。
- `auth_router.py` 新增 `build_callback_html(session_id: str, max_age: int) -> str`，原回调只调用它。

- [ ] **Step 1: 写失败测试 `frontend/tests/uiTheme.test.js`**

使用 `JSDOM` 造根元素与内存 storage，断言：

```js
assert.equal(normalizeTheme('light'), 'light')
assert.equal(normalizeTheme('DARK'), 'dark')
assert.equal(normalizeTheme('system'), 'dark')
assert.equal(normalizeTheme(null), 'dark')

const throwing = { getItem() { throw new Error('denied') }, setItem() { throw new Error('denied') } }
assert.equal(readStoredTheme(throwing), 'dark')
assert.equal(writeStoredTheme('light', throwing), false)

const root = new JSDOM('<html></html>').window.document.documentElement
assert.equal(applyTheme('light', root), 'light')
assert.equal(root.dataset.theme, 'light')
assert.equal(root.classList.contains('dark'), false)
assert.equal(root.style.colorScheme, 'light')
assert.equal(applyTheme('dark', root), 'dark')
assert.equal(root.classList.contains('dark'), true)
assert.equal(root.style.colorScheme, 'dark')
assert.equal(toggleTheme('dark'), 'light')
```

另加源码契约：`index.html` 含 `data-theme="dark"`、`paddleocr.uiTheme`、内联主题脚本；`main.js` 中 `theme-chalk/dark/css-vars.css` 位于 `dist/index.css` 之后、`./style.css` 之前，且 `initTheme()` 在 `app.mount` 之前；`style.css` 含 `html[data-theme='dark']`、`--ocr-pdf-overlay`、`--ocr-font-display`、`--ocr-code-bg`、`--ocr-scrollbar`。

- [ ] **Step 2: 运行测试确认失败**

Run: `cd frontend && node --test tests/uiTheme.test.js`
Expected: FAIL，模块不存在。

- [ ] **Step 3: 实现 `uiTheme.js` 与 `useTheme.js`**

`uiTheme.js` 只用普通函数，存储/根元素作为可选参数注入；所有 `getItem`/`setItem` 包 `try/catch`；`applyTheme` 设置三个根标志并返回归一化值。`useTheme.js` 用模块级 `ref` 单例，`initTheme()` 调 `applyTheme(readStoredTheme())`，`false` 时仍完成本次切换；`useTheme()` 返回只读主题与 `setTheme`/`toggleTheme`。

- [ ] **Step 4: 实现首屏引导与 Element Plus 接线**

`index.html` 根元素改 `<html lang="zh-CN" data-theme="dark" class="dark">`，`<head>` 内加入内联脚本：读 `paddleocr.uiTheme`，仅接受 `light`/`dark`，同步设置三个标志，异常保持深色。`main.js` 在 Element Plus 主 CSS 后导入 `element-plus/theme-chalk/dark/css-vars.css`，再导入 `./style.css`；挂载前调用 `initTheme()`。

- [ ] **Step 5: 补齐 `style.css` 双主题 token**

在 `:root` 保留现有浅色值并新增：

```css
--ocr-on-accent: #ffffff;
--ocr-input-bg: #ffffff;
--ocr-border-strong: #b9c7c8;
--ocr-muted-weak: #9aa7b4;
--ocr-text-inverse: #ffffff;
--ocr-success-bg: #e7f4ef;
--ocr-danger-bg: #fbecec;
--ocr-warning-bg: #f6f0df;
--ocr-warning-text: #6b5c2e;
--ocr-progress-track: #e3e9ef;
--ocr-code-bg: #fafafa;
--ocr-code-text: #303133;
--ocr-inline-code-bg: #f5f7fa;
--ocr-inline-code-text: #e96900;
--ocr-table-head-bg: #f5f7fa;
--ocr-zebra-bg: #fafbfc;
--ocr-scrollbar: #c4d0da;
--ocr-focus: #c2872b;
--ocr-shadow-panel: 0 1px 2px rgba(22, 40, 63, 0.04);
--ocr-shadow-page: 0 1px 4px rgba(22, 40, 63, 0.18);
--ocr-shadow-float: 0 12px 40px rgba(22, 40, 63, 0.18);
--ocr-pdf-stage: #eef2f5;
--ocr-pdf-toolbar: #ffffff;
--ocr-pdf-page: #ffffff;
--ocr-pdf-overlay: rgba(13, 115, 119, 0.14);
--ocr-pdf-overlay-border: #0d7377;
--ocr-pdf-overlay-hover: rgba(13, 115, 119, 0.22);
--ocr-pdf-overlay-active: rgba(13, 115, 119, 0.32);
--ocr-backdrop: rgba(255, 255, 255, 0.9);
--ocr-font-display: 'AlimamaDaoLiTi', var(--ocr-font-sans);
```

新增 `@font-face`（`url('/fonts/AlimamaDaoLiTi-Regular.woff2')`、`font-weight: 400`、`font-display: swap`）。

新增 `html[data-theme='dark']`：`--ocr-accent:#2dd4bf; --ocr-accent-strong:#14b8a6; --ocr-accent-soft:rgba(45,212,191,.14); --ocr-on-accent:#04201d; --ocr-page:#0b1220; --ocr-panel:#131c2e; --ocr-panel-sub:#1b2638; --ocr-input-bg:#131c2e; --ocr-border:rgba(148,163,184,.22); --ocr-border-strong:rgba(148,163,184,.35); --ocr-text:#e6edf7; --ocr-muted:#93a4bd; --ocr-muted-weak:#7a8ba5; --ocr-text-inverse:#e6edf7; --ocr-success:#6ee7b7; --ocr-success-bg:rgba(45,212,191,.14); --ocr-danger:#ff7b72; --ocr-danger-bg:rgba(255,123,114,.16); --ocr-warning:#f3c97e; --ocr-warning-bg:rgba(240,180,92,.16); --ocr-warning-text:#f3c97e; --ocr-progress-track:#243147; --ocr-code-bg:#101828; --ocr-code-text:#e5e7eb; --ocr-inline-code-bg:#1b2638; --ocr-inline-code-text:#7dd3c7; --ocr-table-head-bg:#1b2638; --ocr-zebra-bg:#16202f; --ocr-scrollbar:#3b4a63; --ocr-focus:#f0b45c; --ocr-shadow-panel:0 1px 2px rgba(0,0,0,.35); --ocr-shadow-page:0 12px 40px rgba(0,0,0,.5); --ocr-shadow-float:0 12px 40px rgba(0,0,0,.5); --ocr-pdf-stage:#0b1220; --ocr-pdf-toolbar:#131c2e; --ocr-pdf-page:#ffffff; --ocr-backdrop:rgba(11,18,32,.82)`。深色块不覆盖 `--ocr-pdf-overlay*`，保持固定深青绿。

把 Element Plus 映射从 `.ocr-workbench` 提升到 `:root`：浅色沿用现有阶梯；`html[data-theme='dark']` 覆盖 `--el-color-primary:var(--ocr-accent); --el-color-primary-dark-2:var(--ocr-accent-strong); --el-color-primary-light-3:#27b3a2; light-5:#1f8f84; light-7:#176f68; light-8:#135f59; light-9:#104f4a`，并映射 `--el-bg-color:var(--ocr-page)`、`--el-bg-color-overlay:var(--ocr-panel)`、`--el-fill-color-light:var(--ocr-panel-sub)`、`--el-text-color-primary:var(--ocr-text)`、`--el-text-color-regular:var(--ocr-muted)`、`--el-border-color:var(--ocr-border)`、`--el-border-color-light:var(--ocr-border)`、`--el-box-shadow-light:var(--ocr-shadow-float)`。`.ocr-select-popper` 等只保留圆角与 hover token，不再重复硬编码阶梯。

把 `.ocr-pane-file.is-muted`、状态 chip 背景、滚动条分别改为 `--ocr-muted-weak`、状态 token、`--ocr-scrollbar`；`html` 与 `.ocr-workbench *` 都设置 `scrollbar-color: var(--ocr-scrollbar) transparent`。

- [ ] **Step 6: 改造 `MainView.vue` 与 `LoginView.vue`**

`MainView.vue` 移除顶栏和主区域内联颜色，新增 class `.app-header`、`.app-main`、`.app-brand`（`font-family: var(--ocr-font-display)`）、`.app-version`、`.app-user`。在版本链接**之前**加入主题按钮：

```html
<button
  type="button"
  class="theme-toggle"
  :aria-label="isDark ? '切换到浅色模式' : '切换到深色模式'"
  :title="isDark ? '切换到浅色模式' : '切换到深色模式'"
  @click="toggleTheme"
>
  <svg v-if="isDark" ...aria-hidden="true">太阳图标路径</svg>
  <svg v-else ...aria-hidden="true">月亮图标路径</svg>
</button>
```

按钮使用面板底、边框、`--ocr-muted`，hover 用 `--ocr-accent-soft`/`--ocr-accent`，`:focus-visible` 用 `--ocr-focus`。更新日志弹窗内联颜色改为变量；`.version-link` hover 改 `--ocr-accent`/`--ocr-accent-soft`；changelog 标题边框/链接改 token。`LoginView.vue` 的 `--bg-color` 改 `--ocr-page`，文字色改 `--ocr-muted`/`--ocr-text`，主色改 `--ocr-accent`。

- [ ] **Step 7: 改造 SSO 回调中间页并写后端测试**

把回调 HTML 抽成 `build_callback_html(session_id, max_age)`，返回默认深色的静态页：内联脚本读 `paddleocr.uiTheme`（仅 `light`/`dark`）设置 `data-theme`、`html.dark`、`color-scheme`；CSS 用 `--page:#0b1220`、`--ink:#e6edf7` 与 `html[data-theme='light']` 覆盖 `#f5f7fa/#16283f`。必须原样保留 cookie 写入与 `window.location.href = "/"`。

`backend/tests/test_auth_callback_theme.py` 断言：默认 HTML 含深色背景与主题键；`light` 分支存在；cookie 语句包含 session id 与 `max-age`；跳转语句保留。

- [ ] **Step 8: 运行测试与构建**

Run: `cd frontend && node --test tests/*.test.js && npm run build`
Run: `cd /opt/webapp/PaddleOCR-ui && python -m unittest backend.tests.test_auth_callback_theme -v && python -m unittest discover -s backend/tests -v`
Expected: 全部通过，构建成功。

- [ ] **Step 9: 浏览器冒烟（本地生产预览）**

用 Python Playwright 启动 `npx vite preview` 或本地静态服务，断言：无存储首帧 `data-theme=dark` 且 `background-color` 为 `rgb(11, 18, 32)`；写入 `light` 刷新后为浅色；点击按钮后存储与根标志同步；`localStorage` 被禁用时无未捕获异常。保存截图到 `/tmp/ocr-theme-task1/`。

- [ ] **Step 10: 独立审查、提交、push、部署 08、写文档**

- 提交：`feat: 默认深色双主题核心与顶栏切换 1.6.0`
- push 到 `origin/feature/preview-performance`。
- 部署：`npm run build` → `docker build --secret id=tproxy_ca,src=/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem -t paddleocr-ui:1.6.0 -f docker/Dockerfile .` → `docker save paddleocr-ui:1.6.0 | ssh 192.168.0.8 'docker load'` → `ssh 192.168.0.8 'docker tag paddleocr-ui:1.6.0 paddleocr-ui:latest && cd /opt/webapp/PaddleOCR-ui/docker && docker compose up -d --force-recreate paddleocr-ui'`
- 冒烟：`/health`、`/api/version` 为 1.6.0、首页 HTML 含 `data-theme="dark"`，容器 healthy。
- 在验证记录中写入测试数量、审查结论、部署版本、回滚镜像。

---

### Task 2: 左栏上传、队列与文件空态

**Files:**
- Modify: `frontend/src/components/UploadArea.vue:215-226,443-452,490-520`
- Modify: `frontend/src/components/TaskQueue.vue:255-264,319,322-340`
- Modify: `frontend/src/components/FilePreview.vue:56-66,117-181`
- Create: `frontend/tests/themeLeftPane.test.js`
- Modify: `CHANGELOG.md`（1.6.1）、`NOTICE`、验证记录

**Interfaces:**
- Consumes Task 1 的全部 `--ocr-*` token；不得新增或修改 `style.css`。
- 不改上传、队列、任务选择、Office ensure/轮询逻辑。

- [ ] **Step 1: 写失败测试**：源码契约断言三个文件中不再出现 `#fbfcfd`、`#f6f0df`、`#fbecec`、`#e3e9ef`、`#b9c7c8`、`#b7d8d6`、`#9aa7b4`；`UploadArea.vue` 使用 `--ocr-status-*`/`--ocr-panel-sub`/`--ocr-border-strong`；`TaskQueue.vue` 进度槽使用 `--ocr-progress-track`；`FilePreview.vue` 的异步 loading/error 使用 class（`ocr-preview-loading`/`ocr-preview-error`）而非 JS 内联 `color:`。
- [ ] **Step 2: 运行确认失败**：`cd frontend && node --test tests/themeLeftPane.test.js`。
- [ ] **Step 3: 替换颜色**：拖拽区 hover 边框、文件项背景、上传状态、移除 hover、进度槽、删除按钮、空态/Office 文案、下载链接全部改为语义 token；状态 chip 用 `--ocr-success-bg`/`--ocr-danger-bg`/`--ocr-warning-bg` 及对应文字色。
- [ ] **Step 4: 运行完整测试与构建**：`node --test tests/*.test.js && npm run build`。
- [ ] **Step 5: 独立审查、提交、push、部署 1.6.1、更新 docs**。审查必须确认未改变任何事件与 store 调用。

---

### Task 3: PDF 与 PP-OCRv6 预览双主题

**Files:**
- Modify: `frontend/src/components/PdfViewer.vue:517-727`
- Modify: `frontend/src/components/PPOCRPreview.vue:166-259`
- Create: `frontend/tests/themePdf.test.js`
- Modify: `CHANGELOG.md`（1.6.2）、`NOTICE`、验证记录

**Interfaces:**
- Consumes `--ocr-pdf-stage`、`--ocr-pdf-toolbar`、`--ocr-pdf-page`、`--ocr-pdf-overlay*`、`--ocr-backdrop`、`--ocr-code-bg` 等 Task 1 token。
- 不改 PDF.js 参数、`getPage`、Range、缩放、旋转、bbox、`pageOverlayBlocks` 或联动事件。

- [ ] **Step 1: 写失败测试**：`PdfViewer.vue` 不含 `filter: invert`/`filter: brightness`；`.pdf-page` 背景为 `var(--ocr-pdf-page)`；热点使用 `var(--ocr-pdf-overlay...)`；页错误遮罩使用 `var(--ocr-backdrop)`；`PPOCRPreview.vue` 工具栏/舞台/面板/文字行/空态不再出现 `#fafafa`、`#ffffff`、`#d7dee7`、`#5d6b7e`、`#33475f`、`#c0c4cc`（白纸面板除外，若保留必须用 `var(--ocr-pdf-page)`）。
- [ ] **Step 2: 运行确认失败**：`node --test tests/themePdf.test.js`。
- [ ] **Step 3: 替换颜色**：舞台 `--ocr-pdf-stage`，工具栏/输入/按钮 `--ocr-pdf-toolbar`/`--ocr-border`/`--ocr-muted`，页面白纸 `--ocr-pdf-page`，阴影 `--ocr-shadow-page`，渲染徽章与错误遮罩用 `--ocr-backdrop` + 语义文字色；热点普通/hover/选中用 `--ocr-pdf-overlay`/`-hover`/`-active`，边框 `--ocr-pdf-overlay-border`；PP-OCR 文字行 hover/active 使用同一 overlay token，面板底保持白纸或 `--ocr-pdf-page`。
- [ ] **Step 4: 完整测试与构建**。
- [ ] **Step 5: 真实浏览器验证 PDF**：本地 mock PDF 任务，深浅两主题各断言 canvas 像素非空、`.pdf-page` 背景为白色、热点坐标矩形与切换前一致、300% 缩放联动居中不变；截图到 `/tmp/ocr-theme-task3/`。
- [ ] **Step 6: 独立审查、提交、push、部署 1.6.2、更新 docs**。

---

### Task 4: Markdown、JSON 结果区双主题

**Files:**
- Modify: `frontend/src/components/MarkdownPreview.vue:340-499`
- Modify: `frontend/src/components/ResultJsonView.vue:79-128`
- Create: `frontend/tests/themeResult.test.js`
- Modify: `CHANGELOG.md`（1.6.3）、`NOTICE`、验证记录

**Interfaces:**
- Consumes `--ocr-code-bg`、`--ocr-code-text`、`--ocr-inline-code-bg`、`--ocr-inline-code-text`、`--ocr-table-head-bg`、`--ocr-zebra-bg`、`--ocr-border`、`--ocr-panel`、`--ocr-accent-soft`。
- 不改 Markdown 分块、sanitize、references、复制、JSON 投影与分页。

- [ ] **Step 1: 写失败测试**：`MarkdownPreview.vue` 的 `.markdown-body` 动态子元素规则使用 `:deep(...)`（至少 h1/h2/table/th/td/pre/code/blockquote）；不再硬编码 `#f5f7fa`、`#fafafa`、`#e96900`、`#e4e7ed`、`#dcdfe6`；`.markdown-body-area` 使用 `var(--ocr-panel)`；块 hover/选中使用 `--ocr-accent-soft` 与 overlay 系 token；`ResultJsonView.vue` 使用 `--ocr-panel`、`--ocr-muted`、`--ocr-warning-bg`、`--ocr-warning`。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 修正 scoped 命中并替换 token**：把 v-html 子元素规则改为 `:deep()`；结果区背景、翻页器、正文、标题边框、引用、行内代码、pre、表格表头/斑马纹/边框、分隔线、空态、选中块全部 token 化；JSON `pre` 用 `--ocr-code-bg`/`--ocr-code-text`，警告块用 warning 语义。
- [ ] **Step 4: 完整测试与构建**。
- [ ] **Step 5: 浏览器验证**：深色下渲染含标题、表格、代码、引用、图片的 Markdown，断言 computed style 的表头背景、代码块背景、正文色来自深色 token；浅色同样断言；无 XSS 回归。
- [ ] **Step 6: 独立审查、提交、push、部署 1.6.3、更新 docs**。

---

### Task 5: 其余页面与全局浅色清扫

**Files:**
- Modify: `frontend/src/views/FileManagement.vue:42-45`
- Modify: `frontend/src/views/ApiGuide.vue:229-315`
- Modify: `frontend/src/views/AdminPanel.vue:49,78,88,117,137,143-147`
- Create: `frontend/tests/themePages.test.js`
- Modify: `CHANGELOG.md`（1.6.4）、`NOTICE`、验证记录

**Interfaces:**
- 不改表格列、分页、设置保存、日志接口或权限判断。
- 管理后台日志控制台保持深底，可继续使用 `#1e1e1e/#d4d4d4` 作为控制台语义，但必须收敛为 class。

- [ ] **Step 1: 写失败测试**：`frontend/src` 内除 `PdfViewer.vue` 的 `--ocr-pdf-page: #ffffff` 与 `AdminPanel` 控制台色外，不再出现 `#409eff`、`#ecf5ff`、`#303133`、`#606266`、`#909399`、`#c0c4cc`；三个页面无 `style="color:#...` 或 `style="background:#...` 内联颜色。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 替换与收敛**：辅助文字 `--ocr-muted`，弱提示 `--ocr-muted-weak`，链接/按钮 `--ocr-accent`，边框 `--ocr-border`，卡片由 Element Plus 深色变量接管；AdminPanel 日志内联样式改为 `.admin-log-console` class。
- [ ] **Step 4: 完整测试与构建**。
- [ ] **Step 5: 浏览器验证**：文件管理、API 文档、管理后台在深浅两主题下无白底残留；Element Plus 分页、表格、标签、对话框、Tooltip、MessageBox 浮层均为深色。
- [ ] **Step 6: 独立审查、提交、push、部署 1.6.4、更新 docs**。

---

### Task 6: 刀隶体构建注入与品牌排版

**Files:**
- Create: `frontend/scripts/copy-theme-font.mjs`
- Modify: `frontend/package.json:7-11`
- Modify: `.gitignore`（新增 `frontend/public/fonts/`）
- Create: `frontend/tests/themeFont.test.js`
- Modify: `NOTICE`
- Modify: `CHANGELOG.md`（1.6.5）、验证记录

**Interfaces:**
- 脚本读取 `PADDLEOCR_UI_FONT`，默认 `/opt/webapp/ai_ops/static/css/AlimamaDaoLiTi-Regular.woff2`；目标 `frontend/public/fonts/AlimamaDaoLiTi-Regular.woff2`；源不存在时打印警告并以 0 退出；源存在时复制并打印字节数。
- `predev`/`prebuild` 追加执行该脚本。

- [ ] **Step 1: 写失败测试**：脚本存在且包含环境变量名、默认源、目标路径；`package.json` 的 `predev`/`prebuild` 都调用它；`.gitignore` 忽略 `frontend/public/fonts/`；`style.css` 品牌类使用 `var(--ocr-font-display)`。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现脚本与接线**；NOTICE 增加“阿里妈妈刀隶体（Alimama DaoLiTi）— 仅品牌名与顶部导航，构建期从受控目录注入，字体文件不入库”。
- [ ] **Step 4: 验证注入**：`cd frontend && npm run build`，断言 `dist/fonts/AlimamaDaoLiTi-Regular.woff2` 存在且 sha256 与源一致；浏览器断言 `.app-brand` computed `font-family` 首项为 `AlimamaDaoLiTi` 且字体请求 200。
- [ ] **Step 5: 完整测试**。
- [ ] **Step 6: 独立审查、提交、push、部署 1.6.5、更新 docs**。若源字体缺失，部署不得宣称字体通过，必须记录回退。

---

### Task 7: 全量回归、真实浏览器验收与发布收尾

**Files:**
- Modify: `docs/superpowers/2026-12-13-默认深色双主题验证记录.md`
- Modify: `docs/superpowers/specs/2026-12-13-dark-theme-design.md`（状态改为已实施）
- Modify: `CLAUDE.md`（主题约定、字体注入、测试命令）
- Modify: `CHANGELOG.md`（1.6.6）、`NOTICE`

- [ ] **Step 1: 全局浅色残留扫描**：`grep -rnE '#(fff|ffffff|f5f7fa|303133|606266|909399|c0c4cc|409eff|ecf5ff|d7dee7|e4e7ed)' frontend/src`，逐项确认是 PDF 白纸、控制台或合理语义色，其余修复。
- [ ] **Step 2: 全量自动化**：`cd frontend && node --test tests/*.test.js`；`npm run build`；`python -m unittest discover -s backend/tests -v`；记录准确数量。
- [ ] **Step 3: 真实浏览器双主题矩阵**（生产构建 + mock API）：首次/浅色刷新/清除存储、登录、SSO 中间页、上传、队列、文件管理、API 文档、管理后台、下拉/对话框/Tooltip/MessageBox、PDF 缩放/翻页/300%/旋转/联动、Markdown 表格/代码/引用/图片、JSON 分页、PP-OCR、Office 五状态、左栏折叠、键盘焦点、减弱动效。保存两组截图到 `/tmp/ocr-theme-final/`。
- [ ] **Step 4: 独立最终审查**（whole-branch）：对照 spec 检查默认值、存储回退、EP 浮层、PDF 不反色、字体范围、无功能回归；无未决 Critical/Important。
- [ ] **Step 5: 文档与版本**：更新验证记录（测试数、浏览器断言数、截图路径、已知限制、回滚版本）、CHANGELOG 1.6.6、NOTICE、CLAUDE.md。
- [ ] **Step 6: 提交、push、部署 1.6.6**：构建镜像、传输、`docker load`、tag latest、compose up；验证 `/health`、`/api/version`、首页深色、字体 200、容器 healthy；记录回滚命令。
- [ ] **Step 7: 收尾**：确认工作区干净、分支保留、不合并 master；删除临时浏览器脚本与截图目录（截图路径只写入验证记录）。
