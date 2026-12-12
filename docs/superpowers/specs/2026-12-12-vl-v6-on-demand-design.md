# VL/v6 独立域按需加载与启用开关设计

日期：2026-12-12（实施前审查修订）  
关联外部契约：`/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md` §十九

## 已确认边界

- 71 我方控制器统一持有 PADDLEOCR 租约并管理 VL 与旧 v6；不采用 v6-only。
- Aster 中心继续提供租约服务；5562 不再 acquire/renew/release 或操作容器，只纯转发、health、ensure/touch。
- v6 保留使用，平时不加载，请求时启动，无 sleep API 时空闲 stop，重启不自动常驻。
- “启用 PP-OCRv6”只开放新任务，不代表常驻；关闭只禁止新任务，不中断在途。
- 已核对 08 生产：`OCR_SERVICE_URL` 与 `PPOCRV6_SERVICE_URL` 均为 `http://192.168.0.71:5562`。开发机 `.env` 的旧直连地址不是生产证据，本计划不要求修改 08 引擎地址。

本设计取代旧域控制器规格中“全域统一 stop 后才考虑单引擎”的口径；共享租约、活动、fail-closed 和 watchdog 安全约束继续有效。

## 目标

1. VL/v6 分别按需启动，引擎级队列全完后最多 5 秒启动回收。
2. 一个引擎活跃时另一个可独立 stop，域租约继续保留。
3. 只有所有受管引擎回收、全队列清空且整卡 GPU 达标后才 release 域租约。
4. 引擎级故障不拖垮另一引擎；域级致命故障仍 fail-closed。
5. 管理员可全局启用/禁用新 v6 任务，默认禁用；启用不触发加载。

## 引擎级运行时

每引擎使用独立 `EngineRuntime`：`state/loaded/waiters/inflight/last_activity/idle_deadline/stop_pending/last_error/lock/generation/stop_task/idle_timer/ready_hold_until/warmup_until`。

- ensure(target) 先获得/复用域租约，再只加载 target；新 ensure/touch 取消该引擎 idle timer 并递增 generation。
- 空闲基准为 `max(last_activity,last_waiter_left,load_done,recovery_until,warmup_until)`，deadline=基准+5 秒；使用每引擎 asyncio timer 和可注入 sleep/clock 的绝对 deadline 循环，到期在锁内复核，不能依赖 1 秒 tick 或裸 call_later。warmup 设置时取消/重算 timer。
- ensure 成功到 touch(start) 之间设置不超过 **5 秒**的 ready hold；hold 是请求预留，不得形成额外 30 秒占卡。touch(start) 清除 hold，touch(end) 重新起算。
- 每引擎 `asyncio.Lock + generation` 串行 stop/start。ensure 看到 stop_pending 时等待 stop 完成再 docker.ps+health+start；stop 在锁内二次校验 activity/generation。
- `touch(start|heartbeat)` 在 loaded=false 或 stop_pending 时返回 409/503，让 5562 重新 ensure，不得在活动已停引擎上静默登记；`touch(end)` 始终幂等 no-op。
- stop 部分失败不得保留陈旧 loaded=true：置 loaded=false/degraded、保留域租约并退避重试；后续 ensure 必须重新对账，不能返回假 ready。
- 引擎启动/停止失败只写该引擎 error/degraded，不写域级 error，不阻断另一引擎 ensure/touch，watchdog 不得因此 stop 全部引擎。
- 重启采用既有活动时每引擎 last_activity 至少取 recovery_until，恢复宽限期内不回收。
- aclose/shutdown/域 release 必须取消并等待每引擎 idle_timer/stop_task，不能只处理 load_task。

## 域级状态与恢复

- 域级 error 仅用于 lease_lost、启动对账失败等致命状态；普通 GPU busy 不进入会触发全域停止的 error。
- lease_lost 后仅当 lease 为空、无 cleanup_pending、受管引擎已停且 GPU 达标时，ensure 可受控重置 idle 并重新 acquire；否则继续 fail-closed。
- takeover 探针瞬时失败不得设置 startup_done 永久锁死；按 backoff 重试并继续拒绝写操作。startup GPU busy 复用退避重试与告警/runbook，不作为永久人工终态。
- 新增显式 `startup_incomplete` 状态：stored lease 续租暂时失败、adopted `docker.ps` 失败、startup `docker.ps`/stop/GPU 检查暂时失败、takeover 探针暂时失败时，域保持该状态并设置 `startup_retry_at`，绝不 stop 未持租约引擎、不置 startup_done、不进入会永久锁死的 error。`/health` 与 `/status` 返回 `startup_pending=true`，ensure 触发受控 startup 重试，release 被拒绝。watchdog `BAD_STATES` 覆盖 `startup_incomplete`：真实接管下按 fail-safe 停止受管容器，DRY_RUN/P1 只记录不动作；控制器继续按 backoff 恢复，成功后才离开 pending。
- stored lease 续租失败必须区分暂时失败与 explicit lost：暂时失败保留存储租约并保持 pending；explicit lost 清内存租约并走受控 lose/cleanup（停受管引擎、校验 GPU），不得直接当作健康 unleased 完成，清理后仍需 startup backoff 重新对账。
- 接管期间周期性复核 5562 owner 三字段。失配时进入 owner_mismatch：拒绝所有新 ensure/start/容器动作，不 release、不自动 stop（避免与旧网关双管理），保留必要续租和告警，等待运维按回滚流程处理；watchdog 不得将其当普通 error 停全部引擎。

