# 更新日志

本文件记录 PaddleOCR Web UI 的版本变更。
格式遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)。
**版本号规则：UI 顶栏版本号自动读取本文件中最新一个 `## [x.y.z]` 条目。**

## [1.8.7] - 2026-12-21

### 变更
- 左侧“任务队列”提升为跨页签/新建解析常驻栏：文件管理、API 说明、管理后台以及新建解析页均保留左栏（可折叠/展开），右侧内容区按页签或 `parseOpen` 切换。
- `<TaskWorkspace>` 仅负责右侧工作区内容（新建解析时显示 `UploadArea`，否则显示原文件/识别结果两栏）；WebSocket 挂到常驻 `QueuePane`，切换页签不断连；新建解析/返回任务队列/提交成功选中任务逻辑保持不变。
- 同步更新共享布局样式与响应式断点，左栏在窄屏下也保持可见。

### 测试
- 前端 `node --test tests/*.test.js`：**198 项通过**（新增/更新左栏常驻与标题行动作测试）。

## [1.8.6] - 2026-12-21

### 变更
- 任务队列标题行新增四个图标按钮：**文件管理**（切换到文件管理页签）、**打包下载**（打包下载勾选任务）、**删除选择**（批量删除勾选任务）、**清空**（管理员清空所有任务/普通用户清空自己任务），复用现有下载/删除/清空接口与确认弹框；无勾选或队列为空时对应按钮禁用。
- 队列勾选状态提升到 task store（`queueSelectedIds`），删除/清空/刷新任务后自动裁剪失效选择；原任务队列工具栏内的临时批量下载下拉移除以避免重复入口。

### 测试
- 前端 `node --test tests/*.test.js`：**197 项通过**（新增任务队列标题行动作/选择状态测试）。

## [1.8.5] - 2026-12-21

### 变更
- PaddleOCR 控制器升级 **0.4.2**：新增 GPU 热退租（`PADDLEOCR_CTRL_WARM_RELEASE`，默认关闭，与 Aster `IMAGEHUB_GPU_WARM_RELEASE` 同窗口启用）：整卡 VL/v6 空闲满 `IDLE_GRACE_S` 后只调用中心 `/api/cluster/lease/release`，不停容器、不卸载模型、不查询显存；本地保留 warm 账本并停止续租，release 失败恢复原租约退避重试；工作中的卡（active/proxy/placement/ensure/loading/adopting/有租约）永不热退租。
- 同域新租约精确复用：placement/adopt 与 ensure 仅在 `domain=PADDLEOCR + group_id + GPU 集合`完全一致且容器 running/健康时复用 warm 容器（跳过 CardCleaner、不重启不重载），用新 `lease_id/epoch` 重绑；不匹配或不健康时 PA 自己停止旧 warm 容器、确认显存后冷加载；支持单引擎 ready 时的共卡第二引擎并发加载。
- 多卡 `/release` 支持 scoped 按 GPU 清理：`POST /release {"force": false, "gpus": [0]}` 只停目标 GPU 上 warm 空闲容器并核验目标 GPU 显存 ≤1024MiB 后返回 `200 {"status":"completed","scoped":true,"gpus":[...]}`；无 `gpus` 旧调用兼容停全部 warm（存在工作卡返回 409 busy 不清理）；busy/in-progress 返回 `409 busy/active` 或 `release_conflict/release_in_progress`，清理/显存失败返回 `503 release_failed/cleanup_failed`；不调用中心 lease release，不误伤在途任务与非目标 GPU；`/health` 增加无敏感信息的 `release_scoped` 能力字段（仅多卡 true，legacy false）。
- 热退租自愈与回滚：tick 批量快照校验 warm 容器与健康 URL（5s 间隔、并发/超时、两次失败才判定），发现外部 stop/kill 清除 stale warm/ready 后冷加载；warm 卡收到 `yield_leases`、关闭 warm 开关或配置移除允许卡时停容器/核验显存并清 warm；startup 不保留虚假 warm，shutdown 停止 warm 容器。
- 同步更新控制器测试与 1.8.5 变更记录；未修改 Aster 源码、MinerU 控制器或 WebUI 业务逻辑。

### 测试
- 控制器 `python -m unittest discover -s controller/tests -t . -q`：**708 项通过**（原有 659 项全部通过 + 新增热退租/scoped release 测试）。
- 独立审查三轮：修复 scoped 显存核验重试竞态、校验顺序、warm cleanup TOCTOU/异常、ensure 冷回退加载、tick 探测开销、co-location 双引擎复用、legacy `/health` 能力声明等后通过。
- 已 push `feature/preview-performance`，未合并 master。

## [1.8.4] - 2026-12-19

### 变更
- WebUI MinerU 接入 Aster 50 中心入口 `https://192.168.0.50:8443/ocr/mineru`：新增 `MINERU_API_KEY`（仅 HTTPS 且 origin 命中 `OCR_API_ALLOWED_ORIGINS` 时附带 `X-Api-Key`，所有请求禁重定向，错误/日志密钥脱敏）；`/api/queue/status` 返回非 200（50 为 404 `unknown_ocr_route`）或缺少明确队列状态时不再调用 `/api/queue/start`；兼容中心全局对象 ID（`object_ids` 优先、`task_ids` 回退）轮询 `/api/task/{id}`，ZIP 下载优先 `zip_ids` → `/api/download_zip?object_id=<zip_id>`（同源 `zip_urls` / 旧 `task_id` 兼容）。
- MinerU 下载加固：流式写同父目录临时文件并始终清理；校验 ZIP 非空、完整性与成员路径（含反斜杠/目录穿越）后安全解压；管理面板 MinerU 连接测试改走 `{url}/health` 并采用相同认证/禁重定向/脱敏规则。
- API 任务保留配置：新增 `API_TASK_RETENTION_SECONDS`（默认 `30` 秒保持旧行为；`0` = 不自动清理原文件、结果目录与 DB 记录，不暴露到管理面板/API）；覆盖 VL 主路径、VL PDF→DWG、Office/PDF 直转、MinerU 与 PP-OCRv6 引擎完成路径的 `priority=1` 任务，不误伤 `priority=0/2`；08 配置为 `0`，Web 上传与 API 提交两条 `engine=mineru` 路径的原文件和结果均在 08 长期可见。
- 08 部署：`MINERU_SERVICE_URL` 改为 `https://192.168.0.50:8443/ocr/mineru`，写入专用 `MINERU_API_KEY`（不提交/不打印）与 `API_TASK_RETENTION_SECONDS=0`；真实 50 MinerU 上传→全局对象轮询→zip 对象下载→安全解压已验证。

### 测试
- 后端 `python -m unittest discover -s backend/tests -q`：**139 项通过**（1 项跳过；新增 `backend/tests/test_mineru_50.py` 33 项，覆盖配置/认证白名单/禁重定向/queue 404/全局对象 ID/ZIP 流式安全解压/管理面板连接测试/全路径 API 任务 retention）。
- 独立审查通过（首轮发现 `_process_engine_task` 与 PDF→DWG 完成路径遗漏清理已修复并复审通过）；真实 50 联测产出 1 页完整结果与全部产物文件。
- 未修改 Aster 源码或依赖版本；已 push `feature/preview-performance`，未合并 master。

## [1.8.3] - 2026-12-19

### 变更
- 控制器升级 **0.4.1**：实现 Aster 0.40.24 `yield_leases` 消费（`/api/cluster/lease/heartbeat` 响应的顶层 `yield_leases` 列表）：匹配 server_id/domain/group_id/gpus/lease_id/epoch 后让本卡进入让路状态，停止新任务/新 adopt（adopt 前返回严格 `not_admitted`、不调用中心 adopt），不打断已有在途/已接单排队，心跳 vl/v6 两行 `available=false` 且 `loaded/active/queue/oldest_wait_s` 真实；vl/v6 引用全部归零后沿用整卡 15 秒空闲→停 v6/逆序停 VL→显存≤1024MiB→整组 release，失败保留租约指数退避重试；释放前保持不可用，收到空/不含本组 yield 且本地空闲后恢复；缺失字段保持状态并清陈旧错误、非 list/超长字段/超量条目保守不崩、FrontProxy 预约与 direct 请求绑定避免新请求落到让路卡、yield 前 preserved ensure 在租约丢失/加载失败时正确清理不阻塞回收。
- 部署收口：按 Aster 0.40.24 §16 恢复 70/71 Agent 备份与 `AUTO_UPDATE=1`、验证官方签名清单 `0.40.24`（`proxy_ports` 含 5562、Agent 0.7.4、`/agent/proxy/5562/health` 200）；节点 BFF 改用正式 `IMAGEHUB_NODE_OBSERVE_SKIP_DOMAINS=PADDLEOCR`（替换临时空 URL drop-in），中心 PA 心跳完全由 PA 控制器提供。
- 控制器测试 **659 项通过**（新增 yield_leases 全场景与复审回归）。

## [1.8.2] - 2026-12-19

