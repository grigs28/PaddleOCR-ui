# PaddleOCR 多卡按需控制器设计（70 验证版）

日期：2026-12-16  
状态：已实施（70 多卡验证，2026-12-17）  
分支：`feature/preview-performance`

## 1. 目标

在保持 71 单卡行为不变的前提下，让 PaddleOCR 控制器在 70 上支持：

1. 从中心 `/api/cluster/config` 拉取本服务器 PADDLEOCR 允许使用的 GPU 和模型配置；
2. 中心只负责租卡/续租/退租和允许卡列表，控制器自己管理模型加载、实例数量、请求分发和空闲回收；
3. 每张卡最多加载 1 个 VL + 1 个 v6；VL 与 v6 可以共卡；
4. 请求按需加载：只有 VL 请求只加载 VL，只有 v6 请求只加载 v6，两者都有时同卡加载；
5. 并发任务多时按中心允许 GPU 列表逐张申请单卡租约（每卡独立 `group_id`），加载额外实例；
6. 某张卡上的实例全部停止、GPU 显存达标后，只释放该卡租约；
7. 70 使用多卡模式；71 继续使用现有 legacy 单卡模式，不受影响。

## 2. 非目标

- 不修改中心/Aster 代码；
- 不支持单卡多 worker、多卡单模型、跨机拼卡；
- 不修改 71 的租约、容器启停或 5562 网关行为；
- 不把模型实例扩展到多于 1 VL + 1 v6 / 卡；
- 不修改 MinerU（OCR）网关；只做 PaddleOCR。

## 3. 模式与配置

新增环境变量（`controller/config.py`）：

- `PADDLEOCR_CTRL_MULTICARD`：默认 `0`（legacy），70 设为 `1`。
- `PADDLEOCR_CTRL_CARD_SPECS_FILE`：多卡模式必填，JSON 文件路径（0600）。
- `PADDLEOCR_CTRL_INSTANCE_CAPACITY`：每实例并发容量，默认 `1`。
- `PADDLEOCR_CTRL_CONFIG_TTL_S`：中心配置拉取周期，默认 `60`。
- `PADDLEOCR_CTRL_CONTAINER_BACKEND`：`agent`（默认）或 `docker`；多卡容器不在 Agent manifest 时用 `docker`。

`cards.json` 结构：

```json
{
  "front": {
    "vl": {"listen": "127.0.0.1:7862"},
    "v6": {"listen": "127.0.0.1:5561"}
  },
  "cards": {
    "0": {
      "vl": {
        "containers": ["paddle-vlm-server-0", "paddle-vl18-0"],
        "health_urls": ["http://127.0.0.1:17862/health", "http://127.0.0.1:18118/health"],
        "upstream": "http://127.0.0.1:17862"
      },
      "v6": {
        "containers": ["paddleocr-gpu-0"],
        "health_urls": ["http://127.0.0.1:15561/health"],
        "upstream": "http://127.0.0.1:15561"
      }
    }
  }
}
```

- `front` 端口是 5562 网关固定转发的本地入口；
- 每张卡实例使用独立内部端口和容器名，绑定对应物理 GPU；
- 容器名、端口、upstream、health URLs 全部由该文件驱动，不在代码里写死。

## 4. 中心配置拉取

新增 `controller/center_config.py`：

- 用现有 `CENTER_URL` + `CENTER_TOKEN_FILE` + `CENTER_CA_FILE`，`GET /api/cluster/config`，header `X-Agent-Token`；3s 超时、禁重定向、响应上限 256KB。
- 解析本服务器 `server_id`、`epoch`、`revision` 和 `domains.PADDLEOCR`：
  - 有 `models`：`vl` 取 `models.vl.gpus`，`v6` 取 `models.v6.gpus`，`enabled=false` 视为不可用；
  - 否则取域级 `gpus` 给两个引擎；
  - 仅接受整数、非负、去重；不合法忽略该引擎并记录 `last_error`。
- 校验配置允许卡在 `cards.json` 中存在；不在本机配置的卡忽略。
- 拉取失败/401/中心不可达：保留上次成功配置（last-known-good），记录 `last_error`，不影响已有实例和租约。
- 启动拉取一次，后台每 `CONFIG_TTL_S` 刷新；配置变化只影响新的加载/租卡，不打断在途请求。

## 5. 租约与卡状态

