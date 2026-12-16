# PaddleOCR 多卡按需控制器实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement task-by-task.

**Goal:** 在 71 legacy 不变的前提下，让 PaddleOCR 控制器在 70 上按中心允许 GPU 拉取配置、逐卡租退、按需加载 VL/v6、共卡、多实例分发和空闲回收。

**Architecture:** 新增多卡模式（`PADDLEOCR_CTRL_MULTICARD=1`）和独立 `MultiCardService`；以 `cards.json` 描述每卡容器/端口；每卡独立 `group_id` 单卡租约；控制器提供 VL/v6 本地前端代理供 5562 固定转发。

**Spec:** `docs/superpowers/specs/2026-12-16-paddleocr-multicard-controller-design.md`

## Global Constraints

- 不改 Aster 代码；不改变 71 legacy 行为；不改 MinerU 网关；不改 UI。
- 中心只提供允许 GPU 配置和租卡/续租/退租；模型加载、实例数、请求分发、空闲回收由控制器负责。
- 每张卡最多 1 VL + 1 v6，可共卡；每卡独立 `group_id=paddleocr-gpu-<gpu>`，单卡租、单卡退。
- 只用中心允许且 `cards.json` 配置存在的物理 GPU。
- 停止实例且该卡 GPU 显存达标后才 release 租约。
- 不写入凭据/token 到日志、状态或文档。
- 分支保持 `feature/preview-performance`，不合并 master。
- 每任务独立实现、独立审查、完整测试、push；部署 70 与验证由控制器协调执行。

## Review Focus

1. 同组形状/中心 0.39.82 规则：每卡独立租约，绝不自动扩容或带 gpus 退租。
2. VL/v6 需求计算与共卡：只请求 VL 不加载 v6；两者同时到只用一张卡；并发多 VL 才申请下一卡。
3. 租约/GPU 安全：无实例且 GPU 达标才退租；租约丢失、停止失败、中心异常不能误退或误加载。
4. 请求分发：前端只转发到已加载实例，流式处理，维持 active 计数与空闲回收。
5. 71 回归：legacy 模式所有既有测试保持通过。

---

### Task 1: 基础能力（配置、卡规格、中心拉取、租约 group_id、按卡 GPU 查询）

**Files:**
- Modify: `controller/config.py`
- Modify: `controller/lease.py`
- Modify: `controller/agent.py`
- Create: `controller/multicard_config.py`
- Create: `controller/center_config.py`
- Create: `controller/tests/test_multicard_foundation.py`

**Interfaces:**
- `ControllerSettings` 新增：`multicard: bool = False`、`card_specs_file: Path | None = None`、`instance_capacity: int = 1`、`config_ttl_s: int = 60`、`container_backend: str = "agent"`；env 前缀 `PADDLEOCR_CTRL_`。
- `LeaseInfo` 增加 `group_id: str = "default"`；`LeaseClient.acquire(wait_s, *, gpus=None, group_id=None)`：默认沿用 `self._gpus`，提供 `gpus` 时发送该列表，提供 `group_id` 时 body 带 `group_id`；解析响应 `group_id`（缺省 default）。
- `AgentClient.gpu_used_mb(gpu_index: int | None = None)`：默认 `settings.gpu`，可按物理卡查询；其他行为不变。
- `multicard_config.py`：
  - `load_card_specs(path) -> CardSpecs`：校验 `front.vl/v6.listen`、`cards.<gpu>.vl/v6` 的 `containers`（非空）、`health_urls`（非空 http 回环）、`upstream`（http 回环）；gpu key 非负整数。
  - dataclass `CardEngineSpec(containers, health_urls, upstream)`、`CardSpec(gpu, vl, v6)`、`CardSpecs(front, cards)`。
- `center_config.py`：
  - `AllowedConfig(server_id, epoch, revision, vl_gpus, v6_gpus, last_error, updated_at)`。
  - `parse_center_config(payload, card_specs) -> AllowedConfig`：支持 `domains.PADDLEOCR.models.vl/v6.gpus`（`enabled=false` 视为空）和域级 `gpus`；只保留非负整数、去重、且存在于 card_specs 的卡；非法/缺失记录 `last_error` 不抛异常。
  - `CenterConfigClient(center_url, token, ca_file, card_specs, timeout=3)`：`fetch() -> AllowedConfig`，HTTPS、禁重定向、响应 ≤256KB、header `X-Agent-Token`；401/异常保留上次值并在返回中保留 `last_error`；测试用注入 client/transport。

- [ ] **Step 1: 写失败测试**：覆盖 config 新字段 env 解析；lease acquire 带 group_id/gpus 及响应解析；agent 指定卡 gpu 查询；cards.json 合法/非法校验；center config 的 models、domain gpus、disabled、非法/越界卡、401/异常保留 last-known-good。
- [ ] **Step 2: 运行 RED**：`python -m unittest controller.tests.test_multicard_foundation -v`。
- [ ] **Step 3: 实现上述模块与改动**，保持现有默认行为不变。
- [ ] **Step 4: GREEN + 既有 346 项控制器测试全部通过**。
- [ ] **Step 5: 独立审查、提交、push**。

---

### Task 2: 多卡控制器核心（租约、按需实例、共卡、空闲回收）

**Files:**
- Create: `controller/multicard.py`
- Create: `controller/tests/test_multicard_service.py`
- Modify: `controller/config.py`（如需要补充字段）

