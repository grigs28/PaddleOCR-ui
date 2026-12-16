# PaddleOCR 多卡控制器：中心配置拉取与按需加载流程

本文说明 70 服务器上 PaddleOCR 多卡控制器（`PADDLEOCR_CTRL_MULTICARD=1`）从中心拉取 GPU 配置、申请与释放租约、清空分配卡、启动模型容器、完成请求分发和空闲回收的实现流程。71 继续使用 legacy 单卡路径，不经过本文所述流程。

- 代码入口：`controller/__main__.py::_build_multicard_runtime`
- 核心服务：`controller/multicard.py::MultiCardService`
- 中心配置：`controller/center_config.py`
- 清卡：`controller/card_cleanup.py`
- 卡片与容器清单：`controller/multicard_config.py` + `/etc/paddleocr/cards.json`
- 本地请求前端：`controller/front_proxy.py`
- 控制面接口：`controller/api.py`

## 1. 组件与职责

| 组件 | 职责 |
|------|------|
| 中心（`CENTER_URL`） | 只做两件事：发布本服务器 PADDLEOCR 允许加载的 GPU 配置；提供单卡租约 acquire/renew/release |
| `CenterConfigClient` | 周期性 `GET /api/cluster/config`，解析允许 GPU 列表并保留 last-known-good |
| `LeaseClient` | 按卡 acquire/renew/release，单卡租约 `gpus=[gpu]`、`workers=1`、`group_id=paddleocr-gpu-<gpu>` |
| `CardCleaner` | 拿到某卡租约后确认 GPU 显存已空闲；被占用时调用本机 ImageHub 释放接口清空分配卡并轮询至阈值内，失败则放弃该卡租约、不加载模型 |
| `MultiCardService` | 每卡 1 个 VL 槽 + 1 个 v6 槽的状态机、需求计算、逐卡租约、容器启停、续租、空闲停止与退租 |
| `ContainerBackend` | `docker`（本机 Docker CLI）或 `agent`（Agent `docker.start/stop/ps`）启停预创建容器 |
| `AgentClient` | 通过 Agent `gpu.list` 查询指定物理 GPU 的已用显存 |
| `FrontProxy` | 在 `front.vl` / `front.v6` 本地回环端口接收 5562 网关转发来的推理请求，按实例负载转发到对应卡 upstream |
| 5562 网关（Aster） | 只调用控制器 `/ensure`、`/touch` 并把推理请求转发到固定前端端口，不负责选卡 |

中心与控制器之间的关系：

- 中心下发“这台服务器的 PADDLEOCR 可以用哪些 GPU 加载 VL/v6”；
- 中心接受单卡租约的租/续/退；
- 其余（是否加载、加载哪个引擎、共卡、多卡扩实例、请求分发、空闲回收）全部由控制器自行管理。

## 2. 启动与配置

### 2.1 环境变量（`/etc/paddleocr/controller.env`，0600）

