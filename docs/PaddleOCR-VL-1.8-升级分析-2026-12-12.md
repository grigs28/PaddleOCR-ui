# PaddleOCR-VL 1.8 升级分析

日期：2026-12-12  
范围：PaddleOCR Web UI（08 生产，19 开发）的 `vl16` 引擎；71 模型服务  
状态：研究完成；升级已实施并在 71/08 验证（2026-12-12）
关联：

- `/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md`
- `/opt/vLLM/ImageHub/docs/PaddleOCR-三引擎部署方案-2026-12-11.md`
- `/opt/vLLM/ImageHub/docs/OCR网关-2026-12-11.md`

## 一、结论速览

1. **接口形态没变（已验证）**：VL 1.8 仍是 PaddleX Serving，主接口仍是 `POST /layout-parsing`，不是 `/v1/...`。
2. **1.6 的请求字段全部保留（已验证）**：`file`、`fileType`、`useLayoutDetection`、`restructurePages`、`mergeTables`、`relevelTitles`、`maxPixels`、`maxNewTokens`、`vlmExtraArgs` 均可继续使用。
3. **`vlmExtraArgs.table_max_pixels` 在 1.8 仍受支持（已验证）**：官方文档列出按元素类型的像素上下限（ocr/table/chart/formula/seal），高精度模式不需要改 payload。
4. **响应结构未变（已验证）**：仍是 `result.layoutParsingResults[]` + `prunedResult.parsing_res_list` + `markdown.text/images`；`block_bbox` 仍是 4 值外接矩形，PP-DocLayoutV4 的四点几何是附加字段 `block_polygon_points`。
5. **主要工作量在服务端**：PaddleX 3.8 镜像/SDK、vLLM 0.19.0、后处理模型、页数与超时配置；UI 侧是地址、版本号、页数、重试、文档。
6. **已实测的 4 项**：`max_num_input_imgs`（195 页全量）、超时（vLLM 116.1s）、503/504 重试预算、`restructurePages` 后处理模型可用性。

## 二、现网基线（2026-12-12 只读核实）

### 08（UI 生产）

- 升级前 UI `1.3.0`；`GET /api/version` 返回 `engine_version = "PaddleOCR-VL-1.6-0.9B"`（`backend/main.py:162` 硬编码）。
- 升级后（2026-12-12）UI `1.3.7`，`engine_version = "PaddleOCR-VL-1.8-0.9B"`。
- 生产 `.env`：`OCR_SERVICE_URL=http://192.168.0.70:5564`（HPS，已停用）；升级后改为 `http://192.168.0.71:5562`。
- 08 实际 `.env` 已包含 `PPOCRV6_SERVICE_URL=http://192.168.0.71:5561` 与 `MINERU_SERVICE_URL=http://192.168.0.71:5555`；19 开发 `.env` 未写入这两项，使用 `backend/config.py` 默认值。

### 71（模型服务）

| 项 | 实测 |
|---|---|
| GPU | RTX 3090 24GB，空闲占用约 1496 MiB |
| MinerU | `71:5555` 网关在线；容器 `mineru-web:0.10.7-ocr-control`；业务口 `127.0.0.1:7860`，控制口 `127.0.0.1:5557` |
| PP-OCRv6 | `71:5561` 健康；容器内 Paddle 3.2.2 / PaddleX 3.7.1；命令 `paddlex --serve --pipeline OCR --host 0.0.0.0 --port 5561`（host 网络） |
| VL 服务 | 71 上未部署；`5562/8080/8118/7861/7862` 均未监听 |
| 资源 | 磁盘 2.7T 可用；内存 125G（可用约 89G） |
| 外网 | 可访问 HuggingFace、ModelScope、百度镜像仓库 |
| 3.8 镜像/模型 | 尚未拉取；现有 `paddleocr-v6:gpu` 是 PaddleX 3.7.1，不能直接用于 VL-1.8 |

## 三、官方 VL 1.8 事实

