# 三栏 OCR 工作台与强制 OCR 设计

日期：2026-12-12  
分支：`feature/three-pane-workbench`  
基线：PaddleOCR Web UI 1.3.10

## 1. 意图

把当前“上传/源预览 + 队列/结果”的两栏工作区改成适合长文档核对的三栏工作台：左侧完成上传、识别设置和任务选择，中间查看 PDF/图片，右侧查看 Markdown/JSON，并在数据允许时提供 PDF 与识别结果的页码、块级双向定位。

交互参考 `CHEN010325/paddleocr-local` 的真实源码，视觉参考 `/opt/BiaoShu` 当前 Web 版。保留本项目现有后端任务队列、三引擎、文件管理、API 说明、管理后台、SSO 和权限体系，不移植目标项目的任务系统或技术栈。

“强制 OCR”是独立的最小增量：跳过本项目 exactdoc 原生文本直转，不改变外部 OCR 服务接口。

## 2. 目标

- 左栏：上传入口、待上传文件、识别设置、开始转换、紧凑转换队列。
- 中栏：源 PDF/图片预览；PDF 支持页码、缩放、适应宽度和坐标高亮。
- 右栏：保留 Markdown、JSON、纯文本和 PP-OCRv6 可视化能力。
- PDF 翻页与 Markdown/JSON 当前页同步。
- VL 1.8 支持 PDF 与 Markdown 块的双向点击、高亮；PP-OCRv6 支持文字行定位。
- MinerU 根据真实结果字段接入；缺坐标时明确降级，不伪造块关系。
- 修复快速切换任务时旧响应覆盖新任务、旧预览数据未清理等状态问题。
- 降低前端 JSON 格式化、整篇 Markdown、所有页 PP-OCR DOM 和全页 PDF canvas 造成的卡顿。
- 强制 OCR 默认关闭；开启后禁止本项目 exactdoc 路径，DOCX 由本次引擎结果生成。

## 3. 非目标与反目标

- 不修改 71/5562 的 OCR 请求或响应协议，不要求 Aster 改造。
- 不改变现有 `GET /api/v1/tasks/{id}` 的 `result/result_json/ppocr_data` 契约。
- 不新增页级结果 API、轻量结果投影或结果图片端点。
- 不重写文件管理、API 说明、管理后台、Router、SSO、API Key 或 WebSocket 机制。
- 不移植 `paddleocr-local` 的原生 JavaScript 单文件应用、前端单任务锁或文件型任务队列。
- 不使用文本相似度作为 VL 块关联的主要方式，不承诺 JSON 节点级联动。
- 本期不实现连续双向滚动同步；只提供页码同步、点击和悬停定位。
- 本期不重写 PDF 文本层自动判定算法，不新增 PyMuPDF 依赖。
- 不承诺 MinerU 服务端内部一定忽略文本层；强制 OCR 仅保证跳过本项目 exactdoc。
- 不把三栏布局宣称为已经解决 501MB raw JSON 传输、后端同步读文件或结果图片 404。

## 4. 约束

- 仅修改 `/opt/webapp/PaddleOCR-ui`，不修改 `/opt/BiaoShu`、Aster 或其他项目。
- 前端继续使用 Vue 3、Element Plus、Pinia、Vue Router 和 Vite。
- PDF 继续使用受现有任务归属校验保护的 `/api/v1/files/{id}/preview`。
- 项目已有 `pdfjs-dist`，优先复用，不引入 React、Tailwind、Radix 或新组件库。
- 普通用户/管理员任务可见性、软删/硬删、批量下载规则保持不变。
- 现有上传格式、引擎选择、高精度、CAD 合并和输出格式互斥规则保持不变。
- 每次 push 前同步更新 `CHANGELOG.md` 版本；新增或启用第三方组件归属时更新 `NOTICE`。

## 5. 方案比较

### A. 只调整 CSS 三栏

优点是改动最小；但当前 PDF iframe 无法提供可靠的页码事件、坐标覆盖层和块级热点，不能实现真正的联动。排除。

### B. 保留接口的前端工作台重构（选定）

使用现有任务详情和文件预览接口，在前端把 VL、MinerU、PP-OCRv6 结果归一化为页/块模型；PDF.js 渲染可见页，结果视图生成带定位属性的块。能够满足布局与联动目标，且不影响现有 API 调用方。

代价是完整 raw JSON 的下载和至少一次解析仍无法避免，MinerU 联动能力取决于实际数据。

### C. 整体引入 paddleocr-local

能够复用其现成交互，但会引入另一套任务、结果、导出和运行时控制模型，与当前数据库队列、权限和后台冲突。排除；只借鉴其几何块、overlay/hotspot 和防重入思路。

## 6. 页面布局与视觉

```text
┌ 顶栏：上传任务｜文件管理｜API说明｜管理后台｜版本｜用户退出 ┐
├──────────────┬─────────────────────────┬──────────────────────┤
│ 选择文件      │ 文件/页码/缩放工具条      │ Markdown｜JSON｜更多  │
│ 待上传文件    ├─────────────────────────┼──────────────────────┤
│ 识别设置      │                         │ 当前页结果            │
│ 开始转换      │ PDF/图片 + 坐标高亮      │ 块锚点/文字行          │
│──────────────│                         │                      │
│ 转换队列      │                         │                      │
└──────────────┴─────────────────────────┴──────────────────────┘
```