### 变更
- PaddleOCR 控制器升级 **0.4.0**，接入 Aster 0.40.21 PA 中心 placement/adopt 契约：PA 一张卡对应一份域级 GPU 组租约（`group_id = grp-` + `sha256(["PADDLEOCR", sorted(gpus)])[:40]`），VL/v6 共卡共享同一 `lease_id/epoch`；新增 `/api/cluster/lease/adopt` 客户端（严格 9 字段请求、canonical `lease_shape` 校验、not_admitted/普通错误语义、adopt 失败绝不回退 acquire）与模型级心跳（每 5s 上报 `models[]`，同卡 vl/v6 同 `group_id`、`placement_adopt=1/center_placement=1/available/loaded/actual_gpus` 等）。
- 新增本机 5562 PA 入口 `controller/pa_ingress.py`（`PADDLEOCR_CTRL_INGRESS_LISTEN`，70/71 替代旧 Aster gateway）：解析 `X-Aster-Placement-*` 头 → adopt → 指定 GPU 组加载/排队 → 流式转发 VL `/layout-parsing` 与 v6 `/ocr`；保留 `/health` 兼容字段；非 placement 直连兼容现有 ensure/touch；严格路径/Host/回环 upstream/去逐跳头/禁重定向；错误脱敏且不泄漏令牌。
- **整卡 VL/v6 生命周期**：`idle_grace_s` 上限放开到 300 秒（70/71 配 15 秒）；一张卡 VL/v6 均空闲满 15 秒 → 先停该卡全部容器（v6 再 VL 逆序）→ Agent 确认 `gpu_used_mb <= 1024` → 整组 release；任一阶段失败保留租约并指数退避持续重试直到最终退租（残余租约队列覆盖 adopt/清卡/orphan/error/stopping 等，404/409/410/Conflict 视为已释放）；其它卡不受影响；不依赖全局 waiters。
- 独立审查与自动安全审查修复：残余租约永久 error 泄漏、placement reservation 唯一 key/重复计数、idle stop 取消状态恢复、stopping/releasing 预拒绝与慢 adopt RTT 保护、ensure 停止中等待重取、placement_active 与 direct ensure 容量、`lease_shape` 严格类型、非 2xx 状态分类、`/health` 异常结构、心跳绝对节拍、IPv6 校验等。
- 08 WebUI 支持 Aster API Key：新增 `OCR_API_KEY` 与不可在线编辑的 `OCR_API_ALLOWED_ORIGINS`（默认 `https://192.168.0.50:8443`），仅 HTTPS 且 origin 命中白名单才附带 `X-Api-Key`，PA 请求/健康检查/管理面板测试连接统一处理并禁重定向；`.env` 可将 `OCR_SERVICE_URL`/`PPOCRV6_SERVICE_URL` 指向 `https://192.168.0.50:8443/paddleocr`。
- 71 切换为与 70 相同的多卡控制器模式（`PADDLEOCR_CTRL_MULTICARD=1`、cards.json、停用 legacy watchdog/Aster gateway、15 秒整卡空闲）；部署与验证记录见 `docs/superpowers/2026-12-19-PaddleOCR-PA接入50验证记录.md`；Aster 侧配合事项（Agent 签名清单 5562、节点 BFF PA 心跳 `models[]` 覆盖、API Key、nginx/64MiB/900s 限制）见外部文档《PaddleOCR 接入 Aster 0.40.21：节点侧改造与 Aster 侧待配合事项》。

### 测试
- 控制器 `python -m unittest discover -s controller/tests -t .`：**638 项通过**（新增 PA adopt/heartbeat/ingress/整卡 15 秒生命周期与多轮审查回归）。
- 后端 `python -m unittest discover -s backend/tests -q`：**105 项通过**（1 项跳过；新增 WebUI API Key/白名单/重定向安全测试 25 项与 50 网关健康响应兼容测试）。
- 未修改 Aster 源码、UI 业务逻辑或依赖版本；已 push `feature/preview-performance`，未合并 master。

## [1.8.1] - 2026-12-17

### 变更
- 租约后清卡（控制器 0.3.1）：多卡模式（70）与 legacy 单卡模式（71）在拿到租约后、启动任何模型容器前，通过 `CardCleaner` 先读取目标物理 GPU 已用显存；超过 `gpu_free_mb_threshold`（默认 1024 MiB）时调用本机受控清卡接口（70 为 ImageHub `POST https://127.0.0.1:5569/api/internal/image/release`，`X-Node-Token` 来自 0600 token 文件，CA 以安全方式一次加载）清空分配的 GPU，并轮询至显存达标后才加载模型；清卡失败/超时/取消/期间租约过期则不启动容器并释放刚拿到的租约（404/409 视为已释放；真实释放失败 fail-closed 保留租约并进入 error/degraded）。
- 清卡配置：新增 `PADDLEOCR_CTRL_CARD_CLEANUP_URL`、`CARD_CLEANUP_TOKEN_FILE`、`CARD_CLEANUP_CA_FILE`、`CARD_CLEANUP_TIMEOUT_S`、`CARD_CLEANUP_WAIT_S`；未配置 URL 时 GPU 空闲可继续、被占用按 `card_occupied_no_cleaner` 拒绝加载（fail-closed），并忽略遗留的 CA/数值环境变量。
- 安全与状态机加固：清卡预算与 HTTP 超时锚定租约剩余 TTL，开始在清卡前/后与容器启动前复核租约有效期；清卡/获取失败采用指数退避；同卡已持有租约时 VL/v6 共卡加载不重复清卡；多卡 error 卡使整体 `degraded`，新领租约要求两槽均 stopped 无残留，注入 http client 禁重定向，CA 安全读取禁符号链接/可写权限，错误码与 token 脱敏；legacy 修复关闭/取消期间存活 ensure 重启 acquire、无 waiter 迟到租约清卡/adopt、fatal 状态被覆盖等问题。
- 70 验证：恢复默认释放阈值 `1024` 与 VL vLLM `gpu-memory-utilization: 0.4`（移除 16384/0.35 绕行）；预热 ImageHub qwen 占用 GPU0/1 后，控制器租到卡自动调用 ImageHub release 清卡（GPU0 17011→493 MiB）并加载 v6（4.35s）、VL（60.94s，0.4 可用）；VL+v6 共卡仅一条租约且不重复清卡；5562 网关真实 `/ocr` 与 `/layout-parsing` 推理均 200；空闲后停止容器并退租，最终 idle/leases 空/GPU 恢复空闲。71 legacy 同步接入清卡并完成测试/审查/部署验证。

### 测试
- 控制器 `python -m unittest discover -s controller/tests -t .`：**542 项通过**（legacy + 多卡，含清卡 14+5 项与 legacy 清卡/关闭/迟到租约等回归）。
- 本轮仅改控制器与文档/版本常量，未修改 Aster 源码、UI 业务逻辑、后端 API 或依赖；已 push `feature/preview-performance`，未合并 master。

## [1.8.0] - 2026-12-17

### 变更
- 独立 PaddleOCR 域控制器升级到 **0.3.0**，新增多卡按需模式（`PADDLEOCR_CTRL_MULTICARD=1`）：70 使用多卡，71 保持既有 legacy 单卡路径不变；UI 镜像、数据库与 compose 均不包含 `/app/controller`。
- 中心配置拉取：新增 `controller/center_config.py`，通过 `GET /api/cluster/config`（`X-Agent-Token`、HTTPS、禁重定向、3 秒超时、响应上限 256KB）解析本服务器 `server_id`、`revision` 与 `domains.PADDLEOCR` 的 `models.vl/v6.gpus` 或域级 `gpus`；兼容字符串/整数 `epoch`（修复字符串 epoch 被误判非法），仅保留非负整数、去重且存在于 `cards.json` 的卡；拉取失败/401/非法配置保留上次成功配置并记录 `last_error`。
- 每卡独立单卡租约：`group_id=paddleocr-gpu-<gpu>`，`gpus:[gpu]`、`workers:1`；每卡最多 1 个 VL + 1 个 v6，允许 VL/v6 共卡且共用同一条卡租约；并发请求按中心允许卡升序逐张申请新卡（每实例容量默认 1）；只有该卡实例全部停止且 GPU 已用显存 `<= gpu_free_mb_threshold` 才释放该卡租约，单卡空闲可单独退租、不影响其他卡；某卡租约丢失或停止失败只影响该卡并退避重试。
- 本地前端代理 `FrontProxy`：在 `cards.json` 的 `front.vl` / `front.v6` 回环监听上按引擎选择已加载且未满容量实例（最少 active 优先），流式转发 `method/path/query/headers/body` 到实例 `upstream`，转发期间计数 active、结束后更新活动时间；无可用实例最多等待 5 秒后返回 503 `engine_not_loaded`；路径/SSRF/逐跳头与容量预约口径已加固（代理只消费 ensure 未使用的预约，容量按预约与转发阶段取最大值）。
- `cards.json`（0600、大小上限 64KB、`O_NOFOLLOW`）完整驱动 front 监听、每卡容器名、健康检查 URL 与 upstream；多卡写闸门除 `ENABLED=1/DRY_RUN=0/TAKEOVER=1` 与控制 token 文件外还要求 `takeover.ok` 存在；容器后端可配 `agent`（默认）或 `docker`（Agent manifest 不含每卡容器名时使用），GPU 查询仍走 Agent；70 部署验证见 `docs/superpowers/2026-12-17-PaddleOCR多卡70验证记录.md`。
- 70 验证通过：中心 `server_id=srv-70`、`revision=21`、`PADDLEOCR` 允许 `gpus=[0,1]`；控制器 systemd active、6 个按卡容器 `RestartPolicy=no`；5562 网关 controller 模式（ensure/touch 指向 `127.0.0.1:7870`，推理转发到前端 `7862/5561`）真实完成 v6 only、VL only、VL+v6 共卡、双卡并发 VL、单卡单独退租与网关并发验证，最终回到 idle、租约清空、GPU 恢复基线；未修改 Aster 源码，71 legacy 保持现状。
- 已完成 Task 1/2/3 独立审查与自动安全审查修复（Path 导入、中心配置异常降级与总超时、cards 0600/O_NOFOLLOW/大小校验、代理槽位代次同步释放、takeover.ok 写闸门、URL 白名单、代理路径/SSRF、容量重复计数、代理预约消费、租约丢失取消保护等）。

### 测试
- 控制器 `python -m unittest discover -s controller/tests -t .`：**476 项通过**（legacy 346 + 多卡 130，含基础配置/中心拉取、MultiCardService、前端代理与入口接线）；提交链 `b992cd1..0846347`（Task 1/2/3 及多轮审查修复）。
- 70 真实联调证据、部署路径、配置阈值（`PADDLEOCR_CTRL_GPU_FREE_MB_THRESHOLD=16384`、VL vLLM `gpu-memory-utilization: 0.35`）与已知限制详见验证记录文档。
- 本版本仅改控制器与文档/版本常量，未修改 UI 业务逻辑、后端 API 或依赖版本；已 push 到 `feature/preview-performance`，控制器 0.3.0 与 5562 网关已部署 70，未部署 08、未合并 master。

## [1.7.4] - 2026-12-13