| 项 | 结论 |
|---|---|
| 版本 | PaddleOCR 3.8.0 默认使用 PaddleOCR-VL-1.8；官方页面标注 VL-1.8 于 2026-12-03 可用 |
| 模型 | VLM 仍为 0.9B，网络结构与 1.5/1.6 一致，仅换权重；版面换成 PP-DocLayoutV4 |
| 依赖 | PaddleX 3.8.x、vLLM 0.19.0、Python ≥ 3.9 |
| 镜像 | `paddlepaddle/paddleocr-vl:paddleocr3.8-nvidia-gpu`（产线 API）、`paddlepaddle/paddleocr-genai-vllm-server:paddleocr3.8-nvidia-gpu-vllm0.19.0`（VLM 服务）、`paddlex/hps:paddlex3.8-gpu`（HPS） |
| 服务化 | `paddlex --install serving` + `paddlex --serve --pipeline PaddleOCR-VL-1.8`，默认 8080 |
| 后端 | 产线 YAML 默认 `genai_config.backend: native`（单进程）；生产建议「产线 API + vLLM 8118」两进程 |
| 页数 | `Serving.extra.max_num_input_imgs`；省略时只处理前 10 页；显式 `null` 不限页 |
| 超时 | HPS 路线为 `HPS_INFERENCE_TIMEOUT`，默认 600 秒，`/layout-parsing` 与 `/restructure-pages` 共用 |
| 回滚 | `pipeline_version="v1.6"` 可回退；1.6 仍随 PaddleOCR 提供 |
| 迁移 | 官方没有 1.6→1.8 迁移文档，也没有标注 API/输出格式的破坏性变更 |

### 3.1 请求字段兼容性

| UI 现在发送 | 1.8 官方 `/layout-parsing` | 结论 |
|---|---|---|
| `file` / `fileType` | 支持（URL 或 Base64；0=PDF，1=图像） | 不变 |
| `useLayoutDetection` | 支持 | 不变 |
| `restructurePages` / `mergeTables` / `relevelTitles` | 支持；`mergeTables`/`relevelTitles` 需 `restructurePages=true` | 不变 |
| `maxPixels` / `maxNewTokens` | 支持 | 不变 |
| `vlmExtraArgs: {table_max_pixels}` | 支持；官方列出 `ocr/table/chart/formula/seal` 的 `*_min_pixels` / `*_max_pixels` | 不变，高精度可保留 |
| `skipImage` | **官方接口没有此字段** | 当前 `task_engine` 从未传 `skip_image=True`，属死路径；以后要用需换 `returnMarkdownImages` / `markdownIgnoreLabels` |

### 3.2 响应字段兼容性

- `errorCode` / `errorMsg`：不变。
- `result.layoutParsingResults[]`：不变。
- `markdown.text` / `markdown.images`：不变；`returnMarkdownImages` 默认 true。
- `prunedResult.parsing_res_list`：字段 `block_id`、`block_label`、`block_content`、`block_bbox`、`block_order` 保留；`block_bbox` 仍是 `[xmin, ymin, xmax, ymax]` 4 值矩形。
- `block_polygon_points`：PP-DocLayoutV4 新增的可选字段，承载四边形/多边形顶点；不影响现有解析。
- `dataInfo.numPages`：不变。

### 3.3 1.8 新增能力（默认关闭，按需启用）

- `useLayoutDeform`：页面旋转/剪切/透视矫正；配合 `layoutDeformConfThresh`（默认 0.9）和 `layoutDeformMinRoll/Shear/Keystone`（默认 2.0 度）。
- `layoutSplitFormula`：识别前拆分独立公式行。
- `outputFormats: ["docx"]`：按页返回 DOCX，不替代现有 exactdoc 整篇直转。

## 四、UI 侧改动面

### 4.1 必须改

| 文件 | 位置 | 原因 |
|---|---|---|
| `.env` | `OCR_SERVICE_URL` | 切到 71 新服务 |
| `backend/main.py` | `:162` | `engine_version` 硬编码 1.6 |
| `frontend/src/components/UploadArea.vue` | `:59` | 下拉标签 1.6 |
| `frontend/src/stores/upload.js` | `:22` | 注释 1.6 |
| `backend/api/admin_settings_router.py` | `:41-43` | `ppocrv6_service_url` 不在管理面板 |
| `backend/services/task_engine.py` | `:228/278/352`（基线 HEAD `2484029`） | `recognize_pdf` 未传实际页数；`:292` 是 `recognize_image` |
| `docs/API.md`、`docs/PaddleOCR API说明文档.md`、`docs/PP-OCRv6部署与API说明.md`、`CHANGELOG.md`、`CLAUDE.md` | 多处 | 版本/引擎说明 |

