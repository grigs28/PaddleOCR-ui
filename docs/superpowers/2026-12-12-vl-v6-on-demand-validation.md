# VL/v6 独立域按需加载验证记录

日期：2026-12-12  
设计：`docs/superpowers/specs/2026-12-12-vl-v6-on-demand-design.md`  
计划：`docs/superpowers/plans/2026-12-12-vl-v6-on-demand.md`  
外部契约：`/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md` §十九

## 基线与责任边界

- VL/v6 均由 71 我方控制器统一管理并持 PADDLEOCR 租约；Aster 中心保留租约服务，5562 只纯转发 + health + ensure/touch，不采用 v6-only。
- 控制器基线 `python -m unittest discover -s controller/tests -t .`：**280/280**。
- 旧 v6 在 08 有 5 个任务，最近为 2026-12-12 12:44，当前 active=0，不能按未使用废弃。
- 当前 v6 `paddlex` PID 2055323 使用 6058MiB；整卡 7044MiB 中另两个进程为 MinerU `gradio_app.py` 256MiB 和其 VLLM EngineCore 704MiB，不归 v6，不得停止。
- 旧 v6 容器 `paddleocr-gpu` 当前 Up，RestartPolicy=`unless-stopped`；无 sleep API，目标空闲走 stop，重启不自动常驻。
- 当前生产：控制器 `dry_run=true,takeover=false,write_operations_available=false,lease=null`；5562 为 0.3.2；未真实接管。

## Aster 切换包状态

- Aster 已在 `/root/paddleocr-switch-20261212/` 准备 backup/staged/switch/rollback/verify/env.diff/SHA256SUMS/README；未应用、未重启 5562、未创建 takeover.ok。
- 门禁实测：缺失 takeover.ok 时 `switch.sh exit=1`；还检查 token、控制器 dry_run=false/takeover=true/write_operations_available=true 和切换后 owner 三字段，失败自动回滚。
- 外部 §19.7 与三引擎方案 §二十已记录包内容和脱敏 diff。只有我方引擎级回收与 DRY_RUN 验收完成并确定维护窗口后才执行 switch。
- **2026-12-12 23:43 Aster 两阶段包完成**：`2026.12.12-2-two-stage`，prepare/activate/rollback，旧单阶段禁用；30 项 gate 单测 + 12 项脚本测试通过，证据见外部 §19.9。生产 5562 仍为 0.3.2，未重启、未创建 takeover.ok、未真实接管。

## 实施前审查修订

- 独立设计审查指出引擎故障会拖垮另一引擎、lease_lost 无恢复、stop/ensure 陈旧 loaded、tick 不满足 5 秒、探针瞬时失败永久锁死、两个任务创建路由与 v6 重试缺口等；已全部改写进设计和计划，未开始实现。
- 每引擎必须有 lock/generation/timer/stop_task，故障只影响本引擎；ensure/touch 间 ready hold 同样不超过 5 秒，恢复活动从 recovery_until 起算。
- 08 生产两个引擎 URL 已实测均为 `http://192.168.0.71:5562`，开发 `.env` 的旧直连不构生产问题，不修改 08 地址。
- Aster switch.sh 与控制器 owner 探针存在循环依赖，外部 §19.8 已要求 prepare/activate 两阶段；未提供前不得执行现有单阶段切换。
- 复审确认架构可行、无新增 Critical；剩余 8 个实施细节已写死：ready hold≤5 秒、warmup_until、stop 后 touch 拒绝、release retry 与新请求竞争、prepare 端口收口、08 先置 PPOCRV6_ENABLED=true 保持连续、startup GPU busy 重试、owner_mismatch 不 release/不自动 stop。`both` 仅限 warmup/运维，timer 使用可注入 clock。

## Task 1：引擎级 5 秒回收与域租约分层（1.5.9 / controller 0.2.0）

### 实施（2026-12-12）