### 变更
- 失败文件可直接重试：提交范围改为 `pending + error`，按钮计数与提交进度使用可提交集合；`startUpload()` 开始时复位失败项并重新 POST。部分失败后无需移除重选，再次点击“开始解析”即可只重试失败文件。
- `uploadStore.startUpload()` 用 `try/finally` 包裹提交全过程，任何异常都会复位 `uploading`，提交按钮不再可能永久 loading；入口增加 `uploading` 防并发守卫；`UploadArea.handleSubmit` 捕获异常并用 `ElMessage.error` 提示（可选链兜底）。
- 上传响应只有在 `task_id` 不为 `null/undefined`（数字 0 合法）时才计入成功并进入任务队列；缺少 `task_id` 的文件按失败处理，保留在解析页并显示“提交失败：服务端未返回任务 ID”。成功文件先移出列表再入队，入队异常不会残留不可移除的 done 项。
- 失败文件错误文案允许换行并放宽到 220px，触屏也能看到完整原因。
- 清理 `style.css` 中已无任何引用的 `.ocr-upload-block` 死规则（含 1180px、820px 两个媒体查询内的定义）；左栏保持纯任务队列。
- 未修改 OCR 逻辑、后端、API、权限、上传规则、参数语义与依赖版本。

### 测试
- 前端 `node --test tests/*.test.js`：192 项通过（新增 6 项 store/组件契约并扩展 2 项：失败重试、并发守卫、`task_id=0`、缺 `task_id`、错误文案换行、入队异常复位）。
- 后端 `python -m unittest discover -s backend/tests -v`：78 项通过（1 项跳过）。
- 生产构建 `npm run build` 成功。
- 真实 Chrome（Playwright + 生产构建 dist + mock API）：深色首次/浅色持久化、左栏纯队列、整页解析、桌面两栏与 760px 单列、选择与拖拽文件、右侧参数、全部成功回队列选中首个、部分失败/全部失败留在页面、部分失败后重试成功回队列选中、缺少 `task_id` 留在页面、主题切换、文字提亮 computed color、无横向滚动、无意外控制台错误，共 87 项断言通过；截图为本地临时验证产物，不入库。
- 本任务未 push、未部署 08、未合并 master。

## [1.7.3] - 2026-12-13

### 变更
- `uploadStore.startUpload()` 返回 `{ submitted, failed }`：`submitted` 为本次成功创建的任务 ID（按待提交文件顺序），`failed` 为失败文件的 `id`；混合 DWG/PDF 仍提示错误并返回 `{ submitted: [], failed: [] }`。
- 整页解析提交完成后 `UploadArea` emit `submitted`；全部成功时关闭解析页、回到任务队列并选中本次首个任务。
- 部分失败或全部失败时留在解析页：失败文件保留并显示错误，成功文件从列表移除，已成功任务照常进入队列。
- `TaskWorkspace` 接入 `onParseSubmitted`；未修改 OCR API、任务模型、权限、上传规则、参数语义与中右栏联动。

### 测试
- 前端 `node --test tests/*.test.js`：186 项通过（新增 6 项 `parseSubmit` 契约：部分失败结果与文件保留、全部失败、全部成功顺序、混合 DWG/PDF、`UploadArea` emit、`onParseSubmitted` 全成功守卫）。
- 生产构建成功。
- 真实 Chrome（Playwright + mock API）1440×900：全成功回队列并选中 `a.txt`、队列 3 项；部分失败留在解析页且仅 `b.txt` 显示错误；全部失败留在解析页且 3 个文件均显示错误；三条路径均无未捕获异常。截图为本地临时验证产物，不入库。
- 本任务未 push、未部署 08、未合并 master。

## [1.7.2] - 2026-12-13

### 变更
- 顶栏品牌名右侧新增主按钮“＋ 新建解析”，所有登录用户可用；点击先把页签切到“上传任务”，再打开整页解析视图。
- upload store 新增 `parseOpen`、`openParse()`、`closeParse()`；`TaskWorkspace` 在 `parseOpen` 为真时整页渲染 `UploadArea`，否则渲染原三栏工作台，不新增路由，WebSocket 连接与已选任务状态保持。
- 左侧任务栏移除上传区，标题与折叠标签改为“任务队列”，队列占满左栏；上传与参数设置只出现在整页解析视图。
- 解析页只接 `@close` 返回任务队列；`submitted` 事件与提交结果接线留到 Task 4，本版本不引入未使用处理器。
- 顶栏在 `max-width: 900px` 收紧间距并禁止页签/用户名换行，避免新增按钮在窄屏把文字挤成多行。
- 引擎能力加载加守卫：成功加载后再次打开解析页不重复请求；请求失败不改写 `ppocrv6Enabled`、不重置已选引擎，且下次打开会重试，避免弱网下静默丢失 `ppocrv6` 选择。
- 未修改 OCR API、任务模型、权限、上传规则与 `style.css`。

### 测试
- 前端 `node --test tests/*.test.js`：180 项通过（新增 9 项 `parseEntry` 契约：store 状态切换、能力加载守卫与失败不重置引擎、左栏 queue-only、`parseOpen` 整页分支仅接 `close`、顶栏按钮位置与先切页签后打开、窄屏顶栏不换行）。
- 生产构建成功。
- 真实 Chrome（Playwright + mock API）1440×900 与 760×1000：左栏无上传框/文件输入、标题为“任务队列”；打开解析页后工作台卸载并可整页渲染；返回后选中任务与 `demo.png` 保持；两种宽度均无横向滚动、无未捕获异常。截图为本地临时验证产物，不入库。
- 本任务未 push、未部署 08、未合并 master。

## [1.7.1] - 2026-12-13

### 变更
- `UploadArea.vue` 重构为整页解析视图：根布局 `.ocr-parse-page`，顶部“返回任务队列”与标题；桌面左列 `.ocr-parse-main`（介绍、拖拽区、混合格式错误、已选文件列表），右列 `.ocr-parse-settings`（文件摘要与“选择文件”、引擎、PP-OCRv6、高精度、强制 OCR、合并/单页 PDF、导出格式、开始解析）。
- 桌面两栏宽度为 `minmax(0, 1fr) 360px`，右列提交区 sticky；窄屏 `max-width: 1000px` 降为单列，设置面板落在上传区下方，无横向滚动。
- 右侧“选择文件”复用 `el-upload` 的同一个 file input，与左侧拖拽区共用 upload store，不新增第二套文件数组；打开选择器前复位 `input.value`，移除文件后可重新选择同一文件。
- 提交按钮的进度只统计本次提交的 pending 文件；新文件加入后自动滚动到文件列表末尾。
- 新增 `close` 事件“返回任务队列”；`submitted` 事件与提交结果接线留到后续任务，本版本不引入占位 payload。
- 合并/单页 PDF 始终显示，无 CAD 文件或选中 DWG 时禁用；文件校验、PP-OCRv6 权限、参数语义与提交逻辑保持不变，提交暂时仍直接调用 `uploadStore.startUpload()`。

### 测试
- 前端 `node --test tests/*.test.js`：171 项通过（新增 9 项解析页契约：两栏类名、右列参数、同一 file input、选择前复位 `input.value`、旧折叠结构移除、1000px 单列、主题 token）。
- 生产构建成功。
- 真实 Chrome（Playwright + 临时预览入口）1440×900：两栏 `940px 360px`、右列提交 sticky；深色标题/主文字 `rgb(255, 255, 255)`、次要文字 `rgb(207, 217, 232)`，浅色 `rgb(22, 40, 63)` / `rgb(93, 107, 126)` 不变。760×1000：单列 736px，设置面板在上传区下方；桌面与窄屏均无横向滚动、无页面异常。
- 本任务未 push、未部署 08、未合并 master。

## [1.7.0] - 2026-12-13

### 变更
- 深色主题文字整体提亮：`--ocr-text` 由 `#e6edf7` 改为 `#ffffff`，`--ocr-muted` 由 `#93a4bd` 改为 `#cfd9e8`，`--ocr-muted-weak` 由 `#7a8ba5` 改为 `#b6c4d8`；主/次/弱三级仍可区分，状态色（成功/危险/警告）与 Element Plus 映射不变。
- 浅色主题三个文字 token 保持 `#16283f`、`#5d6b7e`、`#9aa7b4`，与 1.6.6 一致。

### 测试
- 前端 `node --test tests/*.test.js`：162 项通过（新增 1 项深色文字提亮契约：深浅两套文字 token 取值、状态色未被刷白）。
- 生产构建成功。
- 真实 Chrome（Playwright + mock API）抽查：深色任务名 `rgb(255, 255, 255)`、文件大小/耗时 `rgb(207, 217, 232)`、禁用态提示 `rgb(182, 196, 216)`；浅色分别为 `rgb(22, 40, 63)`、`rgb(93, 107, 126)`、`rgb(154, 167, 180)`，无页面异常。截图为本地临时验证产物，不入库。
- 本任务未 push、未部署 08、未合并 master。

## [1.6.6] - 2026-12-13

### 修复
- 深色 Tooltip 反相：Element Plus `.el-popper.is-dark` 在深色主题下原本用浅色 `text-color-primary` 作背景、深色 `bg-color` 作文字；现覆盖为 `var(--ocr-panel-sub)` 面板、`var(--ocr-border)` 边框和 `--ocr-text` 文字，箭头同步，浅色保持默认。
- 顶部主导航实际使用刀隶体：`MainView.vue` 的 `el-tabs` 增加 `app-nav` class，`.app-nav .el-tabs__item` 使用 `--ocr-font-display` 且 `font-weight: 400`，与品牌名范围一致。
- 深色 plain 主按钮对比度：仅在 hover/active 时文字改为 `--ocr-on-accent`，避免白字落在亮青绿上；`:focus` 不改变背景，保留默认主色文字与 focus-visible 焦点环，修复键盘聚焦时约 1.8:1 的低对比度。
- 浅色 PDF 渲染徽章接近白纸：`.pdf-rendering` 改用 `--ocr-panel` 背景、`--ocr-text` 文字和 `--ocr-border` 1px 边框；页错误遮罩仍用 `--ocr-backdrop`。
- 字体注入脚本源缺失时删除旧目标字体，确保品牌名真正回退系统字体；退出改为 `process.exitCode = 0`，不再提前终止模块。
- 字体脚本支持 `PADDLEOCR_UI_FONT_DIR` 覆盖目标目录，测试使用临时目录，不再写真实 `frontend/public/fonts`。
- 全局补齐 `prefers-reduced-motion: reduce`，主题切换与状态过渡不再执行长动画。
- 深色选中态：`el-radio-button` 选中文字与 `el-checkbox` 勾选标记改用 `--ocr-on-accent`（根变量 + 组件作用域覆盖），消除白字/白图标落在亮青绿上约 1.86:1 的对比度问题。
- 深色 `--el-fill-color-blank` 映射到 `--ocr-panel`，Element Plus 表格/输入框底色由 `#141414` 收回墨蓝 `#131c2e`。
- 删除 `style.css` 中已无引用的 `--primary-color` / `--bg-color` 死 token。