### 4.2 建议改

- `backend/services/ocr_client.py`
  - `OCRClient` 单例在导入时固化 `base_url`（`:15-19`、`:250`），管理面板改地址不热生效；改为每次调用读取 `get_settings().ocr_service_url`，或提供 `reset()`。
  - 增加 503/504 退避重试，覆盖网关等租约/加载的 `queue_timeout` / `engine_unavailable`。
  - `skipImage` 保留但标注 HPS 专用；1.8 不识别，当前不使用。
- `backend/services/task_engine.py`：用 pypdf 读取 PDF 实际页数并传给 `recognize_pdf`，让 195 页超时按 195 页计算。
- `frontend/src/views/ApiGuide.vue:187-188`：引擎说明与 1.8 对齐。

### 4.3 引擎键决策

`engine=vl16` 已落库并写入 API 契约：

- `backend/models/task.py:32`
- `backend/api/ocr_router.py:148`（白名单，非法值回落 `mineru`）
- `backend/api/convert_router.py:90`
- 历史 `tasks.engine` 行

**决策：保留 `vl16` 作为稳定标识，展示名改为“PaddleOCR-VL 1.8”；同时接受 `vl18` 作为别名。** 这样外部调用和历史任务不受影响。

## 五、71 部署方案

### 5.1 路线对比

| 路线 | 优点 | 缺点 | 适用 |
|---|---|---|---|
| PaddleX Serving（native 单进程） | 最简单，一个容器；官方 GitHub 路线 | 官方定位“快速验证”，动态图显存有尖峰 | 先跑通、功能验证 |
| PaddleX Serving + vLLM 两进程 | 稳定、吞吐好 | 两个容器；版本必须配对 | 生产 |
| HPS 3.8 | `/layout-parsing` 契约最接近现状；有 `HPS_INFERENCE_TIMEOUT` | 组件多（FastAPI/Triton/vLLM）；并发默认 16 易 OOM | 需要高稳定/高并发 |

**本次在 71 用 PaddleX Serving 跑通**。5562 按接入要求最终归 Aster 网关；本次为临时直连（测试与当前生产临时使用），网关部署后应迁移到网关内的 VL 端口（如 7862），由网关统一串行 VL 与 PP-OCRv6。当前 08 已指向 `71:5562`。

### 5.2 关键配置

- 页数：显式确认 `Serving.extra.max_num_input_imgs: null`（官方 1.8 YAML 与本次部署配置均为 `null`；HPS 在 `paddlex_hps_PaddleOCR-VL-1.8_sdk/server/pipeline_config.yaml`）。不要依赖省略默认值（省略时只处理前 10 页）。
- 超时：服务端/网关超时必须 ≥ **5910s**（普通）/ **≥8865s**（高精度，传 `num_pages=195` 时）；若仍按 50 页估算，则 ≥2340s。实测 vLLM 195 页 116.1s，余量充足。
- 后处理模型：`restructurePages=true` 且 ≥2 页时会跑 CPU 文档后处理，首次需下载后处理模型；离线环境预置 `PADDLEX_DOC_POSTPROCESS_MODELS`。
- 并发：HPS 默认 `HPS_MAX_CONCURRENT_INFERENCE_REQUESTS=16`，24G 单卡建议先 2–4；Triton `max_batch_size=8`。
- 版本配对：产线 `pipeline_version=v1.8` 与 VLM 服务 `PaddleOCR-VL-1.8-0.9B` 必须一致。

### 5.3 显存预期

- 0.9B VLM 的 vLLM 单进程约 4.2GB（社区参考值，不含版面、方向、矫正模型和框架开销）。
- PP-DocLayoutV4、方向/矫正模型体积较小。
- 本次 71 实测：vLLM 0.4 + 产线约 **6.7GB**，MinerU 约 **11.4GB**，合计约 **18.3GB / 24GB**，可共存。
- 源文档按 VL 整体约 17GB 估算；1.8 实测明显更小，但仍建议后续接入 Aster 租约网关做严格串行。

## 六、风险与验证项