- 控制器升级到 **0.2.0**，`controller/service.py` 引入每引擎 `EngineRuntime`：`state/loaded/waiters/inflight/last_activity/idle_deadline/stop_pending/last_error/lock/generation/stop_task/idle_timer/ready_hold_until/warmup_until`，并补充 `load_done/last_waiter_left/stop_retry_at`。
- `lock + generation` 串行每个引擎的 stop/start；`stop_pending` 时 ensure 等待 stop 任务结束后重新 `docker.ps + health + start`；运行中但 health 失败会先清理再启动，陈旧 `loaded` 不再返回 ready。
- 每引擎 idle timer 使用注入 `clock/timer_sleep` 的绝对 deadline 循环，基准为 `max(last_activity,last_waiter_left,load_done,recovery_until,warmup_until)`，deadline=基准+5 秒；ensure→touch(start) 的 ready hold ≤5 秒；warmup 设置/取消/重算 timer；tick 仅做兜底对账。
- 引擎级启动/停止失败只写该引擎 `error/degraded` 与 `last_error`，不写域 `error`、不阻断另一引擎；stop 失败保持 `loaded=false`、保留租约并按指数退避重试。
- 域租约释放分层：所有引擎 `loaded=false`、waiters/inflight 为 0、无派生任务且 GPU `free` 才 release；GPU busy 写 `release_retry_at` 持续重查，不强制 release；新 ensure/touch 在未 stopping 前取消重试并复用租约，stopping 后 ensure 等待并重新 acquire、touch 返回 409/503。
- `lease_lost` 清理与 GPU 校验完成才回 idle 重新 acquire，否则 fail-closed；startup GPU busy、takeover 探针/`takeover.ok` 缺失改为退避重试；接管期间周期复核 5562 owner 三字段，失配进入 `owner_mismatch`，拒绝新动作但不 release、不自动 stop。
- `/health` 使用 `health_snapshot()`：只返回 state/startup_pending/lease_held/engines/inflight/gpu；lease 身份、operation、retry 时间与引擎 `last_error` 仅在鉴权 `/status` 返回。鉴权 `/status` 额外返回脱敏 `owner_verified`（仅完整 takeover 校验成功为 true）。watchdog 的 `BAD_STATES` 覆盖 `error/lease_lost/startup_incomplete/takeover_pending`；真实接管下 stop 前还必须要求 `owner_verified=true`，`takeover_pending`、DRY_RUN、状态不可读或 owner 未验证都只记录、不动作；引擎级 degraded 与 owner_mismatch 不会触发全域停容器。默认失败阈值 14 次检查（N 次检查之间只有 N-1 个间隔，实际 13 × 5 = 65 秒），大于 startup `startup_retry_max_s=60`；1.5.12 修正了 1.5.11 按 13 次 × 5 秒计、实际仅 12 个间隔 = 60 秒的 off-by-one，stop 语义与 `owner_verified` 门禁不变。
- 配置新增 `OWNER_RECHECK_S`、`STOP_RETRY_BASE_S`、`RELEASE_RETRY_BASE_S`（env example 已同步），控制器 `__version__=0.2.0`。

### 审查 Fix Round 1（2026-12-13）

- owner_mismatch 恢复：有效健康后按 lease/loaded 清 state、重建每引擎 idle timer 并 persist；周期探针异常/非 dict 一律 fail-closed。
- release 在停止前与 `lease_client.release` 前强制复核 owner；owner 类错误不排 release retry，进入 mismatch 取消既有 retry。
- draining 阶段 ensure 立即 409/503 且不新增 waiter；等待 stopping/releasing 的 ensure 取消会传播 CancelledError 并在 finally 减少计数。
- stop retry 在 load/waiters/activity/stop_pending 时跳过，并使用 force=False 遵守 generation。
- release/force release 取消并等待全部 load_task 后再 `docker.ps` 对账，启动中容器不会被遗漏。
- startup `docker.ps`/stop 瞬时失败改走 startup backoff 重试，不进入永久 error；域状态显式为 `startup_incomplete`，health/status 标记 `startup_pending=true`，真实接管下 watchdog fail-safe 停受管容器，DRY_RUN 只记录。
- Fix Round 2：adopted stored-lease 分支 `docker.ps` 失败也回 pending + `_schedule_startup_retry()`，不置 startup_done；新增退避恢复测试。
- Fix Round 3：stored lease 续租失败区分暂时失败（保留存储租约、pending、backoff、不 stop）与 explicit lost（清内存租约并走受控 lose/cleanup，不直接完成 unleased）；引入 `startup_incomplete` 状态贯穿 ensure/release/health/status/watchdog；补两类续租失败与 startup_pending/watchdog/DRY_RUN 测试。
- Fix Round 4（startup ownership/pending 持久化与 watchdog 门禁）：
  - startup 在任何探针/persist 之前缓存 state file 中的 stored lease；pending 且非 explicit lost 期间 `_persist_state()` 继续写入 pending lease，`touch(end)`、`_TakeoverRetry`、`_OwnerFieldsMismatch` 不再抹掉磁盘租约；adopt 成功/explicit lost/startup 完成时清理缓存。
  - 新增 `takeover_pending`（探针失败/`takeover.ok` 缺失/owner 未验证）：阻断 ensure/touch/release，watchdog 不得执行破坏性动作；owner 验证后的对账失败仍为 `startup_incomplete`，可按 backoff 重试。
  - `/status` 增加脱敏 `owner_verified` 布尔，仅 `_check_takeover()` 真实成功才为 true，重启/失配为 false；watchdog stop 前重新读取 `/status` 并要求 `owner_verified=true`，不能只靠环境变量。
  - watchdog 默认失败阈值改为 13 次 × 5 秒（1.5.11 实际只产生 12 个间隔 = 60 秒，1.5.12 修正为 14 次检查 = 13 × 5 = 65 秒，> startup 退避上限 60 秒），保留连续恢复、recovery lock 与 DRY_RUN 只记录；补 takeover_pending/owner_verified=false/owner_verified=true startup_incomplete/连续恢复测试。
