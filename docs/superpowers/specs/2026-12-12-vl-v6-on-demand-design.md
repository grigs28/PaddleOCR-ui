# VL/v6 独立域按需加载与启用开关设计

日期：2026-12-12  
关联外部契约：`/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md` §十九

## 已确认边界

- 71 我方 PaddleOCR 域控制器统一持有 PADDLEOCR 租约，并管理 VL 与旧 v6。
- Aster 中心继续提供租约服务；5562 不再 acquire/renew/release，不再操作 VL/v6 容器，只纯转发、health 和 ensure/touch。
- 不采用 v6-only 接管；VL/v6 都在我方管理范围内。MinerU 不动。
- v6 保留使用，不废弃；平时不加载，请求时启动，无 sleep API 时空闲 stop，重启不自动常驻。
- “启用 PP-OCRv6”只开放新任务，不代表常驻；关闭只禁止新任务，不中断在途请求。

## 目标

1. VL/v6 分别按需启动，引擎级队列全完后最多 5 秒回收。
2. 域租约与引擎生命周期解耦：一个引擎活跃时另一个可以独立 stop，域租约继续保留。
3. 只有所有受管引擎均回收、全队列清空且整卡 GPU 达标后，才释放域租约。
4. 管理员可全局启用/禁用新 v6 任务，默认禁用；启用不触发加载。
5. 旧 v6 不设 Docker 开机自启，但允许控制器按需 docker start。

## 当前差距

- `ensure(engine=vl|v6)` 已存在，但空闲释放是域级 stop_all；VL 活跃时 v6 不会独立回收。
- tick 为 1 秒，当前“至少 5 秒后”不是严格“最多 5 秒启动回收”。
- v6 无 sleep API，使用现有 docker stop；不虚构 sleep 能力。
- GPU busy 当前进入 error 后缺少持续重试；启动失败/lease lost 的恢复路径需要明确。
- 当前生产仍 DRY_RUN、5562 0.3.2，真实接管尚未执行。

## 设计

### 引擎级状态与回收

每个引擎独立维护 loaded、ensure waiters、inflight、last_activity、idle_deadline、stop_pending、last_error。

- ensure(target) 时先获得/复用域租约，再只加载 target；新活动取消该引擎待执行回收。
- 某引擎 waiters+inflight 为 0 时安排 deadline=last_activity+5s；到期即启动 stop，不再额外等待下一个 1 秒 tick。
- 新 ensure/touch 与 stop 竞争时按同一状态机串行化：stop 已开始则 ensure 等待 stop 完成后重新 start，不能一边 stop 一边返回 ready。
- v6 无 sleep API，idle action 固定 stop；未来若增加 sleep，必须证明显存释放并重新定义 GPU/租约语义，不能配置表面支持。
- stop 失败保留 loaded/租约并告警重试；GPU busy 保留租约并持续重查，不强制 release。

### 域级回收

仅当 VL/v6 waiters/inflight 全为 0、所有 loaded 引擎完成回收、整卡 GPU `used_mb<=1024` 时 release。GPU 校验失败时保留域租约并继续重试。MinerU 独立域进程不能由本控制器停止。

### 启用开关

- 新增 `ppocrv6_enabled=false`，加入 `.env.example` 和管理员 `EDITABLE_SETTINGS`。
- 新增只读 capabilities API 向登录用户返回 `{ppocrv6_enabled}`，不包含服务地址/token。
- 上传区“引擎”前显示“启用 PP-OCRv6”勾选：管理员可修改全局配置，普通用户只读；启用只开放引擎，不加载模型。
- 勾选关闭时 v6 选项禁用，且 `POST /api/v1/tasks` 对 `engine=ppocrv6` 返回 409/400 稳定错误，防止绕过前端。
- 切换只影响新任务；现有 inflight 完成并正常 touch(end)，历史结果不受影响。

### Docker 自启与生产切换

- 真实接管前保持 `paddleocr-gpu` 当前状态与 DRY_RUN，不提前停止。
- 切换时确认 5562 owner 三字段、旧租约/容器管理关闭、活跃任务为 0、`takeover.ok` 存在。
- 控制器开启真实 VL/v6 接管后，将旧 v6 RestartPolicy 改为 `no`；manual ensure 仍可 start。
- 不为了验证自启而重启整台生产服务器；以 Docker 配置和可控重启证据记录，另约真正重启窗口。

## 验证

- mock：每引擎冷/热启动、并发 ensure、stop 与 ensure 竞争、5 秒上限、VL 活跃/v6 回收、反向场景、GPU busy 重试、启动失败恢复、lease lost。
- UI/API：默认禁用、管理员修改、普通用户只读、后端绕过提交拒绝、历史结果、在途任务不中断。
- 71 DRY_RUN：真实 Agent 只读、状态/health、watchdog，GPU/容器前后不变。
- 生产联调：5562 失败不转发、VL/v6 冷/热请求、长请求 heartbeat、引擎级 stop、域租约保持/释放、v6 自启关闭和回滚。

## 非目标

- 不修改 Aster 中心租约协议、MinerU 或 08 UI 服务地址。
- 不由 5562 决定引擎启停或释放租约。
- 不在本任务验证真实整台服务器 reboot、损坏模型镜像或全部历史文件重识别。
