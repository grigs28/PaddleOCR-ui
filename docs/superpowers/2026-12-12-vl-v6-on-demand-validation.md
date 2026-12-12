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

待实施。不得用域级 stop_all 冒充引擎级回收；必须覆盖 VL 活跃/v6 回收与反向、stop/ensure 竞争和 GPU busy 重试。

## Task 2：PP-OCRv6 全局启用勾选（1.5.10）

待实施。勾选只开放新任务，默认关闭，不直接加载或停止模型，不中断在途。

## Task 3：真实接管与 v6 自启关闭（1.5.11）

待 Aster 生产切换证据和我方 Task 1/2 完成；当前未执行。