### 变更
- `frontend/package.json` 声明 Node `>=20.12`（测试使用 `Dirent.parentPath`）。

### 测试
- 前端 `node --test tests/*.test.js`：161 项通过（新增/更新深色 Tooltip token、plain 按钮 hover/active 与 :focus 边界、radio/checkbox 选中态、fill-color-blank 与死 token、主导航字体、PDF 徽章、字体脚本清理与临时目录、减弱动效契约）。
- 后端 `python -m unittest discover -s backend/tests -v`：78 项通过、1 skip。
- 生产构建成功；真实 Chrome（Playwright + mock API）双主题矩阵 149 项断言全部通过，23 张截图，无意外控制台错误；覆盖旋转页 fixture、Markdown 剪贴板、首帧根标志采样、更新日志错误分支与空日志分支。发布前修复波 focused 复查 7 项断言（checkbox 勾选色、radio 选中色/底色、表格与输入框背景）全部通过，3 张截图。
- 未修改 OCR 逻辑、store、API、后端任务行为或依赖版本；已 push 到 `feature/preview-performance` 并部署 08，未合并 master。

## [1.6.5] - 2026-12-13

### 变更
- 品牌名与顶部导航使用阿里妈妈刀隶体（Alimama DaoLiTi）：新增构建期脚本 `frontend/scripts/copy-theme-font.mjs`，在 `predev` / `prebuild` 于 PDF.js 资源同步之后，把受控目录中的 `AlimamaDaoLiTi-Regular.woff2` 注入 `frontend/public/fonts/`。
- 字体源路径由 `PADDLEOCR_UI_FONT` 覆盖，默认 `/opt/webapp/ai_ops/static/css/AlimamaDaoLiTi-Regular.woff2`；源不存在时打印警告并以 0 退出，构建继续且品牌名回退系统字体。
- `.gitignore` 新增 `frontend/public/fonts/`；字体二进制不入库。`--ocr-font-display` 仍只作用于品牌名与顶部导航，正文、表格、表单排版不变。

### 测试
- 新增前端 `themeFont.test.js`（6 项契约：脚本环境变量/默认源/目标路径、predev/prebuild 顺序、gitignore、缺失源 fail-open、存在源按字节复制、品牌类 token 且未扩散）；前端全部测试通过，生产构建成功，`dist/fonts/AlimamaDaoLiTi-Regular.woff2` 与源 sha256 一致。

## [1.6.4] - 2026-12-13

### 变更
- 文件管理、API 说明、管理后台接入双主题：文件用时列、页面标题/说明/页脚、卡片边框改用 `--ocr-*` 语义 token；管理后台连接测试结果、设置提示、空占位与日志行数标签改用 class/token。
- API 说明行内代码改用 `--ocr-inline-code-bg` / `--ocr-inline-code-text`，代码块内 `code` 不再继承行内代码浅色底；深色代码控制台配色保持不变。
- 管理后台日志控制台由内联样式收敛为 `.admin-log-console` class，日志级别 ERROR/WARNING/INFO 继续按原配色着色（`logClass` 返回 class 名）。
- 顶栏更新日志加载失败提示改用 `--ocr-danger`，并通过 `:deep()` 命中 v-html 注入内容。
- 未修改表格列、分页、设置保存、日志接口、权限判断或任何 store/后端逻辑。

### 测试
- 新增前端 `themePages.test.js`（7 项源码契约，含 frontend/src 全域浅色字面量扫描）；前端 149 项全部通过，生产构建成功。
- 本机 Chrome 生产预览 + mock 文件/设置/日志：深浅两主题下文件表格、分页、标签、API 卡片/行内代码、管理后台卡片/日志控制台、对话框与 MessageBox 均按语义切换；日志控制台两主题固定 `rgb(30, 30, 30)`。截图为本地临时验证产物，不入库。

## [1.6.3] - 2026-12-13

### 变更
- Markdown 结果区接入双主题：v-html 动态子元素的 h1/h2/table/th/td/pre/code/blockquote 等规则改用 `:deep()`，修复 scoped 选择器对注入 HTML 不命中的问题；结果面板、翻页器、正文、标题分隔线、引用、行内代码、代码块、表头、斑马纹、表格边框、分隔线与空态全部改用 `--ocr-*` 语义 token。
- 块视图 hover 使用 `--ocr-accent-soft`，选中块使用 `--ocr-accent-soft` 背景与固定 `--ocr-pdf-overlay-border` / `--ocr-pdf-overlay` 描边；Markdown 内原始图片不做反色处理。
- JSON 结果区：结果背景、元信息、下载链接、JSON 文本与空态改用 panel/muted/code 语义 token，截断警告块使用 `--ocr-warning-bg` / `--ocr-warning-text`，边框使用 `--ocr-warning`；JSON 投影与按页分页逻辑不变。

### 测试
- 新增前端 `themeResult.test.js`（6 项源码契约）：锁定 `:deep()` 命中、旧浅色字面量清零、结果区/块选中/表格/代码/引用/JSON token 与图片不反色；前端 142 项全部通过，生产构建成功。
- 本机 Chrome 生产预览 + mock Markdown/JSON 任务：深浅两主题 computed style 校验结果区、正文、标题边框、表头、斑马纹、代码块、行内代码、引用、分隔线与截断警告颜色；XSS payload 被消毒且未执行，`data:image` 图片正常保留。截图为本地临时验证产物，不入库。

## [1.6.2] - 2026-12-13

### 变更
- PDF 查看器与 PP-OCRv6 文字层接入双主题：舞台、工具栏、输入框、按钮、白纸阴影、渲染徽章与页错误遮罩全部改用 `--ocr-*` 语义 token；深色下外壳为深色，`.pdf-page` 与 PP-OCR 白纸面板保持纯白，不使用 `filter: invert/brightness` 反向处理纸张。
- OCR 热点与 PP-OCR 文字行的普通/hover/选中统一使用固定深青绿 `--ocr-pdf-overlay` / `--ocr-pdf-overlay-hover` / `--ocr-pdf-overlay-active` 与 `--ocr-pdf-overlay-border`，深色外壳不替换为亮青绿。
- PDF.js 参数、页面获取与渲染、缩放/翻页、bbox、坐标空间、热点几何以及 PDF 与文本双向联动事件均未改变。

### 测试
- 新增前端 `themePdf.test.js`（7 项源码契约）；前端 136 项全部通过，生产构建成功。
- 本机 Chrome 生产预览 + mock PDF 任务：深浅两主题下 `.pdf-page` 均为 `rgb(255, 255, 255)`、canvas 像素非空、热点矩形逐像素一致；300% 缩放热点几何等比放大且联动高亮不变；PP-OCR 白纸面板与固定 overlay 双主题一致。截图为本地临时验证产物，不入库。

## [1.6.1] - 2026-12-13

### 变更
- 左栏上传、任务队列与文件预览空态纳入双主题：拖拽区边框/悬停底色、文件项背景、上传状态 chip、移除按钮悬停、任务项悬停与选中边框、进度槽、删除按钮、空态与 Office 文案、下载链接全部改用 `--ocr-*` 语义 token，深色下不再残留浅色底或不可读文字。
- 上传状态 chip 前景/背景成对使用 success/danger/warning 语义 token，保证两套主题下的可读性。
- `FilePreview.vue` 的异步 PDF 查看器 loading/error 由 JS 内联样式改为 `ocr-preview-loading` / `ocr-preview-error` class；上传、队列选择、Office ensure/轮询、WebSocket 与 store 逻辑均未改变。

### 测试
- 新增前端 `themeLeftPane.test.js`（4 项源码契约，锁定旧浅色字面量与异步 class 化）；前端 129 项全部通过，生产构建成功。

## [1.6.0] - 2026-12-13

### 新增
- 默认深色双主题核心：首次访问、无存储值、非法值或 `localStorage` 不可读/不可写时均回退深色；顶栏新增太阳/月亮图标按钮切换深浅色，显式选择写入 `paddleocr.uiTheme` 并在刷新后保持。
- `index.html` 在样式生效前执行首帧内联引导脚本，同步 `data-theme`、`html.dark` 与 `color-scheme`，避免深色页面闪白或浅色用户先看到深色。
- `uiTheme.js` / `useTheme.js` 提供可测试的主题归一化、安全存储读写、根标志应用与模块级主题单例；存储访问异常不阻断应用启动或本次切换。
- `style.css` 补齐双主题 `--ocr-*` 语义 token（状态、代码、表格、PDF 舞台/白纸/热点、阴影、焦点、滚动条、展示字体），并将 Element Plus 青绿主色与深色表面映射提升到 `:root`，Teleport 到 `body` 的 Select、Dialog 等浮层同步继承。
- 登录页与 SSO 回调成功中间页纳入主题呈现：默认深色，合法浅色选择可恢复；认证、Cookie 与跳转语义逐字保持不变。

### 测试
- 新增前端 `uiTheme.test.js`（12 项）与后端 `test_auth_callback_theme.py`（5 项）；前端 125 项、后端 78 项（1 skip）全部通过，生产构建成功。
- 深色主按钮文字规则仅作用于实心按钮，`text`/`plain`/`link` 变体继续使用主色文字；首屏内联脚本对存储值先 `trim` + 小写归一化，避免 `LIGHT` 等写法首帧与初始化不一致。
- 本机 Chrome 生产预览冒烟：无存储首帧深色（页面背景 `rgb(11, 18, 32)`）、`light` 刷新保持浅色、按钮切换同步存储与三个根标志、Element Plus Select/Dialog 深色表面、`localStorage` 禁用时无未捕获异常。
- 刀隶体 `@font-face` 与 `--ocr-font-display` 已就位，字体文件注入与品牌排版由后续任务接线；当前回退现有中文黑体栈。

