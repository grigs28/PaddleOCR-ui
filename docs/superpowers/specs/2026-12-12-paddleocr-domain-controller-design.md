# PaddleOCR 域控制器设计

日期：2026-12-12  
依据：`PaddleOCR-三引擎部署方案-2026-12-11.md` 第十一节、`PaddleOCR-UI接入要求-2026-12-11.md` 第十四/十五节  
分支：`feature/three-pane-workbench`（控制器与三栏 UI 共用分支，但文件和进程完全隔离）

## 1. 意图

把 PADDLEOCR 域的租约和 VL/PP-OCRv6 生命周期从 Aster 5562 网关迁到 71 上由本项目维护的独立控制器。最终 5562 只做转发、健康聚合和请求活动通知；08 UI 继续只调用 5562，不持有租约或 Agent 凭证。

目标是形成唯一控制者，避免网关与 UI/控制器双管理；保证无租约不加载、长请求不被空闲回收、释放前 GPU 真正清空、控制器崩溃后不会遗留引擎与 MinerU 抢卡。

## 2. 目标

- 在 71 运行独立控制器，监听 `127.0.0.1:7870`。
- 控制器唯一持有 PADDLEOCR 租约，负责 acquire/renew/release 和 VL/v6 启停、保活、空闲释放。
- 提供 `health/status/ensure/touch/warmup/release` 回环 HTTP 接口，供 Aster 5562 和运维使用。
- 支持 VL 两容器、v6 容器的可配置启停顺序和健康检查；过渡期支持旧 v6 5561，目标支持新 v6 7861。
- 支持并发 ensure 单飞、幂等活动计数、长请求心跳、启动对账、租约丢失 fail-closed、GPU 释放校验。
- 默认 `DRY_RUN=1`、`TAKEOVER=0`，没有显式切换和 Aster 配合时绝不改变生产状态。
- 全量 mock 测试和 71 影子部署先行；生产切换是后续独立阶段。

## 3. 非目标与反目标

- 不修改 Aster、5562 网关、中心、Agent 或其配置；Aster 侧改造只写接入要求。
- 不把控制器嵌入 08 UI backend，不连接 UI 数据库，不修改 UI 单 worker、任务引擎或 OCR client。
- 不让 08 UI 持租约、直连 5578 或持有中心/Agent token。
- 不管 MinerU 容器、租约、5557 控制口或结果块级联动。
- 不在第一阶段停旧 5561、部署新 7861 或接管生产租约。
- 不把中心 TTL 当作容器回收机制，不允许先 release 再停引擎。
- 不把 5562 health 进程存活当成引擎 ready，也不允许纯 health 探测替代请求活动协议。
- 不把 71 全量 Agent token 写入仓库、日志、响应或 08 UI。

## 4. 约束

- 控制器代码只放本仓库顶层 `controller/`，不 import `backend.*`；现有 UI Dockerfile 不复制它。
- 71 host systemd 独立进程；不使用 Docker socket，容器操作只经本机 Agent 白名单 HTTP API。
- 配置独立 `/etc/paddleocr/controller.env`，权限 0600；不读或回写 UI `.env`。
- 使用现有 httpx/aiohttp/pydantic-settings 能力；独立 `requirements-controller.txt`，不安装 UI 重依赖。
- 只有 `127.0.0.1:7870` 控制面；模型端口继续回环，08 只访问 5562。
- 每个任务独立实现/审查/测试/push/写 docs；08 UI 可继续按任务部署，控制器只有在明确启用时才部署到 71，且先 DRY_RUN。
- Aster 未完成 ensure/touch 和去租约/启停前，`TAKEOVER` 不得开启。

## 5. 方案比较

### A. 71 独立域控制器（选定）

优点：租约与生命周期在节点本地，符合第十一节；UI 零改动；可独立故障恢复、测试和部署。代价是新增一个进程及 ensure/touch、health、watchdog 契约。

### B. 08 UI backend 内嵌控制器

排除。08→71:5578 当前不通，UI 无域级凭证；租约状态机与 UI 单 worker、任务生命周期耦合，UI 崩溃会放大 GPU 残留风险。

### C. 继续 Aster 5562 自管

这是当前过渡态，不是第十一节定稿目标。可作为回滚方案，但 v6 当前 `containers=[]`、租约释放后仍占显存的问题仍需 Aster 处理。

## 6. 总体架构

