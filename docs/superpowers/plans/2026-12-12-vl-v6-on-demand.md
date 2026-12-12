# VL/v6 独立域按需加载与启用开关实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 我方控制器统一持有域租约并按请求管理 VL/v6，引擎空闲最多 5 秒回收，v6 重启不常驻，UI 提供全局启用开关。

**Architecture:** 保留 Aster 中心租约服务和 5562 ensure/touch。每引擎独立运行时与域租约分层，引擎故障不拖垮另一引擎；UI/后端只控制新 v6 任务是否允许。

**Tech Stack:** Python asyncio、httpx、FastAPI、Pydantic Settings、Docker Agent、Vue 3、Pinia、Element Plus、unittest、Node test。

**Spec:** `docs/superpowers/specs/2026-12-12-vl-v6-on-demand-design.md`  
**外部契约:** `/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md` §十九

## Global Constraints

- VL/v6 均由我方管理，不采用 v6-only；不修改 Aster/MinerU 代码或配置。
- Aster 中心租约服务保留；5562 不再持有/管理域租约，只转发和通知活动。
- 每引擎等待 ensure + inflight 任一非零均不回收；回收启动不晚于空闲 5 秒，ensure/touch 间 ready hold 同样不超过 5 秒。
- v6 无 sleep API，空闲走 stop；GPU 未达标绝不 release；引擎故障不写域级 error。
- 启用开关默认关闭，只影响新任务，不中断在途，不代表常驻。
- 已核对 08 生产两个引擎地址均为 71:5562，不修改该地址。
- 每任务审查、测试、push、部署/验证和 docs；真实接管必须满足两阶段 owner/健康/活跃任务/回滚条件。

## Review Focus

- stop/ensure 竞争与 stale loaded：不能假 ready 或返回后被旧 stop 停掉；Task 1 测试。
- 引擎故障隔离：v6 回收失败不得让 watchdog 停 VL；Task 1 测试。
- ready hold、恢复宽限与严格 5 秒：ensure 后未 touch、重启长请求不能被提前回收；Task 1 测试。
- 两个任务创建路由和 v6 冷启动：禁用不能静默降级，503/504 必须重试；Task 2 测试。
- switch.sh 与 owner 探针循环依赖：必须两阶段，不得按旧顺序切换；Task 3 验证。

### Task 1：引擎级 5 秒回收、故障隔离与域租约分层（1.5.9 / controller 0.2.0）

**Files:** `controller/service.py`、`controller/activity.py`、`controller/engines.py`、`controller/api.py`、`controller/__main__.py`、`controller/__init__.py`、`deploy/paddleocr-controller-watchdog.py`、相关 tests、`CHANGELOG.md`、`NOTICE`、验证文档。

**Interfaces:** 每引擎 `EngineRuntime{state,loaded,waiters,inflight,last_activity,idle_deadline,stop_pending,last_error,lock,generation,stop_task,idle_timer,ready_hold_until,warmup_until}`。

- [x] 先写失败测试：严格 5 秒、ready hold≤5、warmup_until、VL 活跃/v6 stop、反向、stop/ensure 竞争、stale loaded、stop 后 touch 拒绝、release retry 与新请求竞争、引擎故障隔离、GPU/startup busy 重试、启动失败/lease lost/探针恢复、owner_mismatch、recovery_until。
- [x] 实现每引擎 lock/generation/timer/stop_task 和串行 stop/start，timer 使用可注入 sleep/clock 的绝对 deadline 循环；shutdown/release 取消并等待所有派生任务。
- [x] 实现全引擎回收后的 GPU/release 分层与 release_retry_at；失败保留租约、loaded=false/degraded，不触发全域 stop。
- [x] 实现 lease_lost 受控重获取、takeover/startup GPU busy backoff 和 owner 周期复核；owner_mismatch 拒绝新动作、不 release、不自动 stop，health 按引擎脱敏。
- [x] 更新旧域级测试/规格替代说明，完整控制器/后端/前端测试与独立审查；提交 push。
- [x] 部署 71 DRY_RUN，验证真实 Agent 只读、health 脱敏、watchdog、容器/GPU 不变；更新验证文档并 push。

### Task 2：PP-OCRv6 全局启用勾选与冷启动重试（1.5.10）

**Files:** `backend/config.py`、`backend/api/admin_settings_router.py`、`backend/api/ocr_router.py`、`backend/api/convert_router.py`、`backend/services/ocr_client.py`、`backend/main.py`、capabilities 路由、`.env.example`、`frontend/src/components/UploadArea.vue`、`frontend/src/views/AdminPanel.vue`、用户/上传 stores、测试与 docs。

**Interfaces:** `GET /api/v1/engines/capabilities -> {ppocrv6_enabled:boolean}`；公共 `validate_engine()` 在写上传文件前拒绝禁用引擎。

- [x] 先写失败测试：默认 false、管理员 bool 写入、普通用户只读、两个提交路由上传前拒绝、非法引擎不降级、历史/在途不受影响、v6 503/504 重试与预算。
- [x] 实现设置、capabilities 和公共校验；关闭时后端稳定错误，上传文件不落盘。
- [x] 在引擎选择前加勾选；管理员可改全局配置，普通用户只读；关闭复位 mineru，开启不触发 ensure/load；管理后台支持 bool。
- [x] v6 复用 503/504 退避重试与总预算，核对 5562 wait_s/启动超时。
- [x] 完整测试、浏览器回归、独立审查、push；08 已在用 v6，部署前先写入 `PPOCRV6_ENABLED=true` 并验证 capabilities，再部署 08 healthy，记录默认 false 与回滚。

### Task 3：两阶段真实接管、端口收口与 v6 自启关闭（1.5.11）

**Files:** 71 控制器 env/systemd/takeover.ok、v6 容器配置、验证文档、外部 §十九回写；核对但不改 08 引擎地址，不改 Aster 文件。

- [x] 确认 Task 1/2 已发布，Aster 提供 prepare/activate 或等价两阶段脚本、脱敏 diff、health 和回滚证据。
- [x] prepare：活跃任务为 0，停旧网关并部署 0.4.x；控制器保持 DRY_RUN，业务 fail-closed，owner 三字段正确。此阶段完成 5561/7862/8118 本机收口与 v6 重建（保留模型缓存），创建 takeover.ok 前用 ss/防火墙证明无直连。
- [x] activate：创建 takeover.ok，控制器改真实配置并重启，验证 write_operations_available；旧 v6 RestartPolicy=no。
- [x] 联调 VL/v6 冷/热请求、失败不转发、长请求、单引擎 stop、租约保持/释放、GPU 达标。
- [x] 不以重启整台服务器作为验收；记录回滚（先控制器 DRY_RUN/移除 ok，再 Aster 0.3.2）与实际证据，push docs。

**阻塞说明：** Task 3 依赖 Aster 两阶段生产切换；未提供证据前只能 DRY_RUN/临时实例失败路径联调，不能宣称真实按需加载已上线。
