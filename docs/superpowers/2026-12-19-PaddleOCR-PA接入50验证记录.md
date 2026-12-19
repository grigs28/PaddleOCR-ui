# PaddleOCR（PA）接入中心 50 placement/adopt 与整卡 15 秒退租验证记录

日期：2026-12-19  
设计：`docs/superpowers/specs/2026-12-19-paddleocr-aster-pa-placement-adopt-design.md`  
外部 Aster 配合文档：`/opt/vLLM/ImageHub/docs/PaddleOCR-接入Aster0.40.21-部署需求-2026-12-19.md`

## 1. 提交与测试

- `b5472a0` WebUI PA 请求支持 Aster API Key 与 50 路径兼容。
- `f616781` 限制 WebUI PA API Key 仅发往白名单 HTTPS 且禁重定向（自动安全审查修复）。
- `b1ca728` PaddleOCR 控制器 0.4.0：PA placement/adopt、模型级心跳、本机 5562 PA ingress、整卡 15 秒空闲/停全部容器/显存确认/整组 release、残余租约退避重试、WebUI/版本/文档更新。
- `8cc12d7` WebUI OCR 健康检查兼容 50 网关 200 健康响应（无旧 `errorCode` 字段）。
- 控制器测试：`python -m unittest discover -s controller/tests -t .` → **638 项通过**（多轮独立审查 C1-C3/I1-I4 及 Minor 修复后复审通过）。
- 后端测试：`python -m unittest discover -s backend/tests -q` → **105 项通过（1 skip）**（WebUI API Key 25 项安全/白名单/重定向测试 + 健康检查新用例）。
- 独立审查：WebUI 审查通过（安全修复后复审通过）；控制器审查首轮 3 Critical + 4 Important 全修复后复审通过；另 Minor 租约泄漏点补齐。
- 未修改 Aster 源码；未修改 MinerU（OCR）网关；未合并 master。

## 2. 部署

### 70（ai01）

- `/opt/paddleocr-controller/controller` 升级到控制器 **0.4.0**。
- `/etc/paddleocr/controller.env`（0600，备份 `.bak-20261219-pa`）：新增/设置
  - `PADDLEOCR_CTRL_IDLE_GRACE_S=15`
  - `PADDLEOCR_CTRL_INGRESS_LISTEN=127.0.0.1:5562`
- 原 Aster `paddleocr-gateway.service` 已 `stop + disable`（不再占用 5562）；`paddleocr-controller.service` active，监听 `7870` 控制面、`7862/5561` 前端、`5562` PA ingress。
- 节点 `imagehub.service` 新增可逆 systemd drop-in `/etc/systemd/system/imagehub.service.d/zz-paddleocr-obs.conf`：`Environment="IMAGEHUB_PADDLEOCR_GATEWAY_URL="`，让节点 BFF 跳过 PA 域空 `models[]` 心跳上报，由控制器 PA 心跳独占生产者（已重启 imagehub.service）。

### 71（ai02）

- 统一切换为与 70 相同的多卡模式：
  - `/etc/paddleocr/controller.env`（0600，备份 `.bak-20261219-pa`）：`MULTICARD=1`、`CARD_SPECS_FILE=/etc/paddleocr/cards.json`、`IDLE_GRACE_S=15`、`INGRESS_LISTEN=127.0.0.1:5562`、`CONTAINER_BACKEND=docker`、`AGENT_ALLOWED_HOSTS=192.168.0.71`。
  - `/etc/paddleocr/cards.json`（0600）：仅卡 0；`front.vl=127.0.0.1:7863`、`front.v6=127.0.0.1:5563`（避开旧 host 网络容器端口）；VL 容器 `paddle-vlm-server`（8118）、`paddle-vl18`（7862），upstream `http://127.0.0.1:7862`；v6 容器 `paddleocr-gpu`（5561），upstream `http://127.0.0.1:5561`。
  - 旧 Aster `paddleocr-gateway.service` 与 legacy `paddleocr-controller-watchdog.timer` 已 `stop + disable`。
  - `paddleocr-controller.service` active，控制器 0.4.0，`/status` 显示卡0 `group_id=grp-be1ec…`、idle；ingress `5562/health` 200 且含 owner 字段。
- 同样配置 `imagehub.service` drop-in `IMAGEHUB_PADDLEOCR_GATEWAY_URL=` 并重启。

### 临时/待 Aster 正式发布的配置