```text
08 UI ──业务请求──> 71:5562 Aster（最终纯转发）
                         │ ensure/touch（回环）
                         ▼
              127.0.0.1:7870 PaddleOCR 域控制器
                    ├─ 50:8443 /api/cluster/lease/*
                    ├─ 71:5578 /agent/exec（白名单）
                    ├─ VL health 7862 + 8118
                    └─ v6 health 5561（过渡）或 7861（目标）
```

控制器是唯一租约持有者和唯一生命周期执行者。5562 最终不 acquire/release、不操作容器，只负责：

1. 业务请求前 `ensure(engine, request_id)`；
2. 成功后 `touch(start)`，转发期间定期 `touch(heartbeat)`；
3. finally `touch(end)`；
4. 聚合控制器与引擎 health；控制器不可达时新业务 fail-closed，不直接转发。

Aster 未实现该契约前，控制器只能 DRY_RUN/影子观察，不能生产接管。

## 7. 文件与进程结构

```text
controller/
  __init__.py
  __main__.py          # 单实例、信号、asyncio 入口
  config.py            # 独立 Settings，PADDLEOCR_CTRL_ 前缀
  lease.py             # 中心租约客户端与续租语义
  agent.py             # Agent /agent/exec 客户端
  engines.py           # VL/v6 启停、health、GPU 校验
  activity.py          # ensure/touch 幂等活动表
  service.py           # 状态机、idle/watchdog/启动对账
  api.py               # aiohttp 回环接口
  state.py             # 原子状态文件，不含 token
  tests/
deploy/
  paddleocr-controller.service
  paddleocr-controller.env.example
  paddleocr-controller-watchdog.*
requirements-controller.txt
```

不让控制器进入现有 UI 镜像或 compose。建议部署到 `/opt/paddleocr-controller`，独立 venv；状态 `/var/lib/paddleocr-controller/state.json`，日志 `/var/log/paddleocr-controller/controller.log`。

## 8. 配置与安全闸门

默认值：

```ini
PADDLEOCR_CTRL_ENABLED=0
PADDLEOCR_CTRL_DRY_RUN=1
PADDLEOCR_CTRL_TAKEOVER=0
PADDLEOCR_CTRL_CONTROL_LISTEN=127.0.0.1:7870
PADDLEOCR_CTRL_DOMAIN=PADDLEOCR
PADDLEOCR_CTRL_GPU=0
PADDLEOCR_CTRL_LEASE_TTL_S=3600
PADDLEOCR_CTRL_LEASE_WAIT_TOTAL_S=9000
PADDLEOCR_CTRL_LEASE_WAIT_CHUNK_S=600
PADDLEOCR_CTRL_RENEW_AT_RATIO=0.33
PADDLEOCR_CTRL_IDLE_GRACE_S=5
PADDLEOCR_CTRL_ACTIVITY_STALE_S=14400
PADDLEOCR_CTRL_VL_START_TIMEOUT_S=900
PADDLEOCR_CTRL_V6_START_TIMEOUT_S=300
PADDLEOCR_CTRL_GPU_FREE_MB_THRESHOLD=1024
```

- `ENABLED=0`：控制面仅返回 disabled，不执行任何租约/容器动作。
- `DRY_RUN=1`：记录“将执行”的 acquire/start/stop/release，只调用明确允许的只读 health/status；不发变更请求。
- `TAKEOVER=0`：禁止真实 acquire/start/stop/release，即使 ENABLED=1 且 DRY_RUN=0。
- 生产接管必须同时满足 `ENABLED=1`、`DRY_RUN=0`、`TAKEOVER=1`，并通过启动前置检查：Aster 已纯转发、无其他租约持有者、Agent/中心/引擎配置和白名单就绪。
- 启动检测到 5562 仍持租约或 containers 启停配置时拒绝 TAKEOVER。
- token 从受控文件读取，不进入配置模板、状态、日志或 HTTP 响应。优先等待 Aster 提供域级窄凭证；如复用 71 Agent token，只在 71 root 0600 文件内使用并记录风险。

## 9. 回环 HTTP 契约

### `GET /health` 与 `GET /status`

`GET /health` 是免鉴权公开摘要：只返回 controller/version 与
state/startup_pending/lease_held/engines/inflight/gpu，不返回租约身份、
operation、retry 时间、last_error 或 owner_verified。完整状态（含 lease 摘要、
operation、retry 时间、last_error 与脱敏 `owner_verified`）仅在带控制 token 的
`GET /status` 返回；两者都不返回 token。状态至少包括
`disabled/idle/acquiring/loading/ready/serving/draining/stopping/releasing/lease_lost/error`。

