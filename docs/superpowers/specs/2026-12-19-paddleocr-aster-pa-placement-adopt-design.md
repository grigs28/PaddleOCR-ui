# PaddleOCR 接入 Aster 0.40.21 placement/adopt 与整卡 15 秒退租设计

日期：2026-12-19  
状态：已实施（控制器 0.4.0；部署验证见 `docs/superpowers/2026-12-19-PaddleOCR-PA接入50验证记录.md`）  
分支：`feature/preview-performance`

## 1. 目标

- PA（PADDLEOCR）域一张 GPU 卡对应一份中心域级 GPU 组租约；VL 和 v6 共卡共享同一 `lease_id/epoch`。
- 通过 Aster 50 的 `/paddleocr/*` 路由（placement + adopt）接入多机调度；外部控制器负责模型级心跳、placement adopt、模型加载与租约生命周期。
- 单卡 VL/v6 全部空闲 15 秒后：停止该卡全部容器 → 确认显存 `<=1024MiB` → 整组退租；停止/显存确认/退租失败保留租约并指数退避持续重试直到退租成功。
- 71 统一为与 70 相同的多卡控制器模式；08 WebUI 可改接 50 `/paddleocr/*` 并携带 Aster API Key。

## 2. 中心契约（Aster 0.40.21）

- 路由：`POST /paddleocr/layout-parsing`（model=vl）、`POST /paddleocr/ocr`（model=v6）、`GET /paddleocr/health`；SSO 会话或 Aster API Key 鉴权。
- placement 头：`X-Aster-Placement-Id / Request-Id / Attempt-Id / Model / Group-Id / Gpus / Workers / Mem-Budget-Mb`。
- 组 id：`grp-` + `sha256(json.dumps(["PADDLEOCR", sorted(gpus)], ensure_ascii=False, separators=(",", ":")).encode())[:40]`；当前单卡组示例 `[0] -> grp-be1ec…`、`[1] -> grp-9f0e8…`。
- canonical `lease_shape`：单卡 `{gpus:[gpu], workers:1, mem_budget_mb:0, cards:1, capacity:1, workers_map:{str(gpu):1}}`；顶层 `workers/cards/capacity/workers_map` 是模型 profile。
- `POST /api/cluster/lease/adopt`（`X-Agent-Token`）：请求体仅 `placement_id/request_id/attempt_id/domain/model/group_id/gpus/workers/mem_budget_mb`；返回同租约 `lease_id/epoch/expires_at/...`；vl/v6 同组复用同一租约。
- 模型级心跳：每 5s `POST /api/cluster/lease/heartbeat`，TTL 15s；顶层 `lease_id=""`、`epoch=0`；`models[]` 每卡 vl/v6 各一条，同卡同 `group_id`，`available/loaded/actual_gpus/placement_adopt=1/center_placement=1` 等严格类型。
- 节点错误契约：adopt 前拒绝返回严格 `not_admitted`（`{"error":"not_admitted","executed":false,"placement_id":...}`，HTTP 400/429/503）；adopt 网络超时/adopt 成功后失败一律普通错误，不能返回 not_admitted；adopt 返回 404/409/410 映射 not_admitted 400。

## 3. 控制器实现

### 3.1 组/租约
- `controller/center_config.py`：中心 group id 与 canonical shape 计算。
- `controller/lease.py`：`adopt`、`heartbeat`、严格响应/lease_shape 校验、非 2xx 状态优先分类、release/renew 语义。
- `CardState` 每卡一份 lease 共享 vl/v6 槽；`paddleocr-gpu-<gpu>` 旧组 id 全部替换为 `grp-...`。

### 3.2 整卡生命周期
- `MultiCardService` 新增 `adopt_placement`、placement pending/active 唯一 reservation key、每卡 adopt 清理锁与 `adopting_inflight` 保护。
- 整卡空闲判定：vl/v6 两个槽均无 active/proxy/加载任务/排队；空闲满 `idle_grace_s`（上限放开 300，部署 15）后先停 v6、再逆序停 VL；显存阈值通过才 release。
- 任何阶段失败（停止、显存确认、release、adopt 清理/校验失败、orphan lease）：
  - 保留租约，进入残余租约队列/卡 error，按指数退避持续重试；
  - 停止容器幂等；
  - 404/409/410/LeaseConflict 视为已释放；
  - 卡在租约真正释放前拒绝新 placement/ensure，`available=false`。
