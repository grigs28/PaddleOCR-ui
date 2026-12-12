# VL/v6 独立域按需加载与启用开关实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 我方控制器统一持有域租约并按请求管理 VL/v6，引擎空闲最多 5 秒回收，v6 重启不常驻，UI 提供全局启用开关。

**Architecture:** 保留 Aster 中心租约服务和 5562 ensure/touch 契约。控制器把现有域级 stop_all 拆成引擎级回收与最后的域级 release；UI/后端只控制新 v6 任务是否允许，不直接控制模型。

**Tech Stack:** Python asyncio、httpx、FastAPI、Pydantic Settings、Docker Agent、Vue 3、Pinia、Element Plus、unittest、Node test。

**Spec:** `docs/superpowers/specs/2026-12-12-vl-v6-on-demand-design.md`  
**外部契约:** `/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md` §十九

## Global Constraints

- VL/v6 均由我方控制器管理，不采用 v6-only；不修改 Aster/MinerU 代码或配置。
- Aster 中心租约服务保留；5562 不再持有/管理域租约，只转发和通知活动。
- 等待 ensure + inflight 任一非零均不回收对应引擎；回收启动不晚于空闲 5 秒。
- v6 无 sleep API，空闲走 stop；GPU 未达标绝不 release。
- 启用开关默认关闭，只影响新任务，不中断在途，不代表常驻。
- 每任务审查、测试、push、部署/验证和 docs；真实接管必须满足 §19 owner/健康/活跃任务/回滚前置条件。

## Review Focus

- stop 与新 ensure 竞争：不能返回 ready 后立刻被旧 stop 停掉；Task 1 测试。
- VL 活跃/v6 空闲与反向：只回收空闲引擎，域租约保持；Task 1 测试。
- GPU busy/停止失败：保留租约并持续重试，不能卡死或强制放卡；Task 1 测试。
- 普通用户/直接 API 绕过勾选：不能创建新 v6 任务；Task 2 测试。
- 生产双管理：5562 未退出旧租约/容器管理前不得真实接管；Task 3 验证。

### Task 1：引擎级 5 秒回收与域租约分层（1.5.9 / controller 0.2.0）

**Files:** `controller/service.py`、`controller/activity.py`、`controller/engines.py`、相关 tests、`CHANGELOG.md`、`NOTICE`、验证文档。

- [ ] 先写失败测试：严格 5 秒、VL 活跃/v6 stop、反向、stop/ensure 竞争、GPU busy 重试、启动失败恢复。
- [ ] 实现每引擎 deadline 与串行 stop/start；保留共享 acquire、renew、activity 和 watchdog 契约。
- [ ] 实现全引擎回收后的 GPU/release 分层，GPU/停止失败持续重试且不强制放卡。
- [ ] 完整控制器/后端/前端测试与独立审查；提交 push。
- [ ] 部署 71 DRY_RUN 并验证真实 Agent 只读、容器/GPU 不变；更新验证文档并 push。

### Task 2：PP-OCRv6 全局启用勾选（1.5.10）

**Files:** `backend/config.py`、`backend/api/admin_settings_router.py`、`backend/api/ocr_router.py`、capabilities 路由、`frontend/src/components/UploadArea.vue`、用户/上传 stores、测试与 docs。

- [ ] 先写失败测试：默认 false、管理员写入、普通用户只读、直接 API 拒绝、在途/历史不受影响。
- [ ] 实现设置和 capabilities；关闭时后端拒绝新 v6 任务。
- [ ] 在引擎选择前加勾选；管理员可改全局配置，普通用户只读；开启不触发 ensure/load。
- [ ] 完整测试、浏览器回归、独立审查、push、部署 08 healthy、记录回滚。

### Task 3：VL/v6 真实接管与 v6 自启关闭（1.5.11）

**Files:** 71 部署配置、验证文档、外部 §十九回写；不改 Aster 文件。

- [ ] 确认我方 Task 1/2 已发布，Aster 已提供生产 0.4.x 版本、脱敏 diff、health 和回滚证据。
- [ ] 活跃任务为 0；确认 5562 旧 acquire/renew/release/start/stop 全部关闭，owner 三字段正确。
- [ ] 运维创建 takeover.ok，控制器开启真实 VL/v6 接管，旧 v6 RestartPolicy=no；未满足条件不得执行。
- [ ] 联调 VL/v6 冷/热请求、失败不转发、长请求、单引擎 stop、域租约保持/释放、GPU 达标。
- [ ] 验证 v6 不自启配置，不以重启整台生产服务器作为验收；记录回滚与实际证据，push docs。

**阻塞说明：** Task 3 依赖 Aster 按 §十九完成生产切换；在其未提供证据前，只能做 DRY_RUN/临时实例失败路径联调，不能宣称真实按需加载已上线。