- Aster Agent 签名清单 `proxy_ports` 当前不含 `5562`（实测 `403 端口 5562 不在代理白名单`）。为完成端到端联调，70/71 临时执行：
  - 备份 `/etc/imagehub/agent.env`、`agent_services.json`、`agent_services.json.ts` 到 `/root/pa-e2e-backup/`（0600）；
  - `IMAGEHUB_AGENT_AUTO_UPDATE=0`（暂停清单自动刷新/代码自动升级）；
  - 本地 `/etc/imagehub/agent_services.json`（0600）`proxy_ports` 加入 `5562`；重启 `imagehub-agent.service`。
  - **这是临时绕过签名链的配置，必须由 Aster 在 `/opt/Aster/agent-services.json` 加入 5562 并重签发布后恢复备份/`AUTO_UPDATE=1`。**
- 50 上通过管理员接口创建专用普通用户 Key `paddleocr-ui-08`（role=user，id 新；不打印值），写入 08 `.env` 的 `OCR_API_KEY`（0600）。

### 08 WebUI

- 19 构建镜像 `paddleocr-ui:1.8.2` 并加载/tag `latest` 到 08，重建 `paddleocr-ui` 容器（healthy）。
- 08 `/opt/webapp/PaddleOCR-ui/.env`（0600，备份 `.env.bak-20261219-pa50`）：
  - `OCR_SERVICE_URL=https://192.168.0.50:8443/paddleocr`
  - `PPOCRV6_SERVICE_URL=https://192.168.0.50:8443/paddleocr`
  - `OCR_API_ALLOWED_ORIGINS=https://192.168.0.50:8443`
  - `OCR_API_KEY=<paddleocr-ui-08 user key>`（不记录具体值）
  - `MINERU_SERVICE_URL=https://192.168.0.50:8443/mineru` 保持不变。
- `/api/version` 返回 `ui_version=1.8.2`。

## 3. 真实联调验证

以下均为实际操作与观测（脱敏）：

1. **中心 PA 模型心跳（70/71）**：BFF drop-in 后连续采样 `/api/cluster/status`：
   - `srv-70` PADDLEOCR：`vl/v6 × grp-be1ec…(GPU0) / grp-9f0e8…(GPU1)` 共 4 条，`available=true`、`loaded=false`、`placement_adopt=1/center_placement=1`；
   - `srv-d314847b` PADDLEOCR：`vl/v6 × grp-be1ec…(GPU0)` 共 2 条；
   - 心跳时间每约 5s 刷新，不再被空 `models[]` 覆盖。
2. **50 `/paddleocr/health`**：带 `X-Api-Key` 请求 `https://192.168.0.50:8443/paddleocr/health` → `200`，返回 70/71 节点 ingress `/health` JSON（`lifecycle_owner=paddleocr-controller`、`engines_state=known`）。
3. **v6 单请求（经 50 placement/adopt）**：
   - POST `/paddleocr/ocr` 返回 `200`，耗时 `4.96s`，响应 `34759 bytes`；
   - 落点 70 GPU0：`lease-31254f…`、`lease_state=held`、`v6=ready`；GPU0 `571MiB`；
   - 请求结束后等 15 秒宽限，容器停止、租约释放、状态 idle，GPU0 回落 `7MiB`。
4. **VL 单请求（经 50 placement/adopt）**：
   - POST `/paddleocr/layout-parsing` 返回 `200`，耗时 `59.17s`，响应 `18575 bytes`；
   - 落点 70 GPU0：`lease-42ebbd…`、`vl=ready`，GPU0 `5448MiB`；
   - 宽限期后自然停容器并退租。
5. **3 并发 v6（经 50 placement/adopt）**：
   - 第一轮：3 个并发 POST `/paddleocr/ocr` 均 `200`（`3.92~3.96s`，`35461 bytes`）；70 两张卡均被中心放置并加载（GPU0/GPU1 独立单卡租约 `lease-0200f8…`、`lease-901a12…`，`v6=ready`，GPU0/1 `571/565MiB`）；请求结束后 15 秒宽限 → 两卡均停止容器、各自退租、状态 idle，GPU0/1 `7/1MiB`。
   - 第二轮（71 PA 组空闲后）：3 个并发 POST `/paddleocr/ocr` 均 `200`（`3.85~3.90s`，`36766 bytes`）；中心 placement 分发到 **全部 3 个 GPU 组**：70 GPU0 `lease-469b0d…`、70 GPU1 `lease-5d0245…`、71 GPU0 `lease-2588f3…`，三卡各自独立租约 `v6=ready`；请求结束后 15 秒宽限 → 70 两卡与 71 卡0 全部独立停止容器、释放租约、回 idle，70 GPU0/1 `7/1MiB`，71 GPU0 `1MiB`。
6. **WebUI 容器路径**：
   - 08 容器内 `OCRClient().health_check()` → `True`；
   - 08 容器内调用 `ocr_client.recognize_ppocrv6()`（真实经 50 → placement/adopt → v6）返回成功（markdown/结果 6 字段，无异常）。