| # | 风险/验证项 | 处理 |
|---|---|---|
| 1 | `max_num_input_imgs` 实际值 | 检查产线 YAML/HPS SDK 配置；195 页 PDF 实测不截断 |
| 2 | 服务端默认超时 600s 太短 | 服务端/网关超时 ≥5910s（普通）/≥8865s（高精度）；PaddleX Serving 注意 Uvicorn/网关超时 |
| 3 | 503/504 等待语义 | UI 增加退避重试；或网关阻塞等待并放宽超时 |
| 4 | `restructurePages` 后处理模型 | 首次运行确认模型下载成功；离线预置 |
| 5 | 显存与 MinerU 串行 | 先停 MinerU 测试；再实测共存 |
| 6 | 镜像/模型拉取 | 71 外网可达；预留 8G+13G 镜像与模型空间 |
| 7 | 1.6→1.8 无官方迁移承诺 | 保留 1.6 镜像/地址，做回滚演练 |
| 8 | `OCRClient` 单例不热生效 | 改为动态读取 settings；切换地址后重启也写进操作手册 |

## 七、验收清单

- [ ] 71 VL-1.8 服务健康，`POST /layout-parsing` 单图/PDF 正常。
- [ ] 20 页 PDF 返回 20 页；195 页 PDF 全量返回，不被 `max_num_input_imgs` 截断。
- [ ] 高精度模式 `maxPixels≈10MP` + `vlmExtraArgs.table_max_pixels` 生效。
- [ ] `restructurePages` / `mergeTables` / `relevelTitles` 生效。
- [ ] UI `vl16` 与 `vl18` 别名都能提交；历史 `vl16` 任务不受影响。
- [ ] 图片、PDF、Office→PDF、CAD→PDF 四条路径结果正确。
- [ ] 503/504 时任务按退避重试，不立即失败。
- [ ] UI 顶栏/`/api/version` 显示 1.8。
- [ ] 回滚：地址改回 1.6，任务正常。

## 八、实测结论（2026-12-12）

| 项 | 结果 |
|---|---|
| native 单进程 1 页 A1 | 208.6s（太慢，仅用于接口验证） |
| vLLM 1 页 A1 | **8.7s** |
| vLLM 4 页 | 1.6s |
| vLLM 64 页 | 19.2s |
| vLLM 195 页 | **116.1s，`pages=195` 未被截断** |
| 高精度 1 页（UI 端到端） | 10.2s |
| GPU 占用 | vLLM 0.5 时约 11.7GB；生产 0.4 时约 6.7GB（+ MinerU 11.4GB ≈ 18.3GB） |
| 四条路径 | 图片 / PDF / Office(DOCX) / CAD(DWG) 全部 completed |
| 引擎键 | `vl16`、`vl18` 均通过 |
| 页数/重试加固 | 100000 页 → 超时上限 10800s；重试总预算生效 |
| 08 生产 | 已切到 **1.3.7 / PaddleOCR-VL-1.8**；VL 4 页 5.3s、MinerU 1 页 20.2s |

**生产共存方案**：vLLM `gpu-memory-utilization=0.4`、`max-model-len=16384`，先起 vLLM + 产线，再加载 MinerU；VL 约 6.7GB + MinerU 约 11.4GB ≈ 18.3GB / 24GB。显存余量约 6GB，若 MinerU 与 VL 同时处理超大文件仍可能紧张，建议后续接入 Aster 租约网关做严格串行。

## 九、参考来源

- [PaddleOCR 官方仓库](https://github.com/PaddlePaddle/PaddleOCR)
- [PaddleOCR-VL-1.8 简介](https://www.paddleocr.ai/latest/version3.x/algorithm/PaddleOCR-VL/PaddleOCR-VL-1.8.html)
- [PaddleOCR-VL 使用教程（/layout-parsing 契约）](https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/pipeline_usage/PaddleOCR-VL.md)
- [PaddleX PaddleOCR-VL-1.8 产线配置](https://raw.githubusercontent.com/PaddlePaddle/PaddleX/release/3.8/paddlex/configs/pipelines/PaddleOCR-VL-1.8.yaml)
- [HPS 部署 README](https://raw.githubusercontent.com/PaddlePaddle/PaddleOCR/main/deploy/paddleocr_vl_docker/hps/README.md)
- [PaddleX Serving Guide](https://paddlepaddle.github.io/PaddleX/latest/pipeline_deploy/serving.html)
- [VL 1.6 部署与显存实测参考](https://paddleocr.dev/zh/paddleocr-vl)