- 每张卡一个独立租约：`group_id = "paddleocr-gpu-<gpu>"`，acquire `gpus:[gpu]`、`workers:1`。
- 复用 `LeaseClient`，扩展 `acquire(gpus=..., group_id=...)`；`LeaseInfo` 增加 `group_id`。
- 每张卡独立 renew、release；不使用自动扩容；同组形状固定单卡。
- 新卡 acquire 前如果同域有 unknown/expired 残留，中心会 400；控制器记录错误并重试/等待，不绕过租约。
- 只有卡上所有实例停止且 `gpu_used_mb(gpu) <= threshold` 才 release 该卡租约。
- 某卡租约丢失/过期：停止该卡实例、清理该卡，其他卡不受影响。

## 6. 实例与按需加载

- 每卡两个可能的实例槽：`card[gpu].engines.vl`、`card[gpu].engines.v6`；每槽一套容器，最多 1 个。
- `ensure(engine, request_id, wait_s)`：
  1. 增加该 engine 的 waiter；
  2. 计算需求：`需求 = 当前该 engine 已登记 active request_id 数 + waiter 数`；
  3. 需要的实例数 = `min(允许卡数, max(1, 需求))`；
  4. 已租/已加载实例不足时，优先在已有租约的卡上补另一引擎（共卡），其次按允许卡升序申请新卡并加载目标引擎；
  5. 等待至少一个可用容量槽（实例容量默认 1），登记 request_id，返回快照；超时返回 504/503 错误码。
- `touch(start/heartbeat/end)`：start 确保 request_id 已登记；heartbeat 更新时间；end 移除 active request_id 并更新 last_activity。
- 请求分发：
  - 控制器启动本地 HTTP 前端（`front.vl` / `front.v6`），供 5562 网关固定转发；
  - 前端只接收对应 engine 的请求，选择该 engine 的已加载实例（优先 active 最少且未满的），流式转发到实例 `upstream`；
  - 没有可用实例时短暂等待，超时返回 503 `engine_not_loaded`；
  - 转发期间记录实例 active；结束更新 last_activity。
- 空闲回收：
  - tick 每秒检查；某 engine 的 active request_id 和前端 active 都为 0，持续 `idle_grace_s`（最多 5 秒）后停止该 engine 在所有卡上的实例；
  - 某卡两个 engine 都没有加载/加载中后，检查 GPU 显存达标，释放该卡租约；
  - 停止失败只标记该卡/引擎 degraded 并退避重试，不释放未达标卡。

## 7. 状态与兼容

- legacy 模式完全走现有 `ControllerService`；多卡模式使用新的 `MultiCardService`，通过 `PADDLEOCR_CTRL_MULTICARD=1` 选择。
- `/health` 保持既有字段并返回聚合 `engines`（vl/v6 任一实例 loaded 即 ready）；多卡细节在鉴权 `/status`：
  - `cards`: 每卡 gpu/group_id/lease_id/epoch/expires_at/vl/v6 状态/active/health；
  - `config`: epoch/revision/server_id/allowed vl/v6/last_error；
  - `leases`: 每卡租约摘要。
- `/status` 不泄露 token。
- 5562 网关无需修改：继续调用控制器 `/ensure`、`/touch`，转发到固定本地前端端口。

## 8. 部署（70）

- 70 上准备每卡容器（GPU0/1 各 VL+v6，固定内部端口，RestartPolicy=no，绑定物理卡）；
- 部署控制器多卡模式与 cards.json、center/agent/controller token 文件（0600）；
- 若 Agent manifest 不含每卡容器名，使用 `PADDLEOCR_CTRL_CONTAINER_BACKEND=docker`，GPU 查询仍走 Agent；
- 70 的 5562 网关使用固定 upstream：VL `127.0.0.1:7862`、v6 `127.0.0.1:5561`，指向控制器前端；
- 71 保持 legacy 配置不变。

## 9. 验收

1. 中心配置 [0,1]：只来 VL → 租卡 0、只加载 VL；只来 v6 → 租该卡、只加载 v6；两者同时到 → 同卡加载 VL+v6，只有一条卡租约。
2. 2 个并发 VL 请求（容量 1）→ 租卡 0 + 卡 1，各加载 VL；卡 1 空闲后单独退卡 1，卡 0 保留。
3. 卡上无实例且 GPU 达标才退租；停止失败不退租。
4. 中心不可达/401/非法配置保留旧配置，不中断服务。
5. 租约丢失只影响对应卡。
6. 71 legacy 全部既有控制器测试通过。
7. 70 上真实通过控制器前端/5562 网关完成 VL、v6、VL+v6 和多卡并发验证，并记录清理与回退。