- Fix Round 5（startup 状态文件不可读期间禁止写盘）：
  - `takeover_pending` 因 `StateStore.read_failed=True` 进入时，`_persist_state()` 在 startup 完成/内存 lease 接管前直接返回，不调用 `StateStore.save`、不改变原文件任何字节；成功 `load()` 后清除标记。
  - 修复“迟到的 `touch(end)` 用无 lease 空状态原子覆盖损坏文件、下一轮误判 unleased 并 stop 引擎”的 HIGH 残留；正常 pending lease 持久化与 explicit lost 清理不受影响。
  - 新增 `test_late_touch_end_does_not_overwrite_unreadable_state_file`：损坏状态→takeover_pending→迟到 end（save 未被调用、原字节不变）→修复文件→重读续租成功 ready、不 stop。

### 测试（本地绿）

- `python -m unittest discover -s controller/tests -t .`：**345/345**（基线 280 + 新增 65），覆盖严格 5 秒边界（4.999/5.0）、ready hold、warmup_until 重算、VL 活跃/v6 回收与反向、stop/ensure 竞争、stale loaded、stop 后 touch 409、GPU busy release 重试与新请求竞争、ensure 等待 stopping 后重新 acquire、引擎启动/停止故障隔离与退避、startup GPU/探针/`docker.ps`/stop 瞬时失败重试、stored lease 暂时续租失败 pending（不 stop）与 explicit lost 受控清理、startup pending 期间探针失败/`touch(end)`/owner 字段失配均保留磁盘租约、状态文件不可读期间迟到 `touch(end)` 不写盘且原字节不变、next retry 续租恢复、takeover_pending 阻断 ensure/touch/release 且不 stop、adopted stored-lease `docker.ps` 失败退避恢复、lease_lost 受控恢复、owner_mismatch 恢复与 owner_verified 复位/恢复、release 停止前/中途 owner 失配不 stop/release、recovery_until、drain 阶段 ensure 快速拒绝与取消计数、stop retry 与 ensure 并发、load 未完成 force release、startup_pending/owner_verified health/status、watchdog takeover_pending/owner_verified=false 不停容器、owner_verified=true startup_incomplete 超阈值停容器、连续恢复与 recovery lock、DRY_RUN fail-safe、shutdown/aclose 取消派生任务、health 脱敏与 `/status` 详细字段。
- 后端 `pytest backend/tests`：**44 passed（44 subtests）**。
- 前端 `node --test tests/*.test.js`：**106/106**；`npm run build` 成功（仅既有 chunk 体积告警）。

### 独立审查结论

- 初次审查发现 4 Critical/3 Important；随后经过 5 轮修复与 scoped 复审，owner/release/drain/load/startup、stored lease 持久化与 unreadable state 问题全部关闭，最终 **SPEC ✅ / QUALITY Approved**，无未决 Critical/Important。
- 实现提交：`e4d2de1`；审查修正：`f836ecf`、`0c8123a`、`0438a98`、`d27b7d0`、`dfe607a`。发布控制器复验：控制器 345/345、前端 106/106、后端 44/44、构建成功。
- 既有 Minor（tick/timer 重建、stop retry 清理、配置初始值、dead code、warmup 清理、health 刷新/文档等）记录给最终全分支审查，不作为本任务隐藏项。