## 空闲与域租约释放

- v6 当前无 sleep API，idle action 固定 stop；不虚构 sleep。
- 某引擎 waiters+inflight 为 0 且 ready hold 到期后最多 5 秒启动回收；新活动取消回收。
- 仅当 VL/v6 waiters/inflight 全为 0、所有 loaded 引擎完成回收、整卡 GPU `used_mb<=1024` 时 release。
- stop 后给显存释放留稳定窗口；GPU busy 使用 release_retry_at 持续退避重查、保留租约并告警，不强制 release。非受管残留长期超过阈值时进入 runbook，而不是停止 MinerU。
- release_retry_at 尚未进入 stopping 时，新 ensure/touch 取消重试并复用租约；若域 release 已开始 stopping，新 ensure 等待该操作结束后重新 acquire，touch 返回 503 让网关重 ensure，绝不能把在途引擎停掉。

## 健康、API 与启用开关

- snapshot/health 增加每引擎 `state/waiters/idle_deadline/stop_pending/last_error`，区分 waiting_lease/loading/ready/draining/lease_lost/error。
- 免鉴权 `/health` 只保留 owner/controller/engines；lease_id/server_id/gpus、operation 和详细错误仅放鉴权 `/status`。
- 新增 `ppocrv6_enabled=false`，支持 `.env.example`、bool 在线解析/写回和管理员设置 UI。
- 新增 `GET /api/v1/engines/capabilities`，只返回 `{ppocrv6_enabled}`，不返回服务地址/token。
- 上传区“引擎”前显示勾选：管理员可修改全局配置，普通用户只读；关闭时 v6 选项禁用并复位到 mineru。
- 公共 `validate_engine()` 在写上传文件之前调用；`ocr_router.py` 与 `convert_router.py` 对禁用 v6 均返回 409/400 稳定错误，不能静默降级 MinerU。
- v6 客户端复用 VL 的 503/504 退避重试与总预算，覆盖冷启动；核对 5562 wait_s、引擎启动超时和 UI 总预算。
- 切换只影响新任务，在途完成并正常 touch(end)，历史结果不受影响。新安装默认 false；08 已在使用 v6，发布 1.5.10 前先写入 `PPOCRV6_ENABLED=true` 并验证 capabilities，避免无意停机，之后由管理员通过勾选决定是否停用。

## 网络、自启与两阶段切换

- 旧 v6 RestartPolicy 改为 `no`，manual ensure 仍可 start；不以重启整台生产服务器作为验收。
- 5561、7862、8118 必须仅本机可达，防止绕过 5562/ensure；v6 容器重建时保留模型缓存并验证 health。
- 业务 5562 只发 `engine=vl|v6`；`both` 仅限 warmup/运维，必须分别记录两个 waiter、ready hold 与部分失败状态，不得用 both 拉起无关引擎。
- Aster 当前 switch.sh 先要求控制器真实接管，而控制器启动又需要新 5562 owner 健康，存在循环依赖。采用维护窗口两阶段（由 Aster 提供 prepare/activate 或等价脚本）：
  1. prepare：活跃任务为 0，停旧网关，部署 0.4.x；控制器仍 DRY_RUN，业务 fail-closed，但 `/health` owner 三字段正确。**在此阶段完成 5561/7862/8118 本机收口和 v6 重建**，创建 takeover.ok 前用 `ss -ltn`/防火墙证据确认无直连绕过。
  2. activate：创建 takeover.ok，控制器改真实配置并重启，验证 write_operations_available、VL/v6 冷/热请求和回收，随后开放业务。
- 回滚反向：控制器先 DRY_RUN/TAKEOVER=0 并重启、移除 takeover.ok，再恢复 Aster 0.3.2 与旧自启策略；不得双管理。

## 验证

- mock：每引擎冷/热启动、并发 ensure、stop/ensure 竞争、ready hold、严格 5 秒、双向独立回收、引擎故障隔离、GPU busy 重试、启动失败/lease lost 恢复、探针重试。
- UI/API：默认禁用、管理员 bool 修改、普通用户只读、两个提交路由在上传前拒绝、v6 重试、历史与在途不受影响。
- 71 DRY_RUN：真实 Agent 只读、health 脱敏、watchdog，GPU/容器前后不变。
- 生产联调：两阶段门禁、失败不转发、VL/v6 冷/热请求、长请求、单引擎 stop、租约保持/释放、端口仅本机、自启关闭与回滚。

## 非目标

- 不修改 Aster 中心租约协议、MinerU 或 08 引擎地址。
- 不由 5562 决定启停/释放，不验证真实整台服务器 reboot、损坏模型镜像或全部历史文件重识别。
