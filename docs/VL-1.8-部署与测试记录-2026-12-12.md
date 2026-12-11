# VL 1.8 部署与测试记录

日期：2026-12-12  
分支：`feature/vl18-upgrade`  
设计：[2026-12-12-vl18-upgrade-design.md](superpowers/specs/2026-12-12-vl18-upgrade-design.md)  
计划：[2026-12-12-vl18-upgrade-plan.md](superpowers/plans/2026-12-12-vl18-upgrade-plan.md)

> 本文按步骤追加测试命令、输出与结论。

## 步骤 0：基线（只读）

| 项 | 结果 |
|---|---|
| 08 UI | `GET /api/version` → `1.3.0` / `PaddleOCR-VL-1.6-0.9B` |
| 71:5555 MinerU | 在线（302） |
| 71:5561 PP-OCRv6 | `{"errorCode":0,"errorMsg":"Healthy"}` |
| 71:5562 | 未监听 |
| 71 GPU | RTX 3090 24GB，占用约 1496 MiB |
| 71 资源 | 磁盘 2.7T 可用，内存 125G |
| 71 现有镜像 | `paddleocr-v6:gpu`（PaddleX 3.7.1 / Paddle 3.2.2），无 3.8 镜像 |

**结论**：基线记录完成；无变更。

## 步骤 1：研究分析落 docs

- 新增分析、设计、计划三份文档。
- `CHANGELOG.md` 升至 `1.3.1`。
- 测试：`git diff --check` 通过；Markdown 文件存在性检查通过。

## 步骤 2：UI 代码适配

### 2.1 代码改动

- `backend/config.py`：新增 `ocr_vl_version`、`ocr_retry_attempts`、`ocr_retry_backoff`。
- `backend/main.py`：`/api/version` 读取 `ocr_vl_version`。
- `backend/services/ocr_client.py`：
  - `base_url`、`_b64_chunk` 改为 property，每次读取 settings；
  - 503/504 与连接错误指数退避重试；
  - `skipImage` 标注为 HPS 专用。
- `backend/services/task_engine.py`：新增 `_count_pdf_pages`，三处 `recognize_pdf` 传入实际页数。
- `backend/api/ocr_router.py` / `convert_router.py`：`engine` 白名单接受 `vl18`。
- `backend/api/admin_settings_router.py`：新增 `ppocrv6_service_url`、`ocr_vl_version`、重试参数。
- 前端 `UploadArea.vue` / `upload.js` / `ApiGuide.vue`：展示 1.8，说明 `vl18` 别名。
- 文档 `docs/API.md`、`docs/PaddleOCR API说明文档.md`、`docs/PP-OCRv6部署与API说明.md`、`CLAUDE.md`：版本与引擎说明。

### 2.2 本地测试

```bash
python -m compileall -q backend
python -c "import backend.main"
python /tmp/vl18_test_retry.py
```

实际输出：

```text
OCR 服务返回 503（第 1/3 次），1s 后重试: engine loading
OCR 服务返回 503（第 2/3 次），2s 后重试: engine loading
OCR 服务返回 503（第 1/3 次），1s 后重试: engine unavailable
OCR 服务返回 503（第 2/3 次），2s 后重试: engine unavailable
PASS retry: 2x503 -> 200, requests=3
PASS fail: 3x503 -> error, requests=3: OCR 服务返回 503: engine unavailable
PASS dynamic base_url update
PASS page count: 195 pages, timeout=5910s (high_precision=8865s)
```

**结论**：编译、导入、重试、动态地址、195 页页数与超时公式均通过。

### 2.3 代码审查

- 待补：审查子代理结果。

## 步骤 3：71 部署 VL-1.8

### 3.1 镜像与配置

- 镜像：`ccr-2vdh3abv-pub.cnc.bj.baidubce.com/paddlepaddle/paddleocr-vl:paddleocr3.8-nvidia-gpu`（8.41GB）
- 镜像内版本：PaddleX 3.8.0 / PaddleOCR 3.8.0 / Python 3.10
- 默认配置 `/home/paddleocr/pipeline_config_vllm.yaml` 使用 `backend: vllm-server`；
  本次复制为 `/opt/paddle-vl18/pipeline_config_native.yaml` 并改为：
  - `genai_config.backend: native`
  - 删除 `server_url`
  - `VLRecognition.batch_size: -1`
  - 保留 `Serving.extra.max_num_input_imgs: null`
