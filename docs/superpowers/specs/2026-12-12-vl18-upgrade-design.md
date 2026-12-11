# VL 1.8 升级设计

日期：2026-12-12  
分支：`feature/vl18-upgrade`  
状态：已获用户“建分支开搞，全部”授权  
关联分析：[PaddleOCR-VL-1.8-升级分析](../PaddleOCR-VL-1.8-升级分析-2026-12-12.md)

## 一、目标

把 UI 的 `vl16` 引擎从 PaddleOCR-VL-1.6（HPS）升级到官方 PaddleOCR 3.8.0 / PaddleOCR-VL-1.8，并在 71 上完成可回滚的部署与端到端验证。

## 二、范围

### 做

1. 把研究分析、设计、实施步骤、测试记录写入 `docs/`。
2. UI 代码适配：
   - 版本展示（顶栏、`/api/version`、下拉文案、API 说明）。
   - `OCRClient` 地址动态读取 + 503/504 退避重试。
   - PDF 实际页数传入 `recognize_pdf`。
   - 管理面板补充 `ppocrv6_service_url`、VL 版本展示。
   - 引擎键兼容：保留 `vl16`，新增 `vl18` 别名。
3. 71 部署 PaddleOCR 3.8 / VL-1.8（PaddleX Serving），端口 5562；测试期间停 MinerU 腾卡。
4. 分步测试：单图、1/20/195 页 PDF、高精度、CAD、Office、UI 端到端。
5. 每步审查 + push；每次 push 按 `x.y.99 → x.(y+1).0`、`0.99.99 → 1.0.0` 升版本。

### 不做

- 不实现 Aster 5562 租约网关（属于模型侧组件，不在本仓库）。
- 不替换 MinerU，不改变 Three-engine 路由语义。
- 不改 PP-OCRv6 的模型/镜像（只保证 `/ocr` 契约和地址可配置）。
- 不改前端视觉设计。

## 三、方案选择

| 方案 | 内容 | 取舍 |
|---|---|---|
| A. 只改地址 | UI 代码不动，`.env` 指向 71 1.8 | 最快，但版本号、页数、重试、管理面板问题仍在 |
| B. 原生适配（选用） | A + 版本/页数/重试/别名/文档 | 覆盖接入要求 §9 中 UI 侧可改项；跨机租约、网关 SPOF、VL 路线二选一不在本分支 |
| C. HPS 3.8 | 用 HPS 镜像保持旧契约 | 组件多、并发默认易 OOM，留作生产备选 |

**选用 B**：先用官方 PaddleX Serving native 在 71 跑通，再决定生产是否切 vLLM/HPS。

## 四、关键决策

1. **引擎键**：保留 `vl16` 作为稳定标识；`ocr_router` / `convert_router` 白名单同时接受 `vl18`；两者走同一 VL 流程。展示名统一为“PaddleOCR-VL 1.8”。
2. **版本号来源**：新增配置 `ocr_vl_version`（默认 `PaddleOCR-VL-1.8-0.9B`），`/api/version` 读取它；管理面板可编辑。以后升级只改配置。
3. **地址热生效**：`OCRClient` 不再在 `__init__` 固化 `base_url`，每次调用读 `get_settings().ocr_service_url`。管理面板修改可热生效；直接改 `.env` 仍需重启。
4. **重试**：`_call_layout_parsing` 对 HTTP 503/504 与连接/传输错误做指数退避；`ocr_retry_max_total` 控制整个调用（含退避）的总预算；单次请求超时不重试；200 但非 JSON 的响应解析失败不重试。
5. **页数**：`task_engine` 在 PDF/Office/CAD 路径用 pypdf 读取实际页数并传入 `recognize_pdf`；读取失败时回退 0（按 50 页估算）；`ocr_pdf_max_pages` / `ocr_pdf_max_timeout` 设硬上限。
6. **skipImage**：保留字段映射但标注 HPS 专用；1.8 不识别，当前无调用。
7. **部署**：71 先用官方 `paddleocr-vl:paddleocr3.8-nvidia-gpu` 镜像的 native 单进程跑通接口（实测 1 页 A1 图纸 208.6s，太慢，高精度更慢），随后切换 vLLM 两进程（`paddleocr-genai-vllm-server` + 产线 API）。生产采用 `gpu-memory-utilization=0.4`、`max-model-len=16384`，**先起 vLLM + 产线，再加载 MinerU**；VL 约 6.7GB + MinerU 约 11.4GB ≈ 18.3GB，可在 24GB 卡上共存。确认 `max_num_input_imgs: null`。测试前 `docker stop mineru-web`，测试后恢复。
8. **回滚**：保留 1.6 地址与镜像；UI 回滚 = 改 `OCR_SERVICE_URL` + 重启。`pipeline_version=v1.6` 在 PaddleX 3.8 环境未验证，仅作备选，不依赖它。