**Interfaces:**
- `ContainerBackend` 协议：`async start(name)`、`async stop(name)`、`async list_states()`；实现 `AgentContainerBackend(agent)`、`DockerCliBackend(docker_bin="docker")`。
- `MultiCardService(settings, card_specs, lease_client, agent, backend, center_config, *, clock/sleep/http_get 可注入)`：
  - `async startup() -> None`：初始化配置、卡状态、根据 cards 状态决定 idle。
  - `async refresh_config(force=False)`：TTL 拉取；成功替换 allowed，失败保留旧值。
  - `async ensure(engine, request_id, wait_s) -> dict`：按第 6 节需求计算；优先共卡；不足时按允许卡升序 acquire 单卡租约（`group_id=paddleocr-gpu-<gpu>`）；启动容器并等待 health_urls 全部 200–399；容量槽满时等待/超时（LeaseWaitTimeout/ServiceError 风格）。
  - `async touch(engine, request_id, phase) -> dict`：start/heartbeat/end 维护 active request_id 与 last_activity。
  - `async tick()`：续租、空闲计时停止、停实例、GPU 达标后退租、重试失败卡。
  - `snapshot() -> dict` 与 `health_snapshot() -> dict`：按设计第 7 节；旧字段保持。
  - `async shutdown()`/`aclose()`：清理租约/前端。
- `ContainerBackend` 测试用 fake；`AgentClient.gpu_used_mb` mock。
- 租约：`LeaseClient.acquire(wait_s, gpus=[gpu], group_id=...)`、`renew`、`release`；每卡独立。
- 实例停止：反向顺序 stop containers，`gpu_used_mb(gpu) <= gpu_free_mb_threshold` 才 release。
- `instance_capacity` 默认 1；`active_rids` 按 engine 计数。

- [ ] **Step 1: 写失败测试**（fake backend/lease/agent）：VL only 租卡0只起 VL；v6 only 只起 v6；VL+v6 共卡0一条租约；2 并发 VL（容量1、允许[0,1]）租卡0/1并各起 VL；卡1 空闲后单独 release，卡0 保留；停止失败或 GPU 未达标不退租；中心配置拉取失败沿用旧配置；租约丢失清理单卡；状态字段完整。
- [ ] **Step 2: RED**。
- [ ] **Step 3: 实现 `controller/multicard.py`**（可拆辅助类但保持单一职责）。
- [ ] **Step 4: GREEN + 全量控制器测试**。
- [ ] **Step 5: 独立审查、提交、push**。

---

### Task 3: 前端代理与运行入口接线

**Files:**
- Create: `controller/front_proxy.py`
- Modify: `controller/api.py`
- Modify: `controller/__main__.py`
- Create: `controller/tests/test_multicard_proxy.py`
- Modify: `controller/tests/` 既有测试仅做必要兼容调整

**Interfaces:**
- `FrontProxy(service, card_specs, *, timeout=3600, client_factory 可注入)`：两个 aiohttp 站点监听 `front.vl/v6.listen`；收到请求选该 engine 已加载且 active < capacity 的实例（最少 active）；流式转发 method/path/headers/body 到 `instance.upstream + path`；返回 status/headers/body；转发期间增加实例 active，结束减少；无可用实例等待最多 5s 或返回 503 `engine_not_loaded`。
- `api.py`：`_snapshot_fields` 增加透传 `cards`、`leases`、`config`（若存在），legacy 输出不变；`create_app` 兼容新服务。
- `__main__.py`：`settings.multicard` 为 true 时构建 `MultiCardService`（center config client、LeaseClient、AgentClient、backend、card_specs）并启动 `FrontProxy`；否则走现有 legacy 路径；启动时检查 card specs/配置，缺失 fail-closed；shutdown/aclose 关闭 proxy/service。
- 环境模板 `deploy/paddleocr-controller.env.example` 增加多卡注释项；新增 `deploy/paddleocr-cards.example.json`。

- [ ] **Step 1: 写失败测试**：proxy 选最少 active 实例、容量限制、转发路径/头/体、流式响应、无实例 503；api snapshot 透传新字段且 legacy 形状不变；build runtime 在 multicard=1 时选择 MultiCardService、缺失 cards 文件报错。
- [ ] **Step 2: RED**。
- [ ] **Step 3: 实现并接线**。
- [ ] **Step 4: GREEN + 全部控制器测试**。
- [ ] **Step 5: 独立审查、提交、push**。

---

### Task 4: 70 部署、真实验证、文档

**Files:**
- Modify: `controller/__init__.py`（版本 0.3.0）
- Modify: `CHANGELOG.md`、`NOTICE`、`CLAUDE.md`
- Create: `docs/superpowers/2026-12-16-PaddleOCR多卡70验证记录.md`
- 部署 70：控制器、cards.json、env/token、每卡 VL/v6 容器与端口、5562 网关（如需要）

- [ ] 部署 70 控制器多卡模式（不修改 71）。
- [ ] 用中心 70 配置验证：VL only、v6 only、VL+v6 共卡、并发 VL 租第二张卡、卡空闲单卡退租、GPU 校验、失败清理；记录真实租约/容器/GPU/接口证据。
- [ ] 验证 71 legacy 不受影响（控制器测试 + 71 健康/状态只读）。
- [ ] 更新文档、NOTICE、CHANGELOG、版本；最终独立审查；提交 push。
- [ ] 清理 70 测试容器/租约并恢复空闲；记录回滚路径。