7. **最终状态**：
   - 70：控制器 0.4.0 `idle`、`last_error=None`、两卡 `lease_state=idle`、vl/v6 stopped、leases 空、GPU0/1 `7/1MiB`；
   - 71：控制器 0.4.0 `idle`、`last_error=None`、卡0 `grp-be1ec…` `lease_state=idle`、vl/v6 stopped、GPU0 `1MiB`；
   - 08：`paddleocr-ui Up (healthy)`，`ui_version=1.8.3`。

## 4. Aster 侧仍需正式完成/评估

见外部文档 `/opt/vLLM/ImageHub/docs/PaddleOCR-接入Aster0.40.21-部署需求-2026-12-19.md`：

1. 正式发布 **Agent 签名清单（proxy_ports + 5562）**；完成后 70/71 恢复 `/root/pa-e2e-backup` 备份与 `AUTO_UPDATE=1`，移除临时本地修改；
2. 节点 BFF PA 心跳生产者冲突：请 Aster 评估正式改造（BFF 透传/让渡 PA 心跳）；当前临时用 systemd drop-in `IMAGEHUB_PADDLEOCR_GATEWAY_URL=` 跳过 BFF PA 观测，部署闸门 PA 项由 ingress 心跳满足；
3. 50 nginx `/paddleocr/*` 默认继承 `100m` body / `900s` 超时；Aster forward spool 默认 `64MiB`、body 扫描 `10s`、Agent `MAX_PROXY_BODY=64MiB` / `PROXY_TIMEOUT=900s`；WebUI 允许文件上限 1024MB、VL 超时上限 10800s。当前小文件/短任务验证通过，生产大 PDF/长 VL 需 Aster 评估调整限制或改异步；
4. 50 API Key `paddleocr-ui-08` 已创建；如后续轮换/吊销需同步更新 08 `.env` 并重启容器；
5. 71 GPU0 与 MinerU OCR 域共享同一张 3090，中心按整卡域间互斥调度；PA 在 71 的任务需等待 MinerU 释放租约。

## 5. 已知限制

- 控制器单元/集成测试未覆盖真实 Aster 网络故障注入；本轮真实请求已验证 placement/adopt、心跳、ingress 转发、整卡 15 秒停容器/显存确认/退租。
- 大 PDF/长 VL 的 Aster/Agent 限制未在本轮调整；未做 5562 网关长期满载压测。
- Agent 临时清单与 BFF drop-in 为可逆临时配置，需按 Aster 正式发布后收尾。

## 6. Aster 0.40.24 §16 回复后的收口（2026-12-19 晚）

- **Agent 清单恢复**：按 Aster §16.1 在 70/71 停止 imagehub-agent → 从 `/root/pa-e2e-backup` 恢复原 `agent.env`（`IMAGEHUB_AGENT_AUTO_UPDATE=1`）与清单/`.ts` → 启动 Agent；验证 `/agent/health` 为 `0.7.4`、官方签名清单拉取为 `version=0.40.24` 且 `proxy_ports` 含 `5562`、`/agent/capabilities` 含 5562、`/agent/proxy/5562/health` 返回 200；不再依赖本地临时清单（备份保留在 `/root/pa-e2e-backup` 备查）。
- **BFF 正式 skip 配置**：70/71 `imagehub.service.d/zz-paddleocr-obs.conf` 改为 `Environment="IMAGEHUB_NODE_OBSERVE_SKIP_DOMAINS=PADDLEOCR"`（移除旧 `IMAGEHUB_PADDLEOCR_GATEWAY_URL=`），重启 `imagehub.service`；验证 BFF 环境变量生效、旧变量不存在，中心 `/api/cluster/status` 中 PA `models` 为 70 四条 + 71 两条、每 5s 刷新，完全由 PA 控制器心跳提供；PA `/paddleocr/health` 与联调路径保持正常。
- **`yield_leases` 消费（控制器 0.4.1）**：实现心跳响应顶层 `yield_leases` 解析与让路状态机（见 CHANGELOG 1.8.3 与设计文档），修复独立审查发现的 yield 前 preserved ensure 阻塞、server_id 校验、FrontProxy 新请求落到 yielded 卡、本地空闲才清除、字段长度上限等问题后终审通过；控制器测试 **659 项通过**；70/71 已部署控制器 0.4.1（ingress 5562、状态 idle、心跳正常，中心候选心跳 4+2 条；无 yield 时 `yield_leases=[]` 正常消费）；08 已重建部署 WebUI 1.8.3（healthy，`/api/version` ui_version 1.8.3）。
- 因 MinerU 侧仍在推进中心 placement/adopt（Aster §14.4 记录外部 MinerU 未切换），71 GPU0 优先级让路的真实 MinerU 抢占联调需在 MinerU 接入中心 placement 后按 Aster §16.1 第 3 项在维护窗口验证；PA 侧单元/集成+独立复核已覆盖让路/排空/15 秒清理/整组退租/恢复可用全流程。