| 变量 | 说明 |
|------|------|
| `PADDLEOCR_CTRL_MULTICARD` | `1` 启用多卡模式；默认 `0` 为 legacy |
| `PADDLEOCR_CTRL_CARD_SPECS_FILE` | `cards.json` 绝对路径，必须是普通文件、属主当前用户、权限精确 0600、1..64 KiB，读取用 `O_NOFOLLOW` |
| `PADDLEOCR_CTRL_CENTER_URL` | 中心 HTTPS 地址，禁止非 HTTPS |
| `PADDLEOCR_CTRL_CENTER_TOKEN_FILE` | 中心 token 文件（同时用于配置拉取和租约 `X-Agent-Token`） |
| `PADDLEOCR_CTRL_CENTER_CA_FILE` | 中心 TLS CA 文件，可选 |
| `PADDLEOCR_CTRL_AGENT_URL` | 本机 Agent 地址；`http` 仅允许回环或显式列出的 IP |
| `PADDLEOCR_CTRL_AGENT_TOKEN_FILE` | Agent token 文件 |
| `PADDLEOCR_CTRL_AGENT_ALLOWED_HOSTS` | 允许的 Agent 字面 IP 列表（70 为 `192.168.0.70`） |
| `PADDLEOCR_CTRL_CONTAINER_BACKEND` | `docker` 或 `agent`；70 用 `docker` |
| `PADDLEOCR_CTRL_INSTANCE_CAPACITY` | 每实例并发容量，默认 `1` |
| `PADDLEOCR_CTRL_CONFIG_TTL_S` | 中心配置刷新周期，默认 `60` 秒 |
| `PADDLEOCR_CTRL_GPU_FREE_MB_THRESHOLD` | 判定 GPU 空闲/可退租的显存阈值，默认 `1024` MiB |
| `PADDLEOCR_CTRL_IDLE_GRACE_S` | 实例空闲多久后停止，默认 `5` 秒 |
| `PADDLEOCR_CTRL_CARD_CLEANUP_URL` | 清卡接口，70 为 `https://127.0.0.1:5569/api/internal/image/release` |
| `PADDLEOCR_CTRL_CARD_CLEANUP_TOKEN_FILE` | 清卡 token 文件（0600，内容为 ImageHub `IMAGEHUB_NODE_TOKEN`） |
| `PADDLEOCR_CTRL_CARD_CLEANUP_CA_FILE` | 清卡接口 TLS CA（70 为 `/etc/imagehub/tls/imagehub.crt`） |
| `PADDLEOCR_CTRL_CARD_CLEANUP_TIMEOUT_S` | 单次清卡 HTTP 超时，默认 30 秒 |
| `PADDLEOCR_CTRL_CARD_CLEANUP_WAIT_S` | 清卡后等待显存降至阈值的总时长，默认 30 秒 |
| `PADDLEOCR_CTRL_TAKEOVER_OK_FILE` | 写闸门文件，缺失时只有只读 tick |

### 2.2 cards.json

`cards.json` 定义前端监听、每张卡的容器、健康检查 URL 和推理 upstream：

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
    },
    "1": { "...": "GPU1 对应容器与端口" }
  }
}
```

- `front` 只允许回环监听；`upstream` 只允许 `http://` 回环地址且不得带路径/query/凭据。
- 容器需提前创建、固定绑定物理 GPU、内部端口固定、`RestartPolicy=no`，控制器只负责 `start/stop`。
- `cards.json` 中存在的卡集合也是中心配置的过滤白名单：中心下发但本机未配置的 GPU 会被忽略。

### 2.3 启动对账与写闸门

1. `startup()` 先强制拉取一次中心配置（失败保留空配置并记录 `last_error`，不阻止进程启动）。
2. 调用后端 `list_states()` 对账：任何受管容器若仍在运行，按逆序停止（无写权限时只标记 `stop_failed` 并保留 `pending_stop`，等待写闸门恢复后 tick 重试），绝不把无租约的遗留容器当 ready 复用；对账失败直接 fail-closed 退出。
3. 启动 `FrontProxy` 和每秒一次的 `tick()` 循环。
4. 写闸门 `_write_allowed()`：服务已启用、启动未失败、`write_operations_available=true`、`takeover.ok` 是普通文件。写闸门关闭时 `tick()` 仅刷新配置与过期活动，不调用租约/容器/Agent 写动作，`ensure/touch` 返回 503。

## 3. 从中心下载 GPU 配置

### 3.1 请求

- 地址：`{CENTER_URL}/api/cluster/config`（强制 HTTPS）。
- 请求头：`X-Agent-Token: <center token>`、`Accept-Encoding: identity`。
- 保护：禁止重定向；整体 `asyncio.timeout(3s)` 覆盖建连、发送与流式读取；响应上限 256 KiB；拒绝非 `identity` 的 `Content-Encoding`。
- 非 200、网络错误、JSON 解析错误、字段非法都不会覆盖已有配置，只在 `last_error` 记录脱敏原因（token 会被替换为 `***`，不回显响应体）。