## [1.5.12] - 2026-12-13

### 修复
- watchdog 默认失败阈值从 13 改为 14 次检查：N 次检查之间只有 N-1 个 sleep 间隔，13 次实际只覆盖 12 × 5 = 60 秒，等于而非严格大于 `startup_retry_max_s=60`；14 次检查 = 13 × 5 = 65 秒。仅修正阈值，stop 语义、恢复锁、DRY_RUN 只记录与 stop 前 `owner_verified=true` 门禁均不变。
- `.dockerignore` 增加真实 `.env` 排除，避免含密码/`SECRET_KEY` 的 `.env` 作为构建上下文发送给 daemon/BuildKit；`.env.example` 不排除且继续由 Dockerfile COPY 到镜像，与“不 COPY 真实 `.env`”形成双重防护。
- 同步旧域控制器设计文档 `/health` 契约：公开 `/health` 仅返回 controller/version 与 state/startup_pending/lease_held/engines/inflight/gpu；lease 身份、operation、retry 时间、`last_error` 与脱敏 `owner_verified` 仅在鉴权 `/status` 返回。
- 更新外部接入文档 §19.10 末尾“当前状态”为 0.4.0 真实接管；修正 NOTICE 末尾残留的“真实接管未开启”历史文案。

### 部署
- 71 生产 `/etc/paddleocr/controller.env` 的 `PADDLEOCR_CTRL_WATCHDOG_FAILURE_THRESHOLD` 仍为 13，需由控制器部署流程同步为 14；本版本未执行生产部署。

### 测试
- 控制器 346 项、后端 72 通过（1 skip 为容器内运行时检查，46 subtests）、前端 113 项全部通过；前端生产构建成功。断言按 `(threshold - 1) * interval` 计算窗口，并锁定 13 次失败检查只 sleep 12 次（60 秒）。

## [1.5.11] - 2026-12-13

### 新增
- 完成 VL/v6 真实独立域接管：71 控制器统一持有 PADDLEOCR 租约并管理 VL 与旧 v6，Aster 5562 升级为 0.4.0 纯转发 + health + ensure/touch，旧租约和容器管理路径退出。
- 每引擎独立按需加载与最多 5 秒空闲回收：一个引擎活跃时另一个可独立停止，域租约保留；仅全部引擎回收、全队列清空且整卡 GPU 达标后才释放域租约。
- 旧 v6 重建为 `127.0.0.1:5561`、`RestartPolicy=no`；VL 服务端口仅本机可达，业务统一经 5562，防止绕过 ensure/lease。
- 新增 `takeover_pending` 与 `owner_verified` 安全信号：owner 未验证只等待不执行破坏性 stop；watchdog stop 前重新读取 `/status` 并要求 owner_verified=true，默认失败阈值 13 次检查（1.5.12 修正为 14 次以满足严格大于 60 秒）。
- startup stored lease 在任何探针/persist 前缓存，pending 期间保持租约字段；状态文件不可读时禁止写盘覆盖原始字节，修复后可重读续租。

### 验证
- v6 冷请求 4.97 秒、热请求 0.46 秒，完成后约 6.02 秒 stop + GPU 校验 + release；VL 冷请求 72.53 秒、热请求 0.76 秒，完成后约 6.52 秒释放。
- 双引擎同时 loaded 仅一个域租约；v6 先停止时 VL 与租约继续保留，VL 结束后才 release。
- 08 UI 真实任务 `13104`（ppocrv6）与 `13105`（vl16）均完成并清理；最终 VL/v6 unloaded、lease=null、GPU 983MiB（MinerU），watchdog active。
- Aster `2026.12.13-1-health-status-split` 两阶段包 40 项单测 + 21 项脚本测试通过；控制器 345 项、后端 72+1 skip、前端 113 项、真实 Chrome 14 断言与生产容器 73+4 skip 均通过。

### 回滚与边界
- 保留 Aster 0.3.2 代码/env/unit、切换前控制器 env 与旧容器备份，未执行回滚；真实接管持续有效。
- 未执行整台服务器 reboot，以 RestartPolicy、实际 stop/start、端口与健康状态证明不自动常驻，不冒充重启验证。

## [1.5.10] - 2026-12-13

### 新增
- 新增 `ppocrv6_enabled` 全局开关（新安装默认 `false`）：支持 `.env.example`、管理后台布尔开关与上传区“启用 PP-OCRv6”勾选；管理员可修改，普通用户只读。开启只开放新任务，不触发 ensure/load；关闭只禁止新任务，不中断在途任务，历史与已完成结果不受影响。
- 新增 `GET /api/v1/engines/capabilities`，仅返回 `{ppocrv6_enabled}`，需登录且不暴露服务地址/token。
- 新增公共 `validate_engine()`：`POST /api/v1/tasks` 与 `POST /api/v1/convert/markdown` 的 PDF 分支在写上传文件之前校验，禁用 v6 返回稳定 409、未知引擎返回 400，不再静默降级 MinerU；`convert/markdown` 的 DOCX/DOC 直转忽略 `engine`，禁用 v6 不会误伤 Office 转换。
- PP-OCRv6 客户端复用 VL 的 503/504 指数退避重试与 `OCR_RETRY_*` 总预算，覆盖 5562 冷启动（ensure `wait_s=180`；3 次尝试与 5/10 秒退避约 555 秒，且受总预算与单次超时约束），绝不无限重试。
- 同步更新 `docs/API.md`、`docs/PaddleOCR API说明文档.md`：全局开关默认 false 仅影响新任务、禁用 v6 409、未知引擎 400 不降级、capabilities 脱敏、`convert/markdown` 的 `engine` 仅 PDF、v6 单次 900s/额外 600s 预算与最坏总时长。
- 打包修复：`docker/Dockerfile` 新增 `COPY .env.example .env.example`（真实 `.env` 仍由运行时挂载，绝不进镜像），修复容器内 `test_env_example_defaults_to_false` 读取 `/app/.env.example` 失败；新增 Dockerfile 静态检查与容器 `/app/.env.example` 运行时检查。

### 部署
- 08 已在用 v6：发布 1.5.10 前先在 08 `.env` 写入 `PPOCRV6_ENABLED=true` 并验证 capabilities，再部署，避免默认关闭阻断新的 v6 任务；部署后由管理员通过勾选决定是否停用。
- 已验证：提前把 `PPOCRV6_ENABLED=true` 写入旧 1.5.9 的 `.env` 会因 pydantic 不认识该设置而无法重启；已恢复备份，改为在新镜像切换时写入。
- 已验证：旧镜像缺少 `/app/.env.example` 会使容器测试 `test_env_example_defaults_to_false` 报 1 个错误（其余 67 项通过、capabilities=true）；本版本补齐后需复验容器测试。

### 测试
- 控制器 345 项、后端 72 项通过（1 skip 为容器内运行时检查，46 subtests）、前端 113 项全部通过，前端生产构建成功；新增覆盖默认 false、管理员 bool 写入/字符串解析/非法值、普通用户只读、两个提交路由上传前拒绝、非法不降级、DOCX/DOC 在 v6 禁用时仍直转、历史/在途不受影响、capabilities 脱敏、v6 503/504 重试与总预算、前端勾选/复位/管理后台布尔开关、Dockerfile 与容器 `.env.example` 检查。协调者真实 Chrome 回归 14 断言通过（管理员启用/禁用、v6 选项禁用与复位、普通用户只读）。

## [1.5.9] - 2026-12-12

### 新增
- 域控制器 0.2.0：VL 与 PP-OCRv6 改为每引擎 `EngineRuntime` 独立状态机（`state/loaded/waiters/inflight/last_activity/idle_deadline/stop_pending/last_error/lock/generation/stop_task/idle_timer/ready_hold_until/warmup_until`），`lock + generation` 串行该引擎 stop/start，`stop_pending` 时 ensure 等待 stop 结束后重新 `docker.ps + health + start`，陈旧 loaded 不再假装 ready
- 每引擎空闲 timer 使用可注入 `clock/timer_sleep` 的绝对 deadline 循环：基准为 `max(last_activity, last_waiter_left, load_done, recovery_until, warmup_until)`，到期后最多 5 秒启动回收；ensure 到 touch(start) 之间的 ready hold 同样不超过 5 秒，warmup 会取消/重算 timer
- 引擎级故障隔离：单个引擎启动/停止失败只写该引擎 `error/degraded`，不写域 `error`、不阻断另一引擎；stop 失败置 `loaded=false/degraded` 并保留租约指数退避重试，后续 ensure 重新对账
- 域租约分层释放：只有 VL/v6 全部回收、全队列清空且整卡 GPU 达标后才 release；GPU busy 使用 `release_retry_at` 持续退避重查，不强制 release；新 ensure/touch 在未 stopping 前取消重试并复用租约，stopping 后 ensure 等待并重新 acquire、touch 返回稳定 409/503
- `lease_lost` 受控恢复：仅当租约为空、清理完成、引擎已停且 GPU 达标才重置 idle 重新 acquire，否则 fail-closed；takeover 探针失败与 startup GPU busy 改为退避重试，不再永久锁死
- 接管期间周期复核 5562 owner 三字段；失配进入 `owner_mismatch`，拒绝新 ensure/start/容器动作，不 release、不自动 stop，watchdog 不按普通 error 全域停止
- `/health` 只保留状态与每引擎摘要（state/loaded/waiters/inflight/idle_deadline/stop_pending/warmup_until），不再返回 lease_id/server_id/gpus、operation 或详细错误；完整信息仅在鉴权 `/status`

### 不变
- Aster 中心租约服务、5562 只转发 + ensure/touch、VL/v6 均由我方控制器管理；不修改 Aster/MinerU 代码或生产配置，不改 08 引擎地址
- v6 全局启用勾选与任务创建路由校验属于后续 1.5.10，不在本版本
- 既有安全/权限/租约语义、DRY_RUN 三重闸门、watchdog 只 stop 受管容器且不 acquire/release 均保持不变