### 部署（71 DRY_RUN）

- 目标：`/opt/paddleocr-controller` 升级 0.2.0，已备份 0.1.0 至 `/opt/paddleocr-controller-backup-0.1.0-20261213`，后续安全修正另备份至 `/opt/paddleocr-controller-backup-0.2.0-pre-round5`；保持 `ENABLED=1,DRY_RUN=1,TAKEOVER=0`，未创建 takeover.ok，未执行 acquire/start/stop/release。
- 首轮部署曾发现包只含 `controller/`、漏掉 `deploy/` 导致旧 watchdog，补齐完整包后重新运行全部测试；该环境问题未伪装成代码通过。
- 最终验证：版本 0.2.0、health 脱敏、`startup_pending=false`、status 含 `owner_verified=false`（DRY_RUN 未验证，符合预期）、watchdog active 且日志 `controller status OK`。
- 真实 Agent `docker.ps/gpu.list` 只读正常：VL 两容器 exited、旧 v6 running、MinerU running；GPU used 7046MiB，部署前后 GPU 与容器状态一致，5562 仍为 0.3.2。
- root 控制器完整测试 **345/345**；watchdog failure threshold 已从旧值 3 同步为 **13**（当时按 13 × 5 计为 65 秒；1.5.12 发现 13 次仅 12 个间隔 = 60 秒，已改为 14 次检查 = 65 秒），env 备份位于 `/opt/paddleocr-controller-backup-0.2.0-pre-round5/controller.env`。
- 71 回滚：恢复上述备份中的源码与 env 后 `systemctl restart paddleocr-controller`；真实接管从未开启。

### 部署（08）

- 目标镜像：`paddleocr-ui:1.5.9`；回滚镜像：`paddleocr-ui:1.5.8`。部署前活跃任务为 0。
- `GET /api/version` → `1.5.9 / PaddleOCR-VL-1.8-0.9B`；`GET /health` → ok，Docker health 等待至 healthy；新容器后端回归 `44/44`，UI 镜像不包含 `/app/controller`，`/app/static/pdfjs` 存在。
- 回滚命令：

```bash
ssh 192.168.0.8 'docker tag paddleocr-ui:1.5.8 paddleocr-ui:latest && cd /opt/webapp/PaddleOCR-ui/docker && docker compose up -d --force-recreate paddleocr-ui'
```

## Task 2：PP-OCRv6 全局启用勾选（1.5.10）

- 已完成实现、两轮 scoped 审查、真实 Chrome 14 断言与 08 发布；容器 73 项通过、4 个源码位置检查跳过，capabilities=true。
- 生产热任务 13103 完成；关闭开关后新 v6 提交 409、历史结果可读，随后恢复启用。详见 `docs/superpowers/2026-12-13-VL-v6启用开关验证记录.md`。

## Task 3：真实接管与 v6 自启关闭（1.5.11）

### 两阶段切换

- Aster 修复控制器健康契约：包 `2026.12.13-1-health-status-split` 将公开 `/health` 与鉴权 `/status` 分离，40 项 gate 单测 + 21 项脚本测试通过；此前 `/health` 缺敏感字段导致 prepare 被拒绝的问题已解决。
- `prepare.sh` 成功：5562 部署 0.4.0，owner 三字段正确，DRY_RUN 探针返回 503 `write_unavailable`。
- 完成 v6 与 vlm-server 容器重建：v6 仅 `127.0.0.1:5561`、restart=no；vlm-server 仅 `127.0.0.1:8118`；`paddle-vl18` 已仅 `127.0.0.1:7862`。
- 创建 takeover.ok 并启用真实控制器后，`activate.sh` 成功：`dry_run=false,takeover=true,write_operations_available=true,owner_verified=true`。

### 真实引擎与分层验收

- v6：冷请求 4.97s、热请求 0.46s，均 `errorCode=0`；完成后约 6.02s stop + GPU 校验 + release。
- VL：冷请求 72.53s、热请求 0.76s，均 `errorCode=0`；完成后约 6.52s 停止两容器 + GPU 校验 + release。
- 双引擎同时 loaded 时仅一个域租约；v6 先结束约 6.02s 停止，VL 仍 loaded/serving 且租约保留；VL 结束后约 6.52s 才 release。
- 08 UI 任务 `13104`（ppocrv6）5.44s 完成，`13105`（vl16）58.86s 完成；测试任务均已硬删除。
- 最终 5562 为 0.4.0 纯转发 + ensure/touch，VL/v6 unloaded、lease=null、GPU used 983MiB（MinerU），watchdog active 且 `controller status OK`。