### 3.2 响应解析（`parse_center_config`）

读取字段：

- `server_id`：非空字符串；
- `epoch`：中心真实为字符串标识（1..128 字符、无控制字符），兼容非负整数；
- `revision`：非负整数；
- `domains.PADDLEOCR`：
  - 若存在 `models`：`models.vl` / `models.v6` 各自读取 `enabled`（默认 true，`false` 视为该引擎无可用卡）与 `gpus` 整数数组；
  - 否则若存在域级 `gpus`：VL 与 v6 共用该列表。

规则：

- GPU 编号统一是宿主机物理号；必须是非负整数、去重；非法则清空对应列表并写入 `last_error`；
- 只保留在 `cards.json` 中存在的卡；
- 解析结果封装为 `AllowedConfig(server_id, epoch, revision, vl_gpus, v6_gpus, last_error, updated_at)`。

### 3.3 刷新与生效范围

- `startup()` 强制拉取一次；之后每次 `tick()`（每秒）经 `refresh_config()` 检查，距上次尝试达到 `CONFIG_TTL_S`（默认 60 秒）才重新请求。
- 拉取失败保留 last-known-good，已有实例、租约继续运行。
- 配置变化**只影响之后的选卡与新加载**：
  - `_allowed_gpus(engine)` 实时取当前允许列表（排序、去重、且必须在 `cards.json` 中），用于 `ensure` 计算需求、共卡/新卡选择和前端代理候选过滤；
  - 已经加载的实例不因配置收缩被强杀，仍按正常空闲流程停止并退租；
  - 续租和退租不依赖配置列表。

## 4. 租约与清卡

### 4.1 每卡独立单卡租约

- 每张卡状态包含 `group_id = "paddleocr-gpu-<gpu>"`、`lease_state`（`idle / acquiring / held / releasing / cleaning / error`）和当前 `LeaseInfo`。
- 新卡租约请求：`POST {CENTER_URL}/api/cluster/lease/acquire`，body：
  ```json
  {"domain": "PADDLEOCR", "gpus": [0], "workers": 1,
   "ttl_s": ..., "wait_s": ..., "group_id": "paddleocr-gpu-0"}
  ```
- 校验返回的 `lease.gpus` 必须严格等于 `[gpu]`，否则立刻尝试退租并标记获取失败。
- 续租：`POST /api/cluster/lease/renew`，body 只含 `domain/lease_id/epoch/ttl_s`；返回的 `lease_id/epoch` 必须与本地一致。
- 退租：`POST /api/cluster/lease/release`，body 只含 `domain/lease_id/epoch`，**不带 `gpus`**（中心不接受部分退租字段）。
- 某卡 acquire 失败/超时只影响该卡，记录 `lease_error` 并按 tick 重试，不阻塞其他允许卡。

### 4.2 拿到租约后先清空分配的 GPU

流程位于 `MultiCardService._run_card_acquire`，必须发生在启动任何容器之前：

1. `CardCleaner.prepare(gpu, agent, threshold)` 先通过 Agent `gpu.list` 读取该物理卡 `used_mb`；
2. 若 `used_mb <= threshold`（默认 1024 MiB），认为 GPU 已空闲，直接返回，不调用清卡接口；
3. 若超阈值且未配置清卡 URL，返回 `card_occupied_no_cleaner`，放弃租约；
4. 否则 `POST` 清卡 URL（`https://127.0.0.1:5569/api/internal/image/release`），头 `X-Node-Token: <IMAGEHUB_NODE_TOKEN>`，body `{}`：
   - `200`：继续；`409`：图像后端正忙，返回 `card_cleanup_busy`；其他状态码返回 `card_cleanup_failed_http_<status>`；
   - token 只进请求头，不写入日志/异常/状态；
5. 清卡成功后轮询 Agent `gpu_used_mb(gpu)`，直到 `<= threshold`；超过 `wait_s` 报 `card_cleanup_timeout`。