- 宽屏网格建议：左栏约 280px，中栏 `minmax(0, 1fr)`，右栏约 380px；栏间距 12px。
- 栏头固定，三栏正文独立滚动，Grid 子项设置 `min-width: 0; min-height: 0`。
- 较窄屏幕先压缩/收起设置区；约 1180px 以下允许队列置顶，中右两栏；约 820px 以下使用单栏或 PDF/结果页签，避免三个长滚动区连续堆叠。
- 上传设置使用分组/折叠控件；低频批量操作收进更多菜单。保留引擎徽章、进度、选择、下载和删除。
- 文件管理不与工作区队列合并。

采用 `/opt/BiaoShu` 当前 Web 浅色体系：主色 `#0d7377`，页面底 `#f5f7fa`，面板白色，次面板 `#eef4f4`，边框 `#d7dee7`，正文 `#16283f`，次文字 `#5d6b7e`，琥珀色用于焦点/警告。主面板圆角 14px、按钮/输入 10px、任务项 8–12px；选中任务使用左侧 3px 主色条。只提取样式并加本项目命名空间，不复制整份全局 CSS。

## 7. 前端结构与状态

主要改造：

- `views/TaskWorkspace.vue`：三栏编排。
- `components/UploadArea.vue`：窄栏上传与设置。
- `components/TaskQueue.vue`：紧凑纵向队列。
- `components/FilePreview.vue`：保留图片/空态，PDF 交给受控查看器。
- `components/PdfViewer.vue`（新增）：PDF.js 生命周期、可见页、缩放、overlay/hotspot。
- `components/MarkdownPreview.vue`：结果模式、按页视图、定位事件。
- `components/PPOCRPreview.vue`：受控页码、保留空页、只渲染当前页。
- `components/ResultJsonView.vue`（新增）：JSON 按需格式化、按页或分块展示。
- `utils/ocrResult.js`（新增）：三引擎结果适配和降级。
- `stores/task.js`：共享选中/联动状态和异步防串。
- `style.css`：三栏和视觉变量。

`task` store 至少维护：`selectedTaskId`、`currentPage`、`activeBlockKey`、`syncSource`、`pdfScale` 和详情请求序号。页码对外使用 1 基，适配器内部明确处理引擎的 0/1 基差异。

快速切换任务时，只有最新请求可以提交选中结果；清理旧的 `selectedResultJson`、`selectedPpocrData`、预览 URL、页码和块状态。PDF.js 的加载任务、渲染任务、document 和 canvas 在切换/卸载时取消或销毁。

WebSocket 仍只在现有 composable 中维护；组件重排不得创建第二个连接。

## 8. 统一结果模型

前端内部模型：

```js
{
  pages: [{
    pageNumber,       // 1 基，保留空页
    width,
    height,
    blocks: [{
      key,            // page + 引擎稳定局部标识
      label,
      content,
      bbox,           // [xmin, ymin, xmax, ymax]，原页坐标
      quad,           // 可选
      order,
      raw             // 当前块/行原始数据，仅供 JSON 或调试
    }],
    raw               // 当前页原始数据，可选
  }]
}
```

- VL 1.8：从 `layoutParsingResults[]` 和 `prunedResult.parsing_res_list` 读取 `block_id/block_label/block_content/block_bbox/block_order`，兼容已有字段变体。页数组位置映射页码，页面宽高来自页元数据。
- PP-OCRv6：优先 `ppocr_data`，以 `pageIndex + lineIndex` 关联 `rec_texts/dt_polys/rec_scores`，四点框转外接矩形；空页不得被过滤。
- MinerU：兼容实际 `content_list` 和现有 `result.json`。实施前固定真实脱敏 fixture，确认 `page_idx/bbox` 等字段；没有可靠页/块数据时退回现有结果视图。
- 所有缺失坐标、尺寸或映射关系的块都必须安全降级；不得用文本猜测制造高亮。

VL 联动 Markdown 优先由结构化块的 `block_content` 生成，每个 DOM 块带 `data-page/data-block-key`。下载和复制完整 Markdown 仍使用现有 `result`，避免结构化预览改变导出契约。

## 9. 联动规则

- PDF 当前页变化：右栏 Markdown/JSON 切换到相同页。
- 右栏页码变化：PDF 跳到相同页。
- 点击 PDF hotspot：右栏对应块滚动到中部并高亮。
- 点击右栏块：PDF 跳到对应页，并按 bbox 中心定位、高亮。
- 悬停/键盘聚焦可复用同一 active block 状态，但点击才执行滚动。
- 程序滚动设置来源/锁，用户事件在下一动画帧处理，避免相互触发回环。
- JSON 只做页级同步，不为 JSON 节点建立 PDF 块关联。
- PP-OCRv6 以文字行关联；VL 以布局块关联；MinerU 按适配能力降级。
- 无结果、处理中、失败、非 PDF 和不支持预览时都有明确空态，不保留上一任务内容。