`idle/unloaded` 是正常状态；health 必须区分 controller 存活、租约、VL/v6 ready，不能用单一布尔值混淆。

### `POST /ensure`

```json
{"engine":"vl|v6|both","request_id":"uuid","wait_s":180}
```

- 幂等；并发 ensure 合并等待，不能重复 acquire/start。
- 未持租约先 acquire，再启动目标引擎并等待 health；未获得租约绝不 start。
- 成功 200 返回 ready 摘要；租约/加载不可用 503，等待超时 504。
- ensure 本身不增加 inflight，活动由 touch 管理。

### `POST /touch`

```json
{"request_id":"uuid","engine":"vl|v6","phase":"start|heartbeat|end"}
```

- start 登记活动，heartbeat 刷新，end 移除；按 `engine+request_id` 幂等去重。
- end 对未知 ID 返回 200 no-op，避免网关重试产生负计数。
- 长请求心跳建议 10 秒；`ACTIVITY_STALE_S=14400` 大于 UI 最大 10800 秒任务预算，不能像普通网关一样 60 秒清理长任务。
- 网关崩溃遗留活动按 stale 清理；若 Aster 没有 heartbeat，只能使用保守长超时，不能高频误杀。

### `POST /warmup` 与 `POST /release`

- warmup 复用 ensure，但不登记 inflight。
- release 默认有 inflight 返回 409；`force=true` 仅运维显式使用，仍执行 drain/stop/GPU 校验，不直接丢弃活动。

## 10. 租约状态机

```text
IDLE → ACQUIRING → LOADING → READY ⇄ SERVING
                              │
                              ▼
                    DRAINING → STOPPING → RELEASING → IDLE
                              │
                              └→ LEASE_LOST / ERROR（fail-closed）
```

- acquire 单次 wait_s 最大 600，总预算默认 9000；多请求共享同一次 acquire。
- 默认 TTL 3600，约 1/3 时续租；续租失败指数退避，不延长本地有效期。
- 续租失败但租约仍有效：停止新的加载动作；低于安全余量或明确 lease lost 后进入 fail-closed。
- release 失败保留 lease_id/epoch 并重试，不伪造已释放。
- 状态文件原子写 lease_id/epoch/expires_at/domain/server_id/engines/updated_at，不写 token。

## 11. 引擎生命周期

- VL：启动 `paddle-vlm-server` → `paddle-vl18`；health 7862 与 8118 均通过才 ready；停止反向执行。
- v6：过渡期配置旧 `paddleocr-gpu` / 5561；目标配置新容器 / 7861。切换前必须确认 Agent 白名单存在对应服务名。
- Agent 使用 `docker.start/stop` 白名单；不直接执行 docker CLI，不挂 Docker socket。
- 启动超时默认 VL 900 秒、v6 300 秒；失败按配置反向清理并返回 503。
- 停止后同时检查容器非 running 和 GPU 使用低于阈值（默认 1024MiB）；未达标不得 release。
- 任一引擎保留在途或 ready 时，不得因另一个引擎结束而释放整个域。

## 12. 活动、空闲与长请求

- 域空闲要求 VL/v6 inflight 都为 0、没有等待 ensure 的请求，且队列全部完成后持续 5 秒未再进入新请求。等待 ensure、处理中或保热 pin 均视为未完成，绝不放卡。
- 本阶段“队列”指控制器可见的 ensure 等待和在途请求；08 UI 尚未发往 5562 的全局排队数需要在 Aster/UI 后续契约中显式上报，不能假装控制器当前可见。
- 释放顺序固定为：停止新 ensure → 等待 inflight=0 → 反向 stop → 容器/GPU 校验 → release。
- stop 或 GPU 校验失败保留租约并告警重试，防止 MinerU 获得 OCR 租约后与残留进程抢卡。
- 续租与 inflight 独立；195 页及更长任务期间持续 renew，不能因 health 暂时失败或单请求时长直接 stop。
- heartbeat 缺失时只按保守 stale 超时清理，不把 60 秒无事件当成任务结束。

## 13. 启动对账与 watchdog

启动：