- 模型缓存：`/opt/paddle-vl18/paddlex` 挂载到容器 `/home/paddleocr/.paddlex`
- 模型源：`PADDLE_PDX_MODEL_SOURCE=ModelScope` + `PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True`
  （默认 HuggingFace Xet 下载无网络活动，切换 ModelScope 后约 47MB/s）

### 3.2 启动

```bash
docker run -d --name paddle-vl18 --gpus all --network host \
  -e PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True \
  -e PADDLE_PDX_MODEL_SOURCE=ModelScope \
  -v /opt/paddle-vl18/paddlex:/home/paddleocr/.paddlex \
  -v /opt/paddle-vl18/pipeline_config_native.yaml:/config/pipeline_config.yaml:ro \
  <镜像> paddlex --serve --pipeline /config/pipeline_config.yaml \
  --host 0.0.0.0 --port 5562
```

### 3.3 前置变更

- 测试前停止 MinerU：`docker stop mineru-web`（用户已授权）。
- GPU 占用：停前 1496 MiB → 停后 490 MiB → VL 加载后 **8693 MiB**。
- 恢复命令：`docker start mineru-web`（测试结束后执行）。

### 3.4 健康与样张

```text
GET http://192.168.0.71:5562/health
{"logId":"...","errorCode":0,"errorMsg":"Healthy"}  [200]
```

### 3.5 样张测试

#### 3.5.1 native 后端（首轮）

| 样张 | 页数 | 精度 | 结果 | 耗时 | 显存 |
|---|---|---|---|---|---|
| `01-2024.04公建供暖说明_t3(1)_t3-A1.pdf` | 1 | 普通 | `pages=1`，Markdown 5545 字符，structured 1 页，images 1 张 | **208.6s** | 13.1GB |

**结论**：接口与解析完全正确，但 native 后端单页 A1 图纸约 3.5 分钟，**不适合多页/195 页测试与生产**。下一轮切换 vLLM 服务。

样张测试结果见步骤 3.6（由测试代理追加）。

### 3.6 vLLM 后端

镜像：`ccr-2vdh3abv-pub.cnc.bj.baidubce.com/paddlepaddle/paddleocr-genai-vllm-server:paddleocr3.8-nvidia-gpu-vllm0.19.0`（22.8GB）

vLLM 服务：

```bash
docker run -d --name paddle-vlm-server --gpus all --network host \
  -v /opt/paddle-vl18/paddlex/official_models/PaddleOCR-VL-1.8:/models/PaddleOCR-VL-1.8:ro \
  -v /opt/paddle-vl18/vllm_backend_config.yaml:/config/vllm_backend_config.yaml:ro \
  <vllm镜像> paddleocr genai_server \
  --model_name PaddleOCR-VL-1.8-0.9B --model_dir /models/PaddleOCR-VL-1.8 \
  --host 0.0.0.0 --port 8118 --backend vllm \
  --backend_config /config/vllm_backend_config.yaml
```

`vllm_backend_config.yaml`：

```yaml
gpu-memory-utilization: 0.5
max-num-seqs: 32
```

产线 API（vLLM 配置，`server_url: http://127.0.0.1:8118/v1`）：

```bash
docker run -d --name paddle-vl18 --gpus all --network host \
  -e PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK=True \
  -e PADDLE_PDX_MODEL_SOURCE=ModelScope \
  -v /opt/paddle-vl18/paddlex:/home/paddleocr/.paddlex \
  -v /opt/paddle-vl18/pipeline_config_vllm.yaml:/config/pipeline_config.yaml:ro \
  <产线镜像> paddlex --serve --pipeline /config/pipeline_config.yaml \
  --host 0.0.0.0 --port 5562
```

实测结果：