清卡失败、超时或被取消时（`_discard_acquired_lease`）：

- 立即尝试释放刚拿到的租约；
- 释放成功 → 卡回到 `idle`，记录脱敏 `lease_error`，后续按退避重试，容器不会启动；
- 释放也失败 → 卡进入 `lease_state="error"`，保留租约不可复用，控制器整体降级为 `degraded`，等待人工/后续清理。

说明：

- 只有“新拿到卡租约”时才清卡；VL 与 v6 共卡时，第二个引擎复用已 `held` 的卡，不会再清卡，也不会杀掉同卡已加载的本域实例；
- ImageHub 内部释放接口是图像域级释放（停掉 ComfyUI 等图像后端），70 上这些后端占用 GPU0/1，与本域允许卡重叠；因此 PaddleOCR 租到卡后调用它即可把分配卡清空，而不是靠调高 `GPU_FREE_MB_THRESHOLD` 与外部服务共存。

## 5. 按需加载与请求分发

### 5.1 状态结构

- 每张卡 `CardState` 有 `vl`、`v6` 两个 `EngineSlot`；
- 每槽状态：`stopped → waiting_lease → loading → ready → stopping → stopped`；失败分支为 `stop_failed`；`failed` 仅作兼容展示；
- 每个槽记录 `active_rids`（`/ensure` 登记的 request_id 集合）、`proxy_active`（正在经前端代理转发的请求数）、`proxy_epoch`（实例代次）、`load_done`、`last_activity`、`retry_at`、`pending_stop`；
- 容量占用 `slot.active = max(len(active_rids), proxy_active)`：同一请求先 ensure 登记再代理转发，两个阶段只算一次。

### 5.2 ensure：计算需求并加载

网关（5562）按请求调用 `POST /ensure`（`X-Controller-Token`），字段 `engine=vl|v6`、`request_id`、`wait_s`（多卡模式 `engine=both` 返回 400 `engine_both_unsupported`）。

处理循环：

1. `waiters[engine] += 1`；
2. 查找可用槽位：
   - 若该 `(engine, request_id)` 已绑定到某张卡且仍 ready/held，直接复用；
   - 否则在允许卡中找已 `held` 且该引擎槽 `ready`、`active < instance_capacity` 的实例，按 `(active, gpu)` 最小优先；
   - 找到则登记 `active_rids`、刷新 `request_seen` 与 `last_activity`，返回快照；
3. 没有可用实例则计算需求：
   ```
   需求 demand = 允许卡上该引擎的 active 数 + waiters[engine]
   需要实例数 needed = min(允许卡数, max(1, demand))
   ```
   统计当前已提供实例数（状态 `waiting_lease/loading/ready` 且卡处于 `held/acquiring`）；
4. 不足时补实例：
   - 先共卡：在允许列表中按卡号升序，找已 `held/acquiring` 且目标引擎槽为 `stopped`、未在退避中的卡，直接在已有租约上加载该引擎；
   - 否则申请新卡：按允许 GPU 升序找 `lease_state=idle`、两个槽均 `stopped`、不在退避的卡，置 `lease_state=acquiring`，并行启动 `_run_card_acquire` 与 `_run_slot_load`；
5. 循环等待直至有槽位可用（返回快照）或超时：仍在加载返回 504 `engine_load_timeout`/`engine_load_wait_timeout`，无允许卡返回 503/409 对应错误码。

示例：

- 只有 VL 请求：只租一张允许卡、只启动该卡 VL 容器；
- 随后 v6 请求到来：若 VL 卡仍在允许列表且持有租约，优先在同一卡启动 v6（共卡，仍只有一条卡租约）；
- 两个并发 VL 请求且允许卡为 `[0,1]`、容量 1：需求 2 → 卡 0 加载 VL，同时卡 1 申请自己的单卡租约并加载 VL。

### 5.3 启动容器与健康检查（`_run_slot_load`）