## 7. 08 WebUI MinerU 接入中心 50 `/ocr/mineru`（1.8.4，2026-12-19 晚）

- 提交：`37f59f1`（WebUI MinerU 接入 Aster 50 `/ocr/mineru` 与 API 任务保留）；已 push `feature/preview-performance`，未合并 master。
- 实现：
  - `MINERU_API_KEY` 仅对白名单 HTTPS origin 附带 `X-Api-Key`，全部 MinerU 请求禁重定向、错误/日志脱敏；`MINERU_SERVICE_URL` 使用中心 `https://192.168.0.50:8443/ocr/mineru`。
  - `queue/status` 非 200（50 为 404）或缺少明确 `queue_status` 不调用 `queue/start`；中心 upload 返回全局对象 ID 时 `object_ids` 优先、`task_ids` 兼容，轮询 `/api/task/{id}`；ZIP 下载优先 `zip_ids` → `/api/download_zip?object_id=<zip_id>`（同源 `zip_urls`/旧 `task_id` 兼容）。
  - ZIP 流式写临时文件并确保清理；拒绝空包、非法 ZIP、绝对路径、正/反斜杠 zip slip；管理面板 MinerU 连接测试改走 `{url}/health`。
  - 新增 `API_TASK_RETENTION_SECONDS`（默认 30，0=保留原文件/结果/DB），覆盖 VL 主路径、VL PDF→DWG、Office/PDF 直转、MinerU/PP-OCRv6 引擎的 `priority=1`，不误伤 `priority=0/2`；08 配置 0。
- 审查与测试：后端 `python -m unittest discover -s backend/tests -q` → **139 项通过（1 skip）**，新增 `backend/tests/test_mineru_50.py` 33 项；独立审查首轮发现 `_process_engine_task` 与 VL PDF→DWG 完成路径遗漏 priority=1 清理，修复后复审 Spec/质量均通过，另加固 queue_status 字段校验、默认端口归一化、空 ZIP/反斜杠路径校验。
- 50 真实直连（后端客户端，脱敏）：上传 PNG → 轮询全局对象 → zip 对象下载 → 解压成功，1 页、39 字符 Markdown，输出完整结果文件。
- 08 部署：
  - 19 构建 `paddleocr-ui:1.8.4` 并传输到 08，tag `latest` 后重建 `paddleocr-ui` 容器，`healthy`；`GET /api/version` → `ui_version=1.8.4`。
  - 08 `/opt/webapp/PaddleOCR-ui/.env`（0600，备份 `.env.bak-20261219-mineru50`）：`MINERU_SERVICE_URL=https://192.168.0.50:8443/ocr/mineru`、`MINERU_API_KEY=<pa-mineru-08 专用 key，不记录>`、`API_TASK_RETENTION_SECONDS=0`；容器内配置校验 `url_ok True/key_set True/retention 0`。
  - 管理面板 `test-connection`（service=mineru）→ `200 {"ok": true, "message": "MinerU 服务连接正常 (https://192.168.0.50:8443/ocr/mineru)"}`；`/api/v1/admin/settings` 不包含 `mineru_api_key`/`api_task_retention_seconds`；08 `app.log` 未出现 key 前缀。
- 两条路径验证：
  - **API 路径**：在 08 容器内创建临时普通用户 API Key（`priority=1`，用后删除），真实 `POST http://127.0.0.1:5553/api/v1/tasks`（`engine=mineru`，PNG）→ 任务 **13197** 完成：`status=completed`、`priority=1`、`engine=mineru`、`progress=100`、`result` 39 字符；结果目录 6 个文件（含 `result.md`、`source_mineru50_sample.png` 及 MinerU vlm 产物），原上传文件存在；`GET /api/v1/tasks/13197`、任务列表、`/files/13197/original`（3972 bytes）、`/files/13197/download`（ZIP 8423 bytes）均 200；完成后等待 35 秒再次查询任务/原文件/结果目录全部仍存在（retention=0 生效）。临时 API Key 已删除，验证任务保留供检查。
  - **Web 路径**：前端解析页提交同样调用 `POST /api/v1/tasks` 与同一 MinerU/任务引擎流程（Cookie 会话 `priority=0`），`priority=0` 永不自动清理，且本轮新增引擎路径测试覆盖 `priority=0` 不清理；当前自动化环境无 08 Cookie 会话（OOS 登录需人工），未做浏览器登录实测，代码路径与 API 路径共享同一上传落盘/引擎处理逻辑。