1. 必须在任何 takeover 探针与状态持久化之前读取状态文件并缓存其中的 stored lease；startup 未完成（`not startup_done`）且未显式 lost 期间，每次整文件原子写都要继续写入该 pending lease 的 `lease_id/epoch/expires_at/domain/server_id`。否则一次临时探针失败或迟到的 `touch(end)` 就会把磁盘租约抹掉，下一轮误判为 unleased 并停掉运行中的引擎。
2. 有未过期租约时先 renew 验证，成功才允许接管；暂时失败（5xx/超时）保持 stored lease 与 `startup_incomplete`，按 backoff 重试，不 stop 引擎；仅显式丢失/协议错误才清租约并走受控清理。
3. 无有效租约时，在 TAKEOVER 模式下仅对受管 VL/v6 清单执行 stop/GPU 对账；DRY_RUN 只记录。
4. 检测 Aster 仍持租约或管理 containers 时拒绝接管，防止双大脑。启动失败区分为：`takeover_pending`（探针失败/`takeover.ok` 缺失/owner 尚未验证；阻断 ensure/touch/release，watchdog 不得停容器）与 `startup_incomplete`（owner 已验证，但对账/GPU/续租暂时失败，可按 startup backoff 重试）。
5. `/status` 返回脱敏布尔 `owner_verified`：只有完整 takeover 校验（探针 + owner 三字段 + `takeover.ok`）真实成功才为 true；控制器重启或 owner 失配必须为 false。该标志不落盘、不能由环境变量推导。

运行：

- systemd `Restart=always` 负责进程拉起，但进程重启本身不负责 GPU 清理。
- 独立 systemd timer/watchdog 定期检查控制面；连续失败达到阈值后，只通过 Agent 停止受管 VL/v6，中心 TTL 负责租约最终过期。
- 失败阈值必须大于控制器 `startup_retry_max_s`（默认 60 秒）：默认 14 次检查 × 5 秒间隔（N 次检查之间只有 N-1 个间隔，实际 13 × 5 = 65 秒），避免正常 startup backoff 被误判为挂死；仍支持显式环境变量覆盖。
- 执行任何容器 stop 前，watchdog 必须重新读取一次 `/status` 并要求 `owner_verified is true`；否则只记录、不动作。`takeover_pending`、DRY_RUN、状态不可读或 owner 未验证都不得触发破坏性动作，不能仅依赖 `TAKEOVER=1` 环境变量。
- `BAD_STATES` 仍覆盖 `error/lease_lost/startup_incomplete/takeover_pending`；只有 `owner_verified=true` 的 `startup_incomplete/error/lease_lost` 才允许进入既有 fail-safe。
- watchdog 与控制器重启需互斥，避免控制器恢复后双方同时启停。
- 不碰 MinerU 或其他容器。

## 14. 分阶段实施与回滚

- P0：控制器和全 mock 测试；不访问生产写接口。
- P1：71 部署独立 venv/systemd，`ENABLED=1,DRY_RUN=1,TAKEOVER=0` 影子运行；验证网络、只读 health、配置和日志，无 acquire/start/stop/release。
- P2：等待 Aster 完成 5562 ensure/touch、去租约/启停；在维护窗口整体切换 `TAKEOVER=1`。不能网关与控制器分别管 VL/v6。
- P3：新 v6 7861 与 Agent 白名单就绪后切换，停旧 5561 并收敛回环。
- P4：稳定后移除旧回滚依赖。

回滚：先停/禁用控制器，恢复 Aster 旧租约+containers 配置和路由，必要时恢复旧 v6 5561；08 UI 地址不变。任何切换前保存 Aster 配置和当前容器状态，由 Aster 执行其侧回滚。

## 15. 测试与验收

Mock 覆盖：

- acquire 等待/重试/并发单飞；renew 失败与 TTL 到期；release 失败重试。
- 无租约不加载；ensure 幂等；touch 去重/负计数保护/stale；长请求不 idle 释放。
- stop 顺序、stop 失败不 release、GPU 未达标不 release。
- 启动对账、TAKEOVER 三重闸门、Aster 双持有者拒绝、watchdog 失败处理。
- health/status 不含 secret；controller import 不加载 backend.*；配置不读 UI `.env`。
- 195 页等效长活动时间线使用注入时钟，不真实 sleep。

生产切换验收（后续 P2/P3）：

- 中心只看到一个 PADDLEOCR 租约持有者和一个 active 租约。
- 5562 `/layout-parsing`、`/ocr` 冷/热启动均成功；长任务不中断。
- 空闲后 VL/v6 停止，GPU 达标后 release；MinerU 双向切换不抢卡。
- 控制器崩溃、5562 崩溃、中心不可达、续租失败均按设计 fail-closed/恢复。
- 日志和响应无令牌；08 UI 无控制凭证。