| 样张 | 页数 | 精度 | 结果 | 耗时 | 备注 |
|---|---|---|---|---|---|
| `01-2024.04公建供暖说明_t3(1)_t3-A1.pdf` | 1 | 普通 | `pages=1`，7396 字符，structured 1 页，images 1 张 | **8.7s** | 对比 native 208.6s |
| `施工图上传管理操作指南.pdf` | 4 | 普通 | `pages=4`，3444 字符，structured 4 页，images 11 张 | **1.6s** | |
| `建筑信息模型设计制图标准   加水印.pdf` | 64 | 普通 | `pages=64`，268257 字符，structured 64 页 | **19.2s** | |
| `招标文件(1).pdf` | 195 | 普通 | **`pages=195`**，253801 字符，structured 195 页，images 5 张 | **116.1s** | **未被 `max_num_input_imgs` 截断** |

GPU 占用：vLLM 服务 + 产线 API 合计约 **11.7GB**（`gpu-memory-utilization: 0.5`）。
`Serving.extra.max_num_input_imgs: null` 生效，195 页全量返回。

**结论**：vLLM 路线比 native 快约 24 倍（1 页 208.6s → 8.7s），195 页 2 分钟内完成，满足 UI 超时要求。

### 3.7 安全审查修复（1.3.3）

自动安全审查发现两个资源耗尽风险，已修复：

1. **页数/超时无上限**：新增 `ocr_pdf_max_pages=2000`、`ocr_pdf_max_timeout=10800`，
   `recognize_pdf` 对页数和最终超时都截断。
2. **重试放大总时长**：新增 `ocr_retry_max_total=600`，整个调用（含重试/退避）有绝对截止时间；
   单次请求超时不重试；重试次数/退避仍受配置约束。

本地验证：

```text
PASS clamp: 100000 pages -> timeout=10800s (max)
PASS retry budget: elapsed=7.0s (<=5+2+eps), error=OCR 服务返回 503: unavailable
```




## 步骤 4：UI 端到端

### 4.1 native 后端首轮（UI 后端 5560，OCR 指向 71:5562）

| 项 | 结果 |
|---|---|
| 任务 | `id=13060` |
| 文件 | `01-2024.04公建供暖说明_t3(1)_t3-A1.pdf`（1 页） |
| engine | `vl16` |
| high_precision | true |
| 状态 | **completed** |
| 耗时 | 316s |
| 页数 | 1 |
| result | 5545 字符 |
| result_json | 有内容 |

**结论**：UI 上传 → 任务 → OCR → 结果落库 → 轮询完成，全链路正确；native 高精度 1 页 5 分钟，多页不可接受，切换 vLLM。

### 4.2 vLLM 后端

| 任务 | 文件 | engine | 精度 | 页数 | 状态 | 耗时 | result |
|---|---|---|---|---|---|---|---|
| 13062 | `施工图上传管理操作指南.pdf` | `vl18` | 普通 | 4 | completed | **5.2s** | 3444 字符 |
| 13063 | `01-2024.04公建供暖说明_t3(1)_t3-A1.pdf` | `vl16` | 高精度 | 1 | completed | **10.2s** | 7396 字符 |
| 13064 | `.test/v1.6/.../img_in_image_box_*.jpg` | `vl18` | 普通 | 1 | completed | **5.2s** | 195 字符（纯图片块） |
| 13065 | `/tmp/vl18_test.docx`（DOCX） | `vl18` | 普通 | 1 | completed | **10.2s** | 65 字符（含标题/段落） |
| 13066 | `.test/公建通用设计说明（绿建篇）20241227.dwg` | `vl18` | 普通 | 7 | completed | **140.8s** | 192331 字符（ACAD→PDF+DXF→VL） |

**结论**：图片、PDF、Office(DOCX)、CAD(DWG) 四条路径全部走通；`vl16` 与 `vl18` 两个引擎键都可用；高精度 1 页 10.2s。

### 4.3 安全审查修复后的回归

- 页数截断：100000 页 → `timeout=10800s`（上限）。
- 重试预算：永久 503、10 次重试、退避 10s、预算 2s → 总耗时 7.0s（`timeout 5s + 预算 2s`）。


