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


## 步骤 4：UI 端到端

- 待补（由端到端代理追加）。

## 步骤 5：回滚与收尾

- 待补。