## 16. 留给实施者的决定

- aiohttp 具体路由写法和 asyncio 任务编排，按本设计接口实现。
- 状态文件字段可增减小项，但不得保存 token 或完整响应。
- Agent GPU 状态读取使用现有白名单中最合适只读 op；不存在时在 P1 报告阻塞，不直接改用 Docker socket。
- 测试可用 unittest + httpx.MockTransport/FakeEngine 和注入时钟，不引入 pytest。
- 具体 systemd 路径可按 71 现有目录规范微调，但端口 7870、默认三闸门和独立进程不变。

## 17. 施工审查后的明确裁定（我方实现决策）

以下是为避免状态机歧义而定的实现契约，均保持第十一节目标不变。

1. **租约丢失与计划停止**：续租失败超过安全余量、明确 lease lost 或本地 TTL 到期时，立即停止新 ensure 并停止受管引擎；在途请求允许失败，不能为了等待长任务而与 MinerU 抢卡。`systemctl stop`/计划回滚则先尝试优雅 drain/release，超过 `SHUTDOWN_DRAIN_TIMEOUT_S=10800` 仍停止引擎；任何情况下都不得无租约继续服务。
2. **重启后的活动恢复**：活动表不持久化。`heartbeat` 对未知 `engine+request_id` 执行 upsert，使仍在转发的请求能重新登记；`end` 仍只 no-op。启动后设置 `RECOVERY_GRACE_S=60` 的回收静默期，期间不 idle release，等待 5562 heartbeat；无 heartbeat 的过渡形态继续受 14400 秒保守 stale 限制。
3. **GPU 校验**：release 前以整卡 `used_mb <= 1024` 为最终口径，避免漏掉受管容器外的残留。持续不达标时进入 `error` 并告警，watchdog 继续尝试停止受管容器；**永不因重试次数达到上限而强制 release**，也不自动停止其他域进程。需要人工排查非受管占用。
4. **双持有者前置检查**：不能拿“同一 Agent token acquire 成功”当独占证明。P2 必须同时满足：5562 `/health` 返回 `lifecycle_owner='paddleocr-controller'`、`lease_management=false`、`container_management=false`；且运维在 Aster 切换确认后创建 `/etc/paddleocr/takeover.ok`。缺少任一信号即拒绝 TAKEOVER。控制器不读取 Aster 私有 env。
5. **ensure 等待模型**：每个 HTTP ensure 的 `wait_s` 只限制本次等待，504 细分为 `lease_wait_timeout` 与 `engine_load_timeout`。请求超时后，已开始的共享 acquire 可在 `LEASE_WAIT_TOTAL_S` 内继续，后续 ensure 可复用其结果；所有等待者都取消时也不启动多余容器。
6. **空闲粒度**：本期只做域级回收。VL/v6 任一引擎有 inflight 或 warmup pin 时，另一引擎不按自己的空闲先停；只有域完全空闲后才反向停止全部已加载引擎。单引擎独立回收留待后续。
7. **release 异步语义**：`POST /release` 接受后返回 202 和 operation id，调用方用 `/status` 查询，不让 HTTP 挂住几十分钟。普通 release 在 `RELEASE_DRAIN_TIMEOUT_S=10800` 后进入错误并停止引擎再按 GPU 校验释放；`force=true` 表示立即取消在途，不等待 drain，但仍必须 stop 和 GPU 校验后才能 release。重复 release 返回 409。
8. **warmup 固定保热时间**：warmup 不登记 inflight，但设置 `WARMUP_HOLD_S=300` 的 pin；pin 到期后才进入普通 idle 计算。ensure 没有 pin，因此 warmup 不再是等价别名。
9. **控制面鉴权**：`/health` 可在回环只读；`/status` 及所有写操作要求 `X-Controller-Token`。token 由 71 受控文件提供，Aster 通过其受控配置读取；不得写入仓库、日志或响应。未配置 token 时写操作默认拒绝，不采用“回环即信任”。
10. **本轮包含 P1**：交付包含 71 独立 venv/systemd 的 DRY_RUN 影子部署、health 验证和日志证据；不读取或输出 token 内容，不执行真实租约/容器写操作。P2/P3 仍等 Aster 改造和明确切换窗口。

这些裁定的代价：租约丢失或超时可能让在途任务失败；整卡口径可能要求人工处理非受管残留；异步 release 和 token 增加少量运维契约。它们换来的是不与 MinerU 抢卡、不双持有、不误杀长任务的确定行为。