### 修复
- owner_mismatch 恢复：周期探针恢复有效后按 lease/loaded 清理 state、重建每引擎 idle timer 并持久化；探针异常/非 dict 一律 fail-closed 进入 mismatch，且取消既有 release retry
- release 在停止引擎前与 `lease_client.release` 前强制复核 owner；owner 类错误不安排 release retry，进入 mismatch 时取消既有 retry 且不 stop/release
- 修复 draining 阶段 ensure 与 release drain 互相等待的死锁：draining 时 ensure 立即 409/503 且不新增 waiter；等待 stopping/releasing 的 ensure 取消时必须传播并减少计数
- stop retry 在引擎 load/waiters/activity/stop_pending 时跳过，并改用 force=False 遵守 generation，避免强制 stop 刚启动的新引擎
- release/force release 取消并等待所有 load_task 后再 `docker.ps` 对账与 stop，启动中的容器不会被遗漏
- startup `docker.ps`/stop 瞬时失败不再进入永久 error；域状态显式为 `startup_incomplete` 并按 startup backoff 重试。adopted stored-lease `docker.ps` 失败同样保持 pending 并退避恢复
- stored lease 续租失败区分暂时失败与 explicit lost：暂时失败保留存储租约、保持 startup pending 且不 stop 未持租约引擎；explicit lost 清内存租约并走受控 lose/cleanup（停受管引擎、GPU 校验），不直接当作健康 unleased 完成
- `startup_incomplete` 贯穿 ensure/release/health/status：ensure 触发受控 startup 重试，release 拒绝，`/health` 与 `/status` 返回 `startup_pending=true`；watchdog `BAD_STATES` 覆盖该状态，真实接管下 fail-safe 停受管容器，DRY_RUN 只记录
- 状态文件不可读时进入 `takeover_pending`，期间 `_persist_state()` 直接返回，不用“无租约 payload”覆盖原始字节；迟到 `touch(end)` 也不再触发下一轮 unleased 误停，修复文件后可重读续租
- startup 在任何探针/persist 之前缓存 state file 中的 stored lease；pending 且未 explicit lost 期间 `_persist_state()` 继续写 pending lease，`touch(end)`、探针暂时失败、owner 字段失配不再抹掉磁盘租约，下一轮续租恢复而不误停引擎；adopt 成功/explicit lost/startup 完成时清理缓存
- 新增 `takeover_pending` 区分 owner 尚未验证（探针失败/`takeover.ok` 缺失）：阻断 ensure/touch/release，但 watchdog 不执行破坏性动作；owner 验证后的对账失败仍为 `startup_incomplete` 并按 backoff 重试
- `/status` 增加脱敏 `owner_verified` 布尔：仅 takeover 探针 + owner 三字段 + `takeover.ok` 真实成功才为 true，重启/失配为 false；watchdog 实际 stop 前重新读取 `/status` 并要求 `owner_verified=true`，不能只靠环境变量
- watchdog 默认失败阈值改为 13 次 × 5 秒（1.5.11 实际只产生 12 个间隔 = 60 秒；1.5.12 修正为 14 次检查 = 13 × 5 = 65 秒，严格大于 startup 退避上限 60 秒），保留连续恢复、recovery lock、DRY_RUN 只记录；`takeover_pending`、owner 未验证、状态不可读均只记录不动作

### 测试
- 控制器 345 项、后端 44 项、前端 106 项全部通过，前端生产构建成功；新增覆盖严格 5 秒、ready hold、warmup_until、双向独立回收、stop/ensure 竞争、stale loaded、stop 后 touch 409、GPU busy release 重试与新请求竞争、引擎故障隔离、stop 退避与 retry/ensure 并发、drain 死锁与取消计数、release 前/中途 owner 失配、load 未完成 force release、startup/adopted `docker.ps` 与 stop 瞬时失败恢复、stored lease 暂时失败 pending 与 explicit lost 受控清理、startup pending 期间探针失败/`touch(end)`/owner 失配保留磁盘租约与 next retry 续租、不可读状态文件原子字节保持与恢复、takeover_pending 不 stop、owner_verified 复位/恢复、watchdog takeover_pending/owner_verified=false 不停容器、owner_verified=true startup_incomplete 超阈值停容器与连续恢复、startup_pending health/status 与 watchdog/DRY_RUN fail-safe、lease_lost 受控恢复、owner_mismatch 恢复/取消 retry、recovery_until 与 shutdown/aclose 派生任务清理

## [1.5.8] - 2026-12-12

### 新增
- MinerU content_list 结果开放块视图与 PDF 坐标双向联动：页标记 `coordinateSpace: 'mineru-1000'`，`pageOverlayBlocks` 对该空间固定以 1000×1000 为分母；复用同一 scopedPages、currentPage、activeBlockKey、syncSource、PDF 跳页与 bbox 中心定位
- MinerU 块内容适配：text/list/equation/页眉页脚/页码保留文本；表格按 caption、`table_body`、footnote 顺序完整保留；图片/图表同时保留 caption、content 与 footnote；均继续经 MarkdownIt + DOMPurify，不把 `img_path` 伪造成图片 URL
- 非法、零面积、越界 bbox 不生成热点；无 bbox 的块仍显示内容但不可定位
- 仅当 content_list 所有条目都有合法 `page_idx` 才进入块视图；部分条目缺失或非法时整篇回退 legacy 并保留原始 JSON，避免按页分组时静默丢块

### 不变
- 不带 `page_idx` 的 MinerU 结果仍走 legacy Markdown；MinerU 大 blocks 结果不进入 1.5.7 的 legacy 长 Markdown 分块路径
- VL/PP 坐标语义、PP-OCRv6 文字层、Office 预览、结果下载、外部 OCR API 与权限契约不变

### 测试
- 前端 106 项、后端 44 项全部通过，生产构建成功；覆盖 0/1000 边界、越界/零面积/缺 bbox、跳页/空页、table caption/body/footnote 顺序、图片图表 caption+content、混合 page_idx 整篇 legacy、旋转与缩放百分比、双向 key、跨任务防串、大结果不分块
- 真实 Chrome 使用 187 页 / 1,378 块 / 66.5MB 样本：第 1 页 12 个热点位置与 bbox 一致；第 79/80 页 `/Rotate=270` 视口 419.5×595.3，表格 caption/body 与页号 70/71 热点对齐并完成双向点击；第 163 页 chart caption 与 content 表格同时渲染；24.3 万字符 MinerU blocks 结果不产生分块 DOM，页面错误 0

## [1.5.7] - 2026-12-12

### 优化
- legacy 长 Markdown（严格超过 200,000 字符）改为按顶层块原始行区间分块：首帧只渲染/消毒第一段，后续段通过 `requestAnimationFrame`（无 rAF 时回退 timeout）逐段追加；目标分段约 50,000 字符，单个超大块保持完整
- 整篇只解析一次并复用 `env.references`，跨分段的 `[text][id]` 引用链接仍可解析；同一结果缓存分段，切换页签不重复整篇解析
- 首屏外分段使用 `content-visibility: auto` 与 `contain-intrinsic-size: auto`，首段不应用，避免屏幕外段阻塞首屏布局与绘制
- 分块仅对 Markdown 页签 + legacy + 大结果启用；VL 块视图、PP-OCRv6 文字层和 MinerU 现有结果路径不产生分块 DOM

### 不变
- 复制仍使用原始完整 Markdown，结果下载、外部 OCR API 和权限契约不变；VL/PP 双向联动、Office 预览和 Task 2 恢复守卫未改

### 测试
- 前端 95 项、后端 44 项全部通过，生产构建成功；覆盖阈值、表格/围栏/HTML 块边界、单个超大块、无丢失无重复、跨段引用、`data:image`/XSS、调度取消和 VL/PP 不分块
- 真实 Chrome 使用 683KB / 473,983 字符样本：首帧仅 1 段，逐帧追加至最终 11 段（含 XSS 探针；原样本 10 段）；最终文本哈希、53 个表格、8 张 data 图片与原始渲染一致，复制内容仍为完整 Markdown，无脚本/事件属性执行，VL 大结果 Markdown 页签不产生分块 DOM

## [1.5.6] - 2026-12-12

### 新增
- DOC/DOCX 原文件异步预览缓存：新增 `POST /api/v1/files/{id}/preview/ensure`、`GET /api/v1/files/{id}/preview/status`、`GET /api/v1/files/{id}/original`；首次由后台 LibreOffice 转 PDF，缓存到结果目录 `.preview/preview.pdf`，并兼容 VL 已保留的 `<basename>.pdf`
- Office 预览使用独立 `office_preview_timeout=180` 秒超时，可在管理面板在线修改；预览转换全局并发 1、每任务单飞，用户 ensure 优先于后台预热
- 前端新增 Office 预览状态：转换中提示“识别结果可先行查看”，失败可重试或下载原文件，ready 后复用 PDF.js；工作区卸载停止有界轮询，返回时恢复
- Office 直转任务完成后在后台预热预览，不延迟任务完成；MinerU / PP-OCRv6 的 DOC/DOCX 转换 PDF 仅发布到 `.preview` 缓存，不改变其他格式或结果下载内容

### 修复
- 预览转换先生成到结果目录内独立临时目录，校验非空且带 `%PDF` 头后 `os.replace` 原子发布；失败只返回稳定错误码，不泄露路径或 stderr
- 结果 ZIP 与批量下载排除 `.preview` 缓存目录；ensure/status/preview/original 复用同一任务归属校验

### 测试
- 前端 80 项、后端 44 项全部通过，生产构建成功；覆盖单飞、全局并发 1、失败重试、原子发布、缓存复用、权限、未 ready 409、超时/取消 kill 子进程与真实 LibreOffice 3 页 DOCX 转换

## [1.5.5] - 2026-12-12

### 新增
- 选中任务时立即使用队列元数据填充原文件预览，识别结果改为独立端点加载，慢结果不再阻塞 PDF/图片预览
- 任务详情支持 `include_results=false` 轻量响应；新增 `GET /api/v1/tasks/{id}/result`，认证与归属过滤和旧详情一致
- PDF.js 启用 `disableAutoFetch` / `disableStream` 按需加载，同时保留 cMap、standard fonts、wasm 与中文/JPX 渲染