- `shutdown` 取消任务、停止所有状态卡容器、对卡租约与残余队列去重做有界重试释放。
- stopping/releasing/cleaning/error 阶段新 placement 在调用中心 adopt 之前直接拒绝（not_admitted retryable），不中断停止、不产生双释放。

### 3.3 PA ingress（本机 5562）
- `controller/pa_ingress.py` + `PADDLEOCR_CTRL_INGRESS_LISTEN`（70/71 为 `127.0.0.1:5562`，替代旧 Aster gateway）。
- placement 请求：严格解析头 → adopt → 绑定指定卡 → 加载/排队目标引擎（可共卡另一引擎，共享 lease）→ 流式转发到 `cards.json` upstream → finally 释放占用。
- 非 placement 直连兼容：`ensure/touch/front` 路径保留，绝不调用 adopt；placement 流量绝不走 acquire。
- `/health` 保留 `ok/gateway/domain/lifecycle_owner/lease_management/container_management/controller/engines/engines_state/serving/waiting/oldest_wait_s` 字段，兼容节点 BFF 与 71 legacy owner 探测（如仍启用）。
- `/health` 异常 fallback 结构完整、POST /health 405；路径/Host/回环 upstream 校验、无重定向、流式大响应支持、错误脱敏。

### 3.4 心跳
- `controller/pa_heartbeat.py::HeartbeatLoop`：默认 5s 绝对节拍、启动立即发送、停止取消；任务意外退出记录可见错误。
- payload 由 `MultiCardService.heartbeat_payload()` 生成：按 `_allowed_gpus` 的每卡 vl/v6 模型条目；`active/queue/oldest_wait_s/available/loaded/actual_gpus` 来自真实卡槽状态。

## 4. 71 统一到 70

- 71 将使用 `PADDLEOCR_CTRL_MULTICARD=1`、`/etc/paddleocr/cards.json`（唯一卡 0，前端新回环端口，VL 容器 `paddle-vlm-server/paddle-vl18`、v6 `paddleocr-gpu`），停用 `paddleocr-gateway.service` 与 legacy watchdog，使用本控制器 ingress 监听 5562。
- 中心 PA 配置 71 `gpus=[0], cards=1` 不变；租约组变为 `grp-be1ec…` 单卡组。

## 5. 08 WebUI

- 新增 `OCR_API_KEY`、`OCR_API_ALLOWED_ORIGINS`（默认 `https://192.168.0.50:8443`）；`backend/utils/pa_auth.py` 仅对 HTTPS 且 origin 命中白名单的目标附带 `X-Api-Key`；PA 请求/健康检查/管理面板测试连接一致，禁重定向，密钥不进入日志/异常/API。
- 部署 `.env` 可设 `OCR_SERVICE_URL`/`PPOCRV6_SERVICE_URL=https://192.168.0.50:8443/paddleocr`，保持 MinerU 走 50 `/mineru`；08 容器 CA/`SSL_CERT_FILE` 已就绪。

## 6. Aster 侧待配合（部署验证记录里跟踪）

详见外部 Aster 文档 `/opt/vLLM/ImageHub/docs/PaddleOCR-接入Aster0.40.21-部署需求-2026-12-19.md`：

1. Agent 签名清单 `proxy_ports` 增加 `5562` 并重签发布；
2. 节点 BFF PA 心跳缺少 `models[]` 且每 5s 覆盖：需 Aster 让 BFF 透传/让渡 PA 心跳（或确认使用节点 systemd drop-in 关闭 BFF PA 观测，由本控制器独占心跳）；
3. 50 API Key（建议专用 `role=user` key `paddleocr-ui-08`）；
4. 50 nginx `/paddleocr/` 缓冲/超时与 Aster forward spool 64MiB/扫描10s/Agent 64MiB/900s 常量对生产大 PDF/长 VL 请求的限制需评估。