## 步骤 5：回滚与收尾

### 5.1 测试环境清理

- 停止 19 的测试后端（5560）。
- 停止 71 的 VL 容器：`paddle-vl18`、`paddle-vlm-server`。
- 恢复 MinerU：`docker start mineru-web`，健康 `v0.10.7 / mineru 3.4.5`，网关 302。
- GPU 回到 490 MiB（MinerU 未加载，Aster 按需加载）。

### 5.2 回滚命令

```bash
# 71：停 VL、恢复 MinerU
docker stop paddle-vl18 paddle-vlm-server
docker start mineru-web

# 08：地址回滚（如需）
# /opt/webapp/PaddleOCR-ui/.env
# OCR_SERVICE_URL=http://192.168.0.70:5564
# docker compose -f /opt/webapp/PaddleOCR-ui/docker/docker-compose.yml up -d
```

### 5.3 08 生产切换（已完成）

08 部署方式（只读侦察）：

- 容器 `paddleocr-ui:latest`，`0.0.0.0:5553`，restart `unless-stopped`；
- compose：`/opt/webapp/PaddleOCR-ui/docker/docker-compose.yml`；
- 挂载：`/opt/webapp/PaddleOCR-ui/docker/data -> /app/data`、`/opt/webapp/PaddleOCR-ui/.env -> /app/.env`；
- 切换前：`1.3.0 / PaddleOCR-VL-1.6-0.9B`。

共存验证（71）：

- 调整 vLLM：`gpu-memory-utilization: 0.4`、`max-model-len: 16384`、`max-num-seqs: 32`；
- 顺序：**先起 vLLM + 产线，再加载 MinerU**（反过来 vLLM 启动 profiling 会失败）；
- 显存：VL（vLLM + 产线）约 6.7GB，MinerU 11.4GB，合计约 **18.3GB / 24GB**；
- MinerU 已加载时跑 VL 1 页：**8.7s 成功**。

切换步骤：

1. 19 构建镜像 `paddleocr-ui:1.3.5`，`docker save | ssh docker load` 传到 08；
2. 08 备份：`.env.bak-2026-12-12-vl18`，镜像备份 tag `paddleocr-ui:1.3.0-backup`；
3. 08 `.env`：
   - `OCR_SERVICE_URL=http://192.168.0.71:5562`
   - `OCR_VL_VERSION=PaddleOCR-VL-1.8-0.9B`
4. `docker tag paddleocr-ui:1.3.5 paddleocr-ui:latest`；
5. `cd /opt/webapp/PaddleOCR-ui/docker && docker compose up -d --force-recreate paddleocr-ui`。

切换后验证：

| 项 | 结果 |
|---|---|
| `/api/version` | `1.3.7 / PaddleOCR-VL-1.8-0.9B` |
| VL 任务（4 页，`vl18`） | **completed 5.3s**，3444 字符 |
| MinerU 任务（1 页，`mineru`） | **completed 20.2s**，6653 字符 |

### 5.4 回滚命令

```bash
# 08：镜像与 .env 回滚
docker tag paddleocr-ui:1.3.0-backup paddleocr-ui:latest
cp -a /opt/webapp/PaddleOCR-ui/.env.bak-2026-12-12-vl18 /opt/webapp/PaddleOCR-ui/.env
cd /opt/webapp/PaddleOCR-ui/docker && docker compose up -d --force-recreate paddleocr-ui

# 71：停 VL、保留 MinerU
docker stop paddle-vl18 paddle-vlm-server
```

### 5.5 结论

- UI 生产（08）已升级到 **1.3.7 / PaddleOCR-VL-1.8**（1.3.6/1.3.7 为文档与 NOTICE 同步，功能相同）。
- VL 与 MinerU 在 24GB 卡上共存（约 18.3GB），VL 与 MinerU 任务均正常。
- 剩余风险：显存余量约 6GB；若 MinerU 与 VL 同时处理超大文件，仍可能紧张，建议后续接入 Aster 租约网关做严格串行。