## 五、测试策略

### 5.1 本地（19）

- `python -m compileall backend`、`python -c "import backend.main"`。
- 启动一个 mock `/layout-parsing` 服务，验证：
  - 503 两次后 200 → 重试成功；
  - 503 三次 → 任务失败并带明确错误；
  - 地址动态读取（改 settings 后无需重启）。
- 用 pypdf 生成 195 页 PDF，确认 `num_pages=195` 传入后超时公式为 5910s（高精度 8865s）。

### 5.2 71 服务

- 停 MinerU → 启动 VL-1.8 → `GET /health`。
- `POST /layout-parsing`：单图、1 页 PDF、20 页 PDF、195 页 PDF。
- 高精度：`maxPixels=12700*28*28`、`vlmExtraArgs.table_max_pixels=25400*28*28`。
- 记录页数、耗时、显存（`nvidia-smi`）。

### 5.3 UI 端到端

- 19 启动后端（端口 5553），`.env` 指向 71:5562。
- 通过 API 提交图片/PDF/CAD/Office 任务，轮询到 completed，检查 `result.md`、`result.raw.json`、图片。
- 验证 `engine=vl16` 与 `engine=vl18` 都可用。

### 5.4 审查与 push

每步完成后：

1. 运行测试命令并记录输出到 docs；
2. 代码审查（review 子代理或 code-review skill）；
3. 更新 CHANGELOG（版本 + 变更）；
4. `git commit` + `git push origin feature/vl18-upgrade`。

## 六、版本计划

当前 `CHANGELOG.md` 最新为 `1.3.0`，按规则：

| 步骤 | 版本 |
|---|---|
| 文档落库 | `1.3.1` |
| UI 代码适配 | `1.3.2` |
| 71 部署与联调记录 | `1.3.3` |
| 端到端修复/收尾 | `1.3.4`（按需） |

规则：`x.y.99 → x.(y+1).0`；仅当 `0.99.99` 时进位为 `1.0.0`。

## 七、风险与回滚

- 若 71 镜像拉取失败：改用 `paddlepaddle/paddle:3.2.2-gpu-cuda13.0-cudnn9.13` 基础镜像 pip 安装 `paddleocr==3.8.0` + `paddlex==3.8.*`。
- 若 native 后端 OOM：改 vLLM 两进程，或降低 `maxPixels`/并发。
- 若 195 页被截断：检查 `max_num_input_imgs`，必要时设为具体页数上限。
- 回滚：UI 地址改回 1.6；71 恢复 `docker start mineru-web`；1.8 容器可保留不占卡。

## 八、交付物

- `docs/PaddleOCR-VL-1.8-升级分析-2026-12-12.md`
- 本设计文档
- `docs/superpowers/plans/2026-12-12-vl18-upgrade-plan.md`
- 每步测试记录（追加到计划文档或独立记录）
- UI 代码改动与 CHANGELOG