### 修复
- 结果加载失败只显示独立错误，不清空已可用的原文件；新选择/清空会中止旧的元数据与结果请求，迟到响应不能串任务
- MarkdownPreview 记录用户主动选择的页签，结果晚到不再重置；仅切换任务或引擎时恢复默认页签
- 结果文件读取移入 `asyncio.to_thread`，避免大文件同步读取和 JSON 解析阻塞单 worker 事件循环

### 测试
- 前端 67 项、后端 18 项全部通过，生产构建成功；覆盖元数据一到即建预览、A→B abort、结果失败保留原文件、重挂载恢复、轻量详情不读结果文件、结果端点权限、PDF Range 206 与 Task 1 overlay 范围锁定

## [1.5.4] - 2026-12-12

### 文档
- 标记三栏 OCR 工作台实施计划全部完成，记录最终生产版本与健康状态

## [1.5.3] - 2026-12-12

### 新增
- 非 PDF 多页任务也可通过右栏上一页/下一页和页码指示翻页，首末页按钮正确禁用
- 完成 300 页合成长文档与权限/路由回归，保持单 PDF canvas、当前页结果 DOM 和 JSON 惰性加载
- API 指南补充 `force_ocr` 字段，项目文档更新预览组件分工

### 修复
- PP-OCRv6 下一页按钮按 `pageTotal` 正确禁用；JSON 缺页文案明确为当前页无结果
- Markdown 复制增加 HTTP 下 `execCommand` 回退，PDF cleanup Promise rejection 安全忽略

### 测试
- 前端 50 项、后端 8 项、浏览器 31+29 项回归通过；包含真实坐标样本与非 PDF 翻页验证

## [1.5.2] - 2026-12-12

### 新增
- PDF 与识别结果双向联动：PDF 点击块定位到右侧，右侧块点击跳转 PDF 并按 bbox 中心高亮；页码同步支持 Markdown/JSON
- PP-OCRv6 使用受控页码与文字行高亮，当前页单独渲染并保留空页；不同任务的块 key 带任务 ID 防串色
- JSON 按需显示当前页、legacy 截断与无 JSON 说明；大图/Base64 字段投影省略，完整 JSON 仍可下载

### 安全
- Markdown/块 HTML 使用 DOMPurify 消毒并限制 URI 协议，移除脚本、事件属性与 `javascript:`；保留正常表格和 DOCX `data:image/*` 内联图片

### 修复
- legacy JSON 不再翻页重复整篇格式化；PP-OCRv6 与 Markdown 均按 pageNumber 找页，避免缺页错位

### 测试
- 前端 50 项、浏览器 29 项断言通过，覆盖双向联动、data 图片、恶意 HTML、JSON 投影与页码边界

## [1.5.1] - 2026-12-12

### 新增
- 中栏接入 PDF.js 单页查看器：页码、缩放、适应宽度、坐标热点和错误恢复，替代原生 iframe
- 左栏可折叠为 44px 窄按钮，中栏 PDF 与右栏结果严格 1:1 等宽，折叠偏好本地保存
- 打包 PDF.js cMap/standard_fonts/wasm 资源，支持中文 CMap 与 JPX 渲染

### 修复
- 渲染错误可重试或换页恢复；限制异常页尺寸、canvas 总像素和最终显示/渲染边长，防止大图内存耗尽
- 同任务完成刷新保留阅读页码和活动块，新任务仍完整重置

### 测试
- 前端 40 项、浏览器 35 项断言通过，包含中文 CMap、JPX、错误恢复、缩放滚动和超大页验证

## [1.5.0] - 2026-12-12

### 新增
- 工作台重构为左上传设置与转换队列、中源文件预览、右 Markdown/JSON 的三栏布局，各栏独立滚动并支持响应式降级
- 采用 BiaoShu 当前 Web 浅色体系：青绿主色、纸灰背景、细边框和任务选中条；引擎/批操作浮层同步主题
- 识别设置默认折叠，主操作吸底；非 PDF 时强制 OCR 开关置灰并说明适用范围

### 修复
- 修复窄栏上传主操作被裁切、复选框被变量变成圆形、Teleport 浮层仍为全局蓝色的问题

### 测试
- 前端 30 项测试通过，新增 15 项真实断点、可见性和主题回归；原 25 项浏览器冒烟保持通过

## [1.4.0] - 2026-12-12

### 新增
- 并入 master 的结果文件只读接口 `/api/v1/files/{id}/assets`、`/asset` 及路径校验单测（当前工作台使用后续版本 PdfViewer/MarkdownPreview 联动实现，旧 Linked 预览组件不并入）
- 71 完成 PaddleOCR 域控制器 DRY_RUN 部署：独立 Python 3.12 venv、systemd 服务与 watchdog timer，统一 VL/旧 v6 的只读健康管理
- 控制器支持 `127.0.0.1:7870` 回环 API、PADDLEOCR 租约状态机、ensure/touch、5 秒队列释放、启动对账和真实 Agent 本机 IP 连接验证
- Aster 接入文档 §十八已提供 5562 纯转发改造契约；真实 TAKEOVER 未开启

### 验证
- 控制器 277 项、后端 8 项、前端 30 项测试通过；71 只读 `docker.ps/gpu.list` 正常，watchdog 仅读 `/status`
- 部署前后 GPU 和 VL/v6 容器状态不变，`takeover.ok` 未创建

## [1.3.21] - 2026-12-12

### 修复
- 对齐真实 Agent/中心契约：docker/svc 使用 `name`，解析顶层成功响应，`expires_at` 接受有限浮点数并限制合理时间范围
- 共享 acquire 可重试恢复；暂时续租失败不再误停健康引擎或永久锁死；共享 startup 使用 shield
- 非 dict `data` 响应、超大时间戳、旧签名检查器降级和 `EACCES` 锁错误均 fail-closed

### 测试
- 控制器 277 项、后端 8 项、前端 30 项测试通过；包含真实 Agent 响应形状与启动取消回归

## [1.3.20] - 2026-12-12

### 新增
- 实现控制器回环 API、单实例入口、systemd/watchdog、独立配置模板和 VL/旧 v6 容器配置
- 支持启动对账、1 秒 tick、异步 release、控制面 token 和 DRY_RUN 部署

### 安全
- 分离单实例锁与恢复互斥，修复 watchdog 运行目录、凭证文件和挂死清理问题
- 控制面/中心/Agent token 统一 0600 校验；写操作鉴权、禁重定向、实际连接的服务端进程身份验证
- 区分暂时续租失败与真实租约丢失，保留恢复路径

### 测试
- 控制器 262 项、后端 8 项、前端 30 项测试通过，包含 unit 式 watchdog 启动和真实子进程连接验证

## [1.3.19] - 2026-12-12

### 新增
- 实现 PaddleOCR 域控制器保活状态机：并发 ensure、共享租约等待、VL/旧 v6 活动保活、5 秒队列释放、异步 release 和启动对账（仅 mock）

### 安全
- 修复 error 到期清理、部分引擎停止、启动竞态与取消语义；启动接管必须健康检查，加载前后均复查租约
- 活动请求限长/限量、touch 写闸门、错误码脱敏；GPU 未释放绝不 release

### 测试
- 控制器 174 项、后端 8 项测试通过，覆盖长请求、短请求交错、部分停止失败和租约丢失

## [1.3.18] - 2026-12-12

### 安全
- 中心租约响应声明 `Accept-Encoding: identity`，压缩响应和超限 Content-Length 在读取前拒绝
- raw 分块按剩余额度预检，单块或累计超过 1MiB 立即中止并关闭响应，避免解压放大与资源耗尽

### 测试
- 控制器 108 项测试通过，覆盖压缩类型、单块超限、正常分块和响应关闭

## [1.3.17] - 2026-12-12

### 新增
- 实现中心租约、Agent 白名单客户端和 VL/旧 v6 引擎生命周期：启动顺序、健康检查、停止清理与 GPU 校验（仅 mock，不调用生产）

### 安全
- 修正容器列表为 `docker.ps` 并收紧只读白名单；注入闸门不能绕过 DRY_RUN；acquire 超时覆盖租约等待
- GPU 仅接受精确配置索引；中心响应改为流式 1MiB 限额；renew 缺少 `expires_at` 直接判定协议错误

### 测试
- 控制器 103 项、后端 8 项测试通过，测试输出无 asyncio debug 噪声

## [1.3.16] - 2026-12-12

### 新增
- 新增独立 PaddleOCR 域控制器基础包：三重安全闸门、活动请求计数、脱敏原子状态存储和轻量依赖（本步不执行租约或容器操作）

### 安全
- token 路径空值/目录变体默认拒绝；时长、续租比例和等待预算增加边界校验；空闲释放仅允许配置为 1–5 秒

### 测试
- 控制器 46 项测试通过，含异步活动、异常输入、隔离与配置安全回归

## [1.3.15] - 2026-12-12

### 修复
- 快速切换任务时，迟到的旧响应不再覆盖新任务的 Markdown、JSON、坐标和源文件预览
- 统一清理取消/删除/空选择的结果状态；同页重复事件保留活动块高亮，跨页才清除

### 测试
- 前端 30 项、后端 8 项测试通过；新增 deferred Promise 异步竞态和同页高亮回归测试

## [1.3.14] - 2026-12-12

### 新增
- 新增三引擎结果适配与 PDF 坐标几何工具：统一页/块模型、保留空页、异常输入安全降级（本步尚未接入工作台）

### 测试
- 前端 16 项、后端 8 项测试通过；修复 `normalizeOcrResult(null)` 的异常输入问题

## [1.3.13] - 2026-12-12

### 文档
- `docs/API.md` 明确 `force_ocr` 默认 `false`，只影响本项目 exactdoc 分流与 DOCX 来源；补充三处命中路径、不受影响的 Office 直转、以及 MinerU 服务端内部行为不在保证范围内
- `CLAUDE.md` 补充 `force_ocr` 任务字段与 PDF→DOCX 路由语义

### 变更
- 仅文档与 API 契约澄清，无实现代码、数据库结构或外部 OCR 请求变化

## [1.3.12] - 2026-12-12