连续双向滚动同步不在本期范围内。

## 10. 性能策略与边界

前端实施：

- JSON 的缩进格式化只在 JSON 页签需要时执行；按页/分块显示，避免完整结果进入单个 `<pre>`。
- 结构化解析结果按任务缓存；任务切换时释放。大型解析如实测阻塞主线程，再使用 Worker，不把 Worker 当作减少下载量的手段。
- Markdown 联动视图只挂载当前页和必要缓冲页；无法分页的旧结果保留兼容视图。
- PDF 只渲染可见页和少量缓冲页，不让所有页 canvas 常驻。
- PP-OCRv6 只创建当前页文字层。
- 滚动事件使用 `requestAnimationFrame` 或等价节流。

明确保留的限制：详情接口仍可能传输完整 raw JSON；后端仍完整读取/序列化；浏览器仍需接收完整字符串；结果图片 404 仍需后端端点才能根治。这些另立优化项，不在本次偷偷修改 API。

## 11. 强制 OCR 最小增量

UI 文案：

> 强制 OCR：跳过 PDF 原生文本直转，使用所选识别引擎生成结果；耗时可能增加，DOCX 不再由 exactdoc 保留原版式。

语义仅限 PDF 和本项目内部分流：

- `force_ocr=false`：旧任务和默认任务行为完全不变。
- `force_ocr=true`：禁止 PDF 仅 DOCX 的前置 exactdoc；VL、MinerU、PP-OCRv6 完成后的 DOCX 也禁止 exactdoc 回退，固定从本次引擎结果生成。
- VL/PP-OCRv6 当前 PDF 流程本身为全页 OCR；MinerU 只保证跳过本项目 exactdoc，不承诺服务端内部忽略文本层。
- 不修改 `ocr_client.py`、`mineru_client.py` 或外部请求字段。
- 不预栅格化 PDF；PDF→DWG 和 Office 直转不受影响。
- `/api/v1/convert/markdown` 不新增参数，其任务使用默认 `false`。

最小持久化：

- `backend/models/task.py` 增加 `force_ocr` 小整数字段，默认 0。
- 现有 `_auto_migrate()` 自动补列，旧记录默认 0。
- `POST /api/v1/tasks` 增加表单字段并保存；列表/详情不必为该开关增加返回字段。
- `stores/upload.js` 默认 false 并写入 FormData；`UploadArea.vue` 提供开关和准确提示。

自动文本层判定算法的改进不属于本次实施范围。

## 12. 权限和兼容性

- `MainView.vue` 的文件管理、API 说明、管理员后台、版本日志和 SSO 退出保持可访问。
- 普通用户和管理员现有任务过滤不变；不新增任何无鉴权静态文件路径。
- 普通用户软删/取消、管理员硬删、批量下载和清空能力不变。
- Cookie/API Key、401 跳 SSO、WebSocket 轮询降级不变。
- 现有任务详情和下载 JSON 的来源与语义不变。
- 旧结果缺字段时安全回退；旧数据库记录迁移后默认 `force_ocr=0`。

## 13. 实施与验证顺序

1. 固定三引擎脱敏 fixture 和适配器契约；补纯函数测试。
2. 修复选中状态与异步防串；完成三栏布局、队列和样式；回归现有功能。
3. 接入 PDF.js 受控查看器和页码同步；验证加载、切换、缩放、销毁。
4. 实现 VL/PP-OCRv6 块或行联动；MinerU 按 fixture 接入或降级。
5. 实现 JSON 按需/按页、Markdown 和 PP-OCR 当前页渲染，做长文档性能检查。
6. 独立实现强制 OCR 字段与三处 exactdoc 拦截，验证外部请求未变化。
7. 每阶段构建和手工端到端验证，进行代码审查；同步设计/文档、CHANGELOG、NOTICE，再提交和 push。

核心验收：

- VL：点击 PDF 块和 Markdown 块均可双向定位，缩放后坐标正确，空页/缺坐标不报错。
- PP-OCRv6：文字行页码与原 PDF 一致，空页不消失，只渲染当前页。
- JSON：不进入 JSON 页签不做全量缩进格式化；翻页同步但无伪块关联。
- 298 页样本不一次创建全部 PDF canvas、Markdown DOM 或 PP-OCR 行 DOM。
- 快速连续切换任务不串结果，WebSocket 不重复连接。
- 普通用户/管理员、文件管理、API 说明、管理后台和上传规则无回退。
- 强制 OCR 关闭时仍走原路径；开启时前置和后置 exactdoc 均未调用，外部 OCR 请求与改前一致。

## 14. 留给实施者的决定

- PDF.js 使用底层 page render 还是 viewer 组件，依据现有依赖版本和可见页控制复杂度选择。
- 适配器测试采用现有 Vite/Node 工具链的轻量方式，不为测试引入大型框架。
- 具体队列折叠、工具条图标和响应式断点可在不改变信息架构的前提下微调。
- 是否启用 Worker 由真实大结果性能测量决定，不作为第一阶段前置工作。