1. 等待该卡的 acquire 任务（含清卡）完成；
2. 锁内校验 `card.generation`、`lease_state == "held"`、槽状态仍为 `waiting_lease`；
3. 槽置 `loading`，`proxy_epoch += 1`（旧代次代理占用失效）；
4. 按 `cards.json` 中 `spec.containers` 顺序逐个 `backend.start(name)`（70 为 `docker start <容器>`）；
5. 轮询所有 `health_urls`，全部返回 2xx/3xx 才算健康；超时用 `vl_start_timeout_s` / `v6_start_timeout_s`；
6. 成功：槽置 `ready`、`healthy=true`、记录 `load_done` 与 `last_activity`；
7. 失败/取消：逆序停止已启动容器；若全部停干净则槽回 `stopped` 并设置退避 `retry_at`；若有容器停不掉则置 `stop_failed` 并保留 `pending_stop`，由 tick 按指数退避重试；
8. 若健康后锁内发现租约已丢失或代次变化，则主动停掉刚启动的容器，不宣称 ready。

### 5.4 touch 与活动跟踪

网关在请求生命周期调用 `POST /touch`：

- `phase=start`：请求必须已通过 `ensure` 登记，否则 409 `engine_not_loaded`；刷新活动；
- `phase=heartbeat`：已登记则续期；未登记但存在 ready 且未满容量的同引擎实例时可恢复登记（这允许网关重启后重新接管），否则 409；
- `phase=end`：从 `active_rids` 移除并更新 `last_activity`；
- 请求的 `request_seen` 超过 `activity_stale_s` 未刷新，tick 会自动清除，防止网关异常导致实例永不空闲。

### 5.5 前端代理分发（`FrontProxy`）

- 5562 网关把推理请求按引擎固定转发到 `cards.json` 的 `front.vl`（70 为 `127.0.0.1:7862`）或 `front.v6`（`127.0.0.1:5561`）。
- 代理选实例（`select_proxy_instance`）：
  - 只考虑允许卡、`lease_state=held`、槽 `ready`；
  - 必须存在未消费的 ensure 预约：`len(active_rids) > proxy_active`；
  - 投影容量 `max(len(active_rids), proxy_active + 1) <= instance_capacity`；
  - 按 `(active, projected, len(active_rids), gpu)` 升序选择最空闲实例；
  - 选中后 `proxy_active += 1`，返回带 `epoch` 的 `ProxySelection`。
- 无可用实例时最多等 5 秒，然后返回 503 `{"error":"engine_not_loaded"}`。
- 转发：只接受 origin-form 路径（拒绝绝对形式、`//`、控制字符、反斜杠），剔除逐跳头，`skip_auto_headers={"Accept-Encoding"}`，流式转发请求体到该卡实例 `upstream` 并流式返回响应；`finally` 以同步方式按 `epoch` 扣减 `proxy_active`，取消路径也不会漏计或误减新实例。
- 代理本身不选择租约，也不改写业务请求；选卡完全由控制器根据上述容量规则决定。

## 6. 续租、回收与退租

`tick()` 每秒执行（持 `_tick_lock` 串行）：

1. **刷新中心配置**（按 TTL）；
2. **过期活动清理**（`activity_stale_s`）；
3. **续租**（`_tick_card_lease`）：
   - `now >= expires_at` → 判定租约过期，进入租约丢失处理；
   - `now >= renew_at`（`expires_at - ttl*(1-renew_at_ratio)`）时续租；
   - 网络错误/5xx 记录 `renew_error` 并退避重试，仍保留租约；
   - 404/409 或协议错误（含 lease_id/epoch 变化）→ 租约丢失；
4. **重试 stop_failed 槽位**：按指数退避重试停止剩余容器；
5. **空闲停止**：
   - 条件：槽 `ready`、`active == 0`、`active_rids` 为空、`proxy_active == 0`、`waiters[engine] == 0`，且距 `max(last_activity, load_done)` 已过 `idle_grace_s`（默认 5 秒）；
   - 锁内复核后逆序停止该槽容器；停止失败置 `stop_failed` 并退避重试；