### 新增
- 上传设置新增“强制 OCR”：跳过本项目 PDF 原生文本直转，使用所选识别引擎生成结果，DOCX 不再由 exactdoc 保留原版式
- 任务表单和数据库新增 `force_ocr`，默认 `false`；前置 PDF→DOCX、VL/非 VL 后置 DOCX 三处路径均尊重该开关

### 修复
- 恢复重复 `docx` 输出格式的旧 exactdoc 兼容语义，避免默认行为漂移

### 测试
- 后端 8 项、前端 FormData 3 项测试通过；外部 OCR 请求协议未修改

## [1.3.11] - 2026-12-12

### 新增
- 增加强制 OCR 的内部路由判定与 `generate_docx(force_ocr=...)` 开关；默认 `false` 保持原有 exactdoc 行为，本步尚未开放任务表单

### 测试
- 新增 5 个单元测试，覆盖直接路径真值表、强制跳过 exactdoc、默认路径兼容

## [1.3.10] - 2026-12-12

### 新增
- 转换队列每行显示引擎徽章：`MinerU` / `Paddle` / `PP-OCRv6`（`vl16`/`vl18` 显示为 `Paddle`，tooltip `PaddleOCR-VL 1.8`）
- 任务列表 API 返回 `engine` 字段；新上传任务立即带引擎标识

## [1.3.9] - 2026-12-12

### 修复
- 200 但非 JSON 的 OCR 响应不再被当作连接错误重试，直接报“响应解析失败”
- 退避 sleep 移出 HTTP 会话上下文，避免退避期间占用连接
- 删除不可达的 `last_error` 死代码
- 管理面板标签改为“OCR 总尝试次数（含首次）”，与实现语义一致

### 文档
- 修正默认引擎示例：VL 示例显式加 `engine=vl16`
- 高精度说明统一为 `vl16`/`vl18`
- 修正服务端超时口径（5910s/8865s）、5562 网关归属、`pipeline_version=v1.6` 回滚未验证等说明

## [1.3.8] - 2026-12-12

### 文档
- 更新 08 生产切换记录：镜像 1.3.7，`/api/version` 为 1.3.7 / PaddleOCR-VL-1.8
- 补充 VL 与 MinerU 共存显存（约 18.3GB）与生产验证结果
- 与 1.3.7 功能相同，仅文档差异

## [1.3.7] - 2026-12-12

### 新增
- 新增 `NOTICE`：第三方组件、许可证与本次升级变更记录

### 变更
- 生产镜像同步到 1.3.7（功能与 1.3.6 相同，仅 NOTICE/文档差异）

## [1.3.6] - 2026-12-12

### 变更
- 08 生产切换到 PaddleOCR-VL 1.8：`OCR_SERVICE_URL=http://192.168.0.71:5562`，`engine_version=PaddleOCR-VL-1.8-0.9B`
- 71 vLLM 调整为 `gpu-memory-utilization=0.4`、`max-model-len=16384`；先起 VL 再加载 MinerU，两者共存约 18.3GB
- 生产验证：VL 4 页 5.3s、MinerU 1 页 20.2s

### 文档
- 记录 08 切换步骤、回滚命令与显存余量

## [1.3.5] - 2026-12-12

### 测试
- 完成回滚演练：停止 VL 容器、恢复 MinerU（v0.10.7 healthy），GPU 回到 490 MiB
- 记录 08 生产切换阻塞：VL 与 MinerU 不能同时占用 24GB 卡，需 Aster 5562 网关/租约窗口

### 文档
- 补充 VL 1.8 实测结论（vLLM 1 页 8.7s、195 页 116.1s 全量返回）与生产切换说明

## [1.3.4] - 2026-12-12

### 测试
- 端到端验证图片 / PDF / Office(DOCX) / CAD(DWG) 四条路径；`vl16` 与 `vl18` 引擎键均通过
- 记录 71 vLLM 部署、195 页全量返回与安全修复实测结果

## [1.3.3] - 2026-12-12

### 新增
- 71 部署 PaddleOCR-VL 1.8（vLLM 两进程）：1 页 8.7s、64 页 19.2s、195 页 116.1s，195 页全量返回
- 新增 `ocr_pdf_max_pages` / `ocr_pdf_max_timeout` / `ocr_retry_max_total` 配置

### 修复
- PDF 页数与 OCR 超时增加绝对上限，防止异常页数把超时放大
- 重试增加总预算；单次请求超时不重试
- 管理面板补充上述配置项

## [1.3.2] - 2026-12-12

### 变更
- `vl16` 引擎升级为 PaddleOCR-VL 1.8（PaddleX Serving，兼容 HPS `/layout-parsing`）；新增 `vl18` 别名，历史 `vl16` 调用不受影响
- `/api/version` 的 `engine_version` 改为读取 `ocr_vl_version` 配置（默认 `PaddleOCR-VL-1.8-0.9B`）
- `OCRClient` 每次请求读取 `ocr_service_url`，管理面板改地址后无需重启
- OCR 请求对 503/504 指数退避重试（`ocr_retry_attempts` / `ocr_retry_backoff`）
- PDF 任务使用 pypdf 实际页数计算 `recognize_pdf` 超时，195 页不再按 50 页估算
- 管理面板新增 PP-OCRv6 地址、VL 版本标识、OCR 重试参数

### 修复
- 文档中「默认引擎 vl16」与代码默认 `mineru` 不一致

## [1.3.1] - 2026-12-12

### 新增
- 新增 PaddleOCR-VL 1.8 升级分析：官方接口契约、与现有 `vl16` 的兼容性、71 部署方案、风险与验收清单
- 新增 VL 1.8 升级设计与分步实施计划（`docs/superpowers/specs`、`docs/superpowers/plans`）

## [1.3.0] - 2026-11-23

### 新增
- UI 顶栏新增「API 说明」页：API Key 获取、任务 API、文档转换 API、DWG/DXF 调用示例
- API 文档固定生产地址 `http://192.168.0.8:5553/`，补充 API Key 获取方式和 DWG/DXF 说明
- API 说明页和文档补充内网 HTTP 明文传输风险提示

### 修复
- DOCX 压缩炸弹检查按 ZIP 本地头原始压缩流真实解压，校验声明大小与实际大小一致；校验和回退路径均在工作线程与并发上限内

## [1.2.0] - 2026-11-23

### 新增
- 非图片型 PDF 直转 DOCX：有文本层的 PDF 使用 exactdoc（refine 3）直接生成 DOCX，保留原版式、图片、页眉页脚和活动页码
- 文档转换 API `POST /api/v1/convert/markdown`：DOCX/DOC 同步返回 Markdown；PDF 创建异步任务
- 文档转换 API `POST /api/v1/convert/docx`：DOC/DOCX/ODT/RTF 直接返回 DOCX
- DOCX/DOC 直转 Markdown：Pandoc 保留标题/列表/表格，图片内联为 data URI
- DOC/DOCX + docx 输出：LibreOffice 直转/复制，不再走 OCR
- 管理面板新增 PDF→DOCX 精修轮数、最大页数、转换超时配置

### 变更
- `output_formats` 含 `docx` 的 PDF 任务，DOCX 生成由 Markdown 转换改为 exactdoc 直转；图片型 PDF 仍走 OCR→Markdown→DOCX
- Office 任务（doc/docx + 仅 docx/markdown）走快速路径，不调用 OCR 引擎
- Docker 构建 pip 通过 BuildKit secret 注入 TLS 代理根 CA
- 新增依赖 `exactdoc==0.3.0b3`（Apache-2.0）

### 修复
- `.env` 大小写键重复导致同名配置互相覆盖；启动同步和管理面板写回统一使用大写键
- DOCX 下载优先返回任务结果目录中已保存的 `result.docx`，避免 exactdoc 直转产物被 Markdown 重新生成覆盖
- DOCX→Markdown 图片内联增加路径包含检查和大小上限，并拒绝解压后超过 500MB 的 DOCX，修复潜在任意文件读取与压缩炸弹
- Office 同步转换增加 Pandoc 硬超时和 2 并发上限，避免绕过任务队列打满 CPU
- 新增 `OFFICE_MARKDOWN_TIMEOUT` 配置

## [1.1.2] - 2026-09-09

### 新增
- MinerU 任务进度实时回传：原生进度映射到 10%~90% 区间，前端进度条连续走动（此前全程卡在 10%）
- 转换队列标题显示成功/失败计数（绿色成功数、红色失败数）

## [1.1.1] - 2026-09-09

### 新增
- 系统日志页支持级别筛选（全部 / INFO / WARNING / ERROR）

### 变更
- 系统日志页打开和刷新时自动滚动到底部显示最新日志；上翻阅读历史时暂停跟随，右下角可一键回到底部

### 修复
- 容器时区 UTC → Asia/Shanghai（此前日志时间戳和任务时间比实际慢 8 小时）

## [1.1.0] - 2026-09-09

### 新增
- 顶栏显示版本信息（UI 版本 + PaddleOCR-VL-1.6-0.9B 引擎版本），点击查看更新日志
- 管理面板新增 MinerU 设置区：服务地址（带测试连接）、上传超时、轮询超时、轮询间隔、单次查询超时，全部热生效

### 变更
- MinerU 上传超时 120s → 600s（可配置）
- MinerU 轮询超时 3600s → 1800s（可配置）
- MinerU 轮询间隔 5s → 3s（可配置）

### 修复
- MinerU 轮询连续 10 次 404 时立即判定服务端任务丢失并失败，不再空等整个轮询超时（此前任务空转 43 分钟才失败）
- 管理面板在线配置改为直接写宿主机 `.env`（容器内挂载），容器重建后配置不再丢失
- 新增 `.dockerignore`，镜像不再包含 `__pycache__` 等缓存文件

## [1.0.0] - 2026-06-18

### 初始版本
- 三引擎 OCR：PaddleOCR-VL-1.6（高精度模式）/ MinerU / PP-OCRv6
- 支持 PDF / 图片 / Office 文档 / CAD 图纸（DWG/DXF）识别
- 3 级优先级任务队列（管理员 > API > 普通用户）+ 按文件类型分信号量并发控制
- OOS SSO 登录 + API Key 双认证
- WebSocket 实时进度推送 + 轮询降级
- 结果导出 Markdown / TXT / DOCX / JSON
- 管理后台：用户管理、系统设置、日志查看
