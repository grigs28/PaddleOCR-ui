# PaddleOCR 域控制器 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在本仓库实现可独立部署到 71 的 PaddleOCR 域控制器，完成租约、VL/v6 生命周期、活动保活、故障回收和 DRY_RUN 影子部署，生产 TAKEOVER 等 Aster 后续改造。

**Architecture:** 顶层独立 `controller/` 包以 host systemd 单进程运行，绝不 import `backend.*`。aiohttp 提供回环控制面，httpx 调中心和 Agent；状态机、活动表、引擎和客户端均可注入 fake/clock 做无 sleep 的 TDD。

**Tech Stack:** Python 3.12、asyncio、aiohttp 3.12.6、httpx 0.28.1、pydantic-settings 2.9.1、unittest、systemd。

**Spec:** `docs/superpowers/specs/2026-12-12-paddleocr-domain-controller-design.md`（含第 17 节施工裁定）。

## Global Constraints

- 控制器只放 `controller/`，不 import `backend.*`，不连接 UI 数据库，不进入现有 UI Dockerfile/compose。
- 只监听 `127.0.0.1:7870`；08 UI 地址不变；不修改 Aster、5562、中心、Agent、MinerU 或其配置。
- 默认 `ENABLED=0`、`DRY_RUN=1`、`TAKEOVER=0`；真实动作必须三者分别满足 `ENABLED=1,DRY_RUN=0,TAKEOVER=1`。
- TAKEOVER 还需要 5562 owner 三字段和 `/etc/paddleocr/takeover.ok`；本计划只到 P1 DRY_RUN，不执行真实租约/容器写操作。
- release 前必须停止受管引擎并验证整卡 `used_mb <= 1024`；持续不达标进入 error，永不强制 release。
- `/health` 可回环只读；`/status` 和所有写操作必须校验 `X-Controller-Token`，未配置 token 默认拒绝。
- 不把 token 写入仓库、日志、状态文件或响应；不读 Aster 私有 env；不挂 Docker socket。
- 每任务独立审查/测试/push/写 docs/部署 08 版本；Task 5 另外部署 71 DRY_RUN。版本依次 1.3.16、1.3.17、1.3.18、1.3.19、1.4.0。
- 所有 commit 末尾添加 `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

## Review Focus

- 同域 acquire 返回已有 lease：不能当独占证明，由 Task 2 的响应解析和 Task 3 的 TAKEOVER 前置测试覆盖。
- Agent `gpu.list` 查询失败返回空数组：不能当 GPU 空闲，由 Task 2 的“空数组+无诊断”失败测试覆盖。
- 控制器重启时 195 页请求仍 heartbeat：heartbeat 必须 upsert，60 秒恢复静默期不能释放，由 Task 1 活动测试和 Task 3 启动测试覆盖。
- 单请求 ensure 504 后共享 acquire 仍在后台：后续请求可复用结果，由 Task 3 的等待模型测试覆盖。
- 写请求缺 token、日志/health 含 token：默认拒绝且任何输出脱敏，由 Task 4 的 API/日志测试覆盖。
- 非受管 GPU 占用持续超过阈值：进入 error 而非强制 release，由 Task 3 的释放失败测试覆盖。

---

### Task 1: 独立配置、活动表与安全状态存储

**Files:**
- Create: `controller/__init__.py`
- Create: `controller/config.py`
- Create: `controller/activity.py`
- Create: `controller/state.py`
- Create: `controller/tests/__init__.py`
- Create: `controller/tests/test_config.py`
- Create: `controller/tests/test_activity.py`
- Create: `controller/tests/test_state.py`
- Create: `requirements-controller.txt`

**Interfaces:**
- Produces: `ControllerSettings.from_env() -> ControllerSettings` 和 `real_actions_allowed -> bool`。
- Produces: `ActivityRegistry.start(engine, request_id, now)`、`heartbeat(...)`、`end(...)`、`active_count(engine=None)`、`last_activity`、`expire_stale(now)`、`snapshot()`。
- Produces: `StateStore.load() -> dict`、`StateStore.save(mapping) -> None`，原子写且只接受白名单字段。

- [x] **Step 1: 写配置与三重闸门失败测试**

固定默认值：`ENABLED=0`、`DRY_RUN=1`、`TAKEOVER=0`、listen `127.0.0.1:7870`、TTL 3600、wait chunk 600/total 9000、idle 5、stale 14400、GPU threshold 1024、recovery 60、warmup hold 300、drain timeout 10800。
用环境字典/临时 env 验证只有 `ENABLED=1,DRY_RUN=0,TAKEOVER=1` 时 `real_actions_allowed=True`；缺 token 文件路径时写操作配置不可用。

- [x] **Step 2: 写活动与状态失败测试**

- start 同一 `engine+request_id` 幂等；heartbeat 对未知 ID upsert；end 未知 ID no-op 且计数不为负。
- inflight 分引擎统计；last_activity 随 start/heartbeat 更新；stale 使用 14400 秒阈值。
- 60 秒 recovery 窗口语义可由状态字段表示，不使用真实 sleep。
- StateStore 原子替换、损坏 JSON 安全返回空状态并保留诊断、拒绝 token/secret 键和非白名单字段。

- [x] **Step 3: 验证 RED**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Expected: 模块不存在，测试 FAIL。

- [x] **Step 4: 实现最小配置、活动和状态模块**

`requirements-controller.txt` 只列 `httpx==0.28.1`、`aiohttp==3.12.6`、`pydantic-settings==2.9.1`。配置不读 UI `.env`；活动仅内存；状态临时文件同目录替换并设 0600。

- [x] **Step 5: 验证 GREEN 与隔离**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Expected: 全部 PASS；测试还断言 import 后 `backend.database/backend.main/backend.services.task_engine` 不在 `sys.modules`。

- [x] **Step 6: Commit**

```bash
git add controller requirements-controller.txt
git commit -m "feat: 增加域控制器配置与活动状态基础"
```

### Task 2: 中心租约、Agent 客户端与引擎生命周期

**Files:**
- Create: `controller/lease.py`
- Create: `controller/agent.py`
- Create: `controller/engines.py`
- Create: `controller/tests/test_lease.py`
- Create: `controller/tests/test_agent.py`
- Create: `controller/tests/test_engines.py`

**Interfaces:**
- Produces: `LeaseInfo(lease_id, epoch, server_id, gpus, workers, expires_at)`。
- Produces: `LeaseClient.acquire(wait_s) -> LeaseInfo`、`renew(lease) -> LeaseInfo`、`release(lease) -> None`；HTTP 错误分类包含 status/detail。
- Produces: `AgentClient.exec(op, **params) -> dict`、`docker_action(action, container)`、`gpu_used_mb() -> int`、`container_states() -> dict`。
- Produces: `EngineManager.start(engine)`、`stop(engine)`、`health(engine)`、`gpu_free_ok()`、`stop_all()`，引擎为 `vl|v6`。

- [x] **Step 1: 写中心契约失败测试**

用 `httpx.MockTransport` 固定：
- acquire body `{domain:'PADDLEOCR',gpus:[0],workers:1,ttl_s:3600,wait_s:600}`；200 解析精确 `lease_id/epoch/server_id/expires_at`。
- renew/release 回传同一 lease_id/epoch/domain；中心错误读取 `detail`，401/403/404/409/504 不伪装成功。
- acquire 复用同一 lease 只返回信息，不设置“独占”标志；expires_at 为 Unix 秒。

- [x] **Step 2: 写 Agent 与引擎失败测试**

- `docker.start/stop` body 使用容器名；`svc.status` 使用 manifest 服务键；Agent 错误读取 `ok/error`。
- `gpu.list` 返回非空 used_mb 可解析；空数组且没有有效诊断时抛 `GpuStatusUnavailable`，不得返回 0。
- VL start 顺序 `paddle-vlm-server → paddle-vl18`，stop 反向；health 7862+8118 均 200–399 才 ready。
- v6 配置旧 `paddleocr-gpu`/5561 可替换为新容器/7861；stop_all 反向，任一失败不继续宣称成功。

- [x] **Step 3: 验证 RED**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Expected: 新客户端/引擎模块不存在，FAIL。

- [x] **Step 4: 实现客户端和 EngineManager**

中心使用 HTTPS/CA、不跟随重定向、响应上限 1MiB；Agent body 小于 64KiB。客户端接受注入的 AsyncClient；DRY_RUN 只读 health/status，所有 acquire/docker.start/stop/release 经统一动作闸门，不能由这些类绕过。

- [x] **Step 5: 验证 GREEN 与全量回归**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Expected: 全部 PASS，既有测试不回归。

- [x] **Step 6: Commit**

```bash
git add controller/lease.py controller/agent.py controller/engines.py controller/tests
git commit -m "feat: 实现域控制器租约与引擎客户端"
```

### Task 3: 控制器状态机、保活、回收与启动对账

**Files:**
- Create: `controller/service.py`
- Create: `controller/tests/test_service.py`

**Interfaces:**
- Consumes: Task 1/2 全部接口。
- Produces: `ControllerService.ensure(engine, request_id, wait_s)`、`touch(...)`、`warmup(engine)`、`request_release(force=False) -> operation_id`、`tick(now)`、`startup_reconcile()`、`snapshot()`。
- Produces: 状态 `disabled/idle/acquiring/loading/ready/serving/draining/stopping/releasing/lease_lost/error`。

- [x] **Step 1: 写 ensure、活动与空闲失败测试**

用 FakeLease/FakeEngine 和注入时钟：
- 未 acquire 成功绝不 start；并发 ensure 只 acquire/start 一次；ensure 不增加 inflight。
- 单请求 180 秒到期返回 `lease_wait_timeout`，共享 acquire 后台继续，后续 ensure 可复用成功结果；加载超时区分 `engine_load_timeout`。
- touch start/heartbeat/end 使用 Task 1 活动表；warmup pin 300 秒；等待 ensure 的请求和 inflight 都阻止释放，域队列全部完成后持续 idle 5 秒才回收，任一引擎有活动就不停。
- 释放顺序为 drain→stop 反序→整卡 GPU 校验→release；stop/GPU 失败进入 error 且不 release。

- [x] **Step 2: 写租约丢失、重启与接管失败测试**

- renew 失败不延长 expires_at；明确 lost/TTL 到期立即停止新 ensure 并 stop，允许在途失败，绝不无租约服务。
- heartbeat 未知 ID upsert；启动后 60 秒 recovery 内不 idle release；release force 立即取消活动但仍需 stop+GPU 校验。
- TAKEOVER 缺 5562 `lifecycle_owner=paddleocr-controller`、`lease_management=false`、`container_management=false` 或 takeover.ok 任一条件即拒绝。
- release 返回 operation id，重复 release 409；普通 drain 超时停止引擎但不绕过 GPU 校验。

- [x] **Step 3: 验证 RED**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Expected: `ControllerService` 不存在，FAIL。

- [x] **Step 4: 实现状态机**

所有等待和定期动作由可注入 clock/tick 驱动；后台共享 acquire 与单请求 wait 分离。状态快照只含白名单摘要，operation 可查询；真实动作统一检查 Task 1 三重闸门和 Task 3 接管前置。

- [x] **Step 5: 验证 GREEN 与全量回归**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Expected: 全部 PASS，无真实 sleep、网络或容器调用。

- [x] **Step 6: Commit**

```bash
git add controller/service.py controller/tests/test_service.py
git commit -m "feat: 实现域控制器保活与回收状态机"
```

### Task 4: 回环 API、单实例入口与 systemd/watchdog 交付物

**Files:**
- Create: `controller/api.py`
- Create: `controller/__main__.py`
- Create: `controller/tests/test_api.py`
- Create: `controller/tests/test_isolation.py`
- Create: `deploy/paddleocr-controller.service`
- Create: `deploy/paddleocr-controller.env.example`
- Create: `deploy/paddleocr-controller-watchdog.py`
- Create: `deploy/paddleocr-controller-watchdog.service`
- Create: `deploy/paddleocr-controller-watchdog.timer`

**Interfaces:**
- Produces: `GET /health`、`GET /status`、`POST /ensure`、`POST /touch`、`POST /warmup`、`POST /release`，路径无前缀。
- `/status` 和写操作要求 `X-Controller-Token`；未配置 token 时默认拒绝。
- Produces: `python -m controller` 单实例入口、flock、SIGTERM/SIGINT 优雅停止；watchdog 只停受管容器，不 acquire/release。

- [x] **Step 1: 写 API 失败测试**

用 aiohttp 测试工具/fake service 固定：
- health 200 且含 controller/state/lease/engines/inflight/gpu/version，不含 token。
- status/ensure/touch/warmup/release 缺 token 或错 token 返回 401；正确 token 才调用 service。
- ensure 映射 ready 200、不可用 503、租约/加载超时 504；touch end 未知 ID 200 no-op；release 202 返回 operation id，重复 409。
- disabled/dry_run 状态可观察，真实动作不可由 API 绕过。

- [x] **Step 2: 写隔离和部署静态检查**

断言 import controller 不加载 backend.*；service/env 示例默认三闸门、7870、VL/v6 配置和 `PADDLEOCR_CTRL_` 前缀；示例不含真实 token；unit 只使用独立 venv，不引用 UI compose；watchdog 不含 acquire/release。

- [x] **Step 3: 验证 RED**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Expected: API/入口和部署文件缺失，FAIL。

- [x] **Step 4: 实现 API、入口和部署文件**

保持路由/状态字段与 Task 3 一致；错误响应不返回内部 token/堆栈。systemd Restart=always；timer 定期检查，健康连续失败才调用 watchdog，watchdog 与控制器恢复使用互斥锁。

- [x] **Step 5: 全量自动验证**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Run: `python -m unittest discover -s backend/tests -p 'test_*.py' -v`  
Run: `cd frontend && node --test tests/*.test.js && npm run build`  
Expected: 全部 PASS/build 成功，无新增警告。

- [x] **Step 6: Commit**

```bash
git add controller deploy
git commit -m "feat: 增加域控制器回环API与部署单元"
```

### Task 5: 71 DRY_RUN 影子部署、Aster 接入文档与综合审查

**Files:**
- Create: `docs/superpowers/2026-12-12-域控制器验证记录.md`
- Modify: `/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md`（仅用户授权文档）
- Modify: `CHANGELOG.md`
- Modify: `NOTICE`
- Modify: `CLAUDE.md`

**Interfaces:**
- 部署仅本控制器到 71，ENABLED=1、DRY_RUN=1、TAKEOVER=0；不写 Aster 配置，不执行真实 acquire/start/stop/release。
- Aster 后续契约使用 Task 4 路径和第 17 节 owner/token/touch 语义。

- [x] **Step 1: 完整本地验证与独立全计划审查**

Run: `python -m unittest discover -s controller/tests -t . -v`  
Run: `python -m unittest discover -s backend/tests -p 'test_*.py' -v`  
Run: `cd frontend && node --test tests/*.test.js && npm run build`  
Expected: 全部 PASS。让新 reviewer 审查完整控制器 diff、故障状态机、安全和部署边界；发现问题先做一轮修复复审。

- [x] **Step 2: 在 71 安装独立 venv/systemd DRY_RUN**

先检查目标路径/unit 是否已存在，存在则停止并报告，不覆盖。安装到 `/opt/paddleocr-controller`，env 0600，启用并启动 `paddleocr-controller.service`；watchdog timer 在 DRY_RUN 下也只记录，不执行 stop。

- [x] **Step 3: 验证影子运行**

- `systemctl is-active/is-enabled` 正常。
- `curl 127.0.0.1:7870/health` 返回 `dry_run=true,takeover=false`，无 secret。
- 日志没有 acquire/start/stop/release 实际请求；VL/v6/5562/MinerU 容器状态与部署前一致。
- 不启动真实写操作，不创建 takeover.ok，不开放 7870 到非回环地址。

- [x] **Step 4: 写 Aster 接入要求与验证记录**

在授权文档追加 §十八：控制器实际接口、owner 三字段、ensure/touch/start/heartbeat/end、token 下发、纯转发 health、异步 release、Aster 修改清单、切换前置和回滚。明确“我方 P1 已完成，P2 等 Aster”，不要宣称生产接管。
更新 CHANGELOG 1.4.0、NOTICE、CLAUDE.md 的独立控制器说明和验证记录；08 按每任务发布流程部署 1.4.0，UI 功能行为不变。

- [x] **Step 5: Commit、push 与记录**

提交全部实现/文档并 push；记录 08 版本/health、71 DRY_RUN 状态、未执行的 P2/P3 和回滚方式。生产真实接管必须等 Aster 完成后另立任务。