6. **按卡退租**（`_maybe_release_card`）：
   - 前提：该卡 `lease_state=held`；VL/v6 两个槽均 `stopped`、无加载任务、无活动请求/代理/waiter；不在退租退避期；
   - 先置 `lease_state=releasing` 防止并发 ensure/共卡/新卡选中；
   - 通过 Agent 查询该卡 `gpu_used_mb(gpu)`，必须 `<= gpu_free_mb_threshold`（默认 1024）；
   - 锁内再次校验租约身份、槽状态与活动后调用 release；若此时已不满足（如新请求进入）则回滚 `held` 并记录 `release_aborted_busy`；若显存不达标则延后重试（`gpu_busy`）；
   - release 返回 404/409 视为中心侧已无该租约，本地清除为 `idle`；其他失败按指数退避重试，期间仍持租约；
   - 成功清除租约 → 卡 `idle`，之后可重新申请；
   - 某卡余额/失败只影响该卡，其他卡独立续租/退租。

### 租约丢失处理（`_handle_lease_lost`）

触发条件：过期未续上、续租返回 404/409、续租返回身份不一致/协议错误。

1. 锁内 `generation += 1`（使所有旧加载任务与旧活动结果失效）、清除租约、置 `lease_state=cleaning`（清理完成前禁止该卡重新 acquire/加载）、清除该卡 active 请求与代理计数、记录 `last_error="lease_lost"`；
2. 取消该卡的 acquire 任务和两个槽的加载任务并等待结束；
3. 按槽逆序停止容器（`pending_stop` 优先）；
4. 停止失败或取消时标记 `stop_failed` 与待停清单，由 tick 继续重试；
5. 所有槽 `stopped`、无待停清单、无进行中的任务后 `_finalize_cleaning_locked` 将卡置回 `idle`。

## 7. 状态观测

- `GET /health`（免鉴权）：只返回控制器版本、整体 `state`、`lease_held` 布尔、聚合的 `engines.vl/v6` 摘要（任一实例 loaded 即 ready）、`inflight`、`gpu.free`；不暴露租约 ID、server_id、GPU 列表、配置或详细错误。
- `GET /status`（`X-Controller-Token`）：
  - 通用字段：`state`、`engines`、`inflight`、`ensure_waiters`、`last_error`、`gpu.free` 等；
  - 多卡附加字段：`cards`（每卡 gpu/group_id/lease_id/epoch/expires_at/lease_state/vl/v6 槽状态/active/health/pending_stop/last_error）、`leases`、`config`（server_id/epoch/revision/vl_gpus/v6_gpus/last_error）。
- 错误信息统一脱敏，不含 token、上游响应正文或堆栈。

## 8. 70 部署参数要点

- `PADDLEOCR_CTRL_MULTICARD=1`、`CONTAINER_BACKEND=docker`、`AGENT_ALLOWED_HOSTS=192.168.0.70`；
- 中心配置：`srv-70`，`domains.PADDLEOCR.models.vl/v6` 允许 `gpus=[0,1]`；
- 释放阈值使用默认 `1024` MiB，VL vLLM 使用 `gpu-memory-utilization: 0.4`；不再使用 16384 阈值或 0.25/0.35 降显存方案；
- 清卡配置指向本机 ImageHub：`https://127.0.0.1:5569/api/internal/image/release`，token 文件权限 0600，CA 使用 `/etc/imagehub/tls/imagehub.crt`；
- 5562 网关将 `/ensure`、`/touch` 发往 `127.0.0.1:7870`，推理固定转发到 `127.0.0.1:7862`（VL）和 `127.0.0.1:5561`（v6）；
- 6 个按卡容器：`paddle-vlm-server-0/1`（17862/17863）、`paddle-vl18-0/1`（18118/18119）、`paddleocr-gpu-0/1`（15561/15562），预创建且 `RestartPolicy=no`，分别绑定 GPU0/GPU1。