### 回滚与边界

- 保留 Aster 0.3.2 代码/env/unit、切换前控制器 env、旧 v6/VL 容器与备份；未执行回滚，真实接管持续有效。
- 未执行整台服务器 reboot；以 Docker RestartPolicy、实际 stop/start、端口和健康证据证明不自动常驻，不冒充重启验证。
- 外部证据已回写 `/opt/vLLM/ImageHub/docs/PaddleOCR-UI接入要求-2026-12-11.md` §19.10。

## 最终审查集中修复波（1.5.12）

### watchdog 失败阈值 off-by-one

- 先调整测试为 `(DEFAULT_FAILURE_THRESHOLD - 1) * DEFAULT_INTERVAL_S > 60`：在阈值仍为 13 时红灯，`AssertionError: 60 not greater than 60`，证明 13 次检查只有 12 个 5 秒间隔。
- 新增回归测试锁定 `consecutive_control_plane_checks(attempts=13)` 只 sleep 12 次、总窗口 60 秒。
- 默认阈值改为 **14 次检查 = 13 × 5 = 65 秒**；只改阈值，stop 语义、recovery lock、DRY_RUN 只记录与 stop 前 `owner_verified=true` 门禁不变。env example、旧设计文档、本验证文档与 CHANGELOG 同步。
- 71 生产 `controller.env` 已同步为 **14** 并重启 controller/watchdog；控制器 **346/346**，`owner_verified=true`、`startup_pending=false`、lease=null、GPU used 983MiB，watchdog `controller status OK`。
- 71 回滚备份：`/opt/paddleocr-controller-backup-1.5.11` 与 `/etc/paddleocr/controller.env.pre-1.5.12`，未执行回滚。

### 08 最终发布

- `GET /api/version` → `1.5.12 / PaddleOCR-VL-1.8-0.9B`；`GET /health` → ok，Docker health 等待至 healthy。
- 生产容器后端 **73 通过、4 个源码位置检查按设计跳过**，`/app/.env.example` 存在，capabilities 仍为 true。
- 08 回滚镜像：`paddleocr-ui:1.5.11`；回滚命令：

```bash
ssh 192.168.0.8 'docker tag paddleocr-ui:1.5.11 paddleocr-ui:latest && cd /opt/webapp/PaddleOCR-ui/docker && docker compose up -d --force-recreate paddleocr-ui'
```

### Docker 构建上下文

- `.dockerignore` 增加 `.env`，真实 `.env` 不再进入构建上下文；`.env.example` 不排除并继续由 Dockerfile COPY，测试改为同时断言“排除 `.env`、不排除 `.env.example`”。

### 文档契约

- 旧域控制器设计文档 §9 `/health` 与 `/status` 契约同步为当前脱敏实现：公开 `/health` 仅 controller/version + state/startup_pending/lease_held/engines/inflight/gpu；敏感字段仅鉴权 `/status`。
- 外部接入文档 §19.10 末尾过期“当前状态”改为 0.4.0 真实接管；NOTICE 末尾“真实接管未开启”标注为 1.5.9 历史状态并说明 1.5.11 已完成接管。

### 测试（本地绿）

- 控制器 **346/346**、后端 **72 passed + 1 skipped（46 subtests）**、前端 **113/113**；`npm run build` 成功（仅既有 chunk 体积告警）。

### 最终审查结论

- 最终全计划审查发现 1 个 Important（watchdog 阈值实际约 60 秒）及若干文档/构建上下文问题；集中修复后 scoped 复审 **SPEC ✅ / QUALITY Approved**，无未决 Critical/Important。
- 其余 deferred Minor 作为已说明限制记录：stop retry 清理、ensure 等 release 的 wait_s、startup backoff 入口、owner_mismatch 显式 lease lost、tick/timer 重建、初值/dead code、warmup 清理、health inflight 滞后、watchdog 不可读不动作与显式 env 阈值覆盖。后续补丁可继续处理，不在本计划隐藏。
