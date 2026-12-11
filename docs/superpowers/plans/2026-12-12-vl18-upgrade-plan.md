# VL 1.8 升级实施计划

日期：2026-12-12  
分支：`feature/vl18-upgrade`  
设计：[2026-12-12-vl18-upgrade-design.md](../specs/2026-12-12-vl18-upgrade-design.md)  
测试记录：[VL-1.8-部署与测试记录-2026-12-12.md](../../VL-1.8-部署与测试记录-2026-12-12.md)

> 每步完成后：运行测试 → 记录结果 → 审查 → 更新 CHANGELOG → commit + push。

## 步骤 0：基线与分支

- [x] 创建 `feature/vl18-upgrade`
- [x] 记录现网：08 UI 1.3.0；71:5561 PP-OCRv6（PaddleX 3.7.1）；71:5555 MinerU；71:5562 空闲
- [x] 记录回滚地址：`OCR_SERVICE_URL=http://192.168.0.70:5564`

**测试**：只读探测，无变更。  
**版本**：不 push。

## 步骤 1：研究分析落 docs

- [x] `docs/PaddleOCR-VL-1.8-升级分析-2026-12-12.md`
- [x] `docs/superpowers/specs/2026-12-12-vl18-upgrade-design.md`
- [x] 本计划
- [x] CHANGELOG 1.3.1
- [ ] 审查 + commit + push

**测试**：Markdown 链接检查、`git diff --check`。  
**版本**：`1.3.0 → 1.3.1`。

## 步骤 2：UI 代码适配

### 2.1 配置与版本

- [x] `backend/config.py`：新增 `ocr_vl_version`（默认 `PaddleOCR-VL-1.8-0.9B`）、`ocr_retry_attempts`（3）、`ocr_retry_backoff`（5）
- [x] `backend/main.py:162`：`engine_version` 读取 `settings.ocr_vl_version`
- [x] `backend/api/admin_settings_router.py`：`EDITABLE_SETTINGS` 增加 `ppocrv6_service_url`、`ocr_vl_version`、`ocr_retry_attempts`、`ocr_retry_backoff`

### 2.2 客户端

- [x] `OCRClient` 不再固化 `base_url`；每次调用读 settings
- [x] `_call_layout_parsing` 对 503/504 指数退避重试
- [x] `skipImage` 注释标注 HPS 专用

### 2.3 页数与引擎

- [x] `task_engine`：PDF/Office/CAD 路径读取 pypdf 实际页数并传入 `recognize_pdf`
- [x] `ocr_router.py` / `convert_router.py`：白名单接受 `vl18`，映射到 VL 流程
- [x] `task_engine.py`：`vl18` 由排除法进入 VL 流程（非 `ppocrv6`/`mineru`）；DB 回退值保持 `vl16`

### 2.4 前端与文档

- [x] `UploadArea.vue:59`：展示“PaddleOCR-VL 1.8”，value 保持 `vl16`
- [x] `stores/upload.js:22` 注释
- [x] `ApiGuide.vue:187-188`
- [x] `docs/API.md`、`docs/PaddleOCR API说明文档.md`、`docs/PP-OCRv6部署与API说明.md`、`CLAUDE.md`

**测试**：

- [x] `python -m compileall backend`
- [x] `python -c "import backend.main"`
- [x] 本地 mock 503/504 重试测试
- [x] 195 页 PDF 页数读取测试
- [ ] 审查 + commit + push

**版本**：`1.3.1 → 1.3.2`。

## 步骤 3：71 部署 VL-1.8

- [x] 记录 MinerU 运行状态与恢复命令
- [x] `docker stop mineru-web`（用户已授权测试期间停用）
- [x] 拉取官方镜像（paddleocr3.8-nvidia-gpu）
- [x] 启动 native 单进程：1 页 208.6s，太慢
- [x] 切换到 vLLM 两进程（vllm-server 8118 + 产线 API 5562）
- [x] 确认 `max_num_input_imgs: null`
- [x] `GET /health` → 200
- [x] vLLM 下 1 页 8.7s / 4 页 1.6s / 64 页 19.2s / 195 页 116.1s，`pages=195` 未截断
- [x] 高精度 1 页 10.2s（UI 端到端）
- [x] 记录耗时、页数、显存（vLLM + 产线约 11.7GB）
- [x] 安全审查修复：页数/超时上限、重试总预算
- [x] 记录到 `docs/VL-1.8-部署与测试记录-2026-12-12.md`
- [ ] 审查 + commit + push

**版本**：`1.3.2 → 1.3.3`。

## 步骤 4：UI 端到端

- [x] 19 后端（5560）指向 71:5562
- [x] PDF（4 页，vl18）completed 5.2s
- [x] PDF（1 页，vl16，高精度）completed 10.2s
- [x] 图片（vl18）completed 5.2s
- [x] Office DOCX（vl18）completed 10.2s
- [x] CAD DWG（vl18，ACAD→PDF+DXF→VL，7 页）completed 140.8s
- [x] 记录到测试记录文档
- [ ] 审查 + commit + push

**版本**：`1.3.3 → 1.3.4`（按需）。

## 步骤 5：回滚与收尾

- [x] 演练：停止 VL 容器、恢复 MinerU（healthy v0.10.7），GPU 回到 490 MiB
- [x] 共存验证：vLLM 0.4/16384，先起 VL 再加载 MinerU，合计约 18.3GB；VL 1 页 8.7s
- [x] 08 生产切换：镜像 1.3.5、`.env` 指向 71:5562，`/api/version` = 1.3.5 / VL-1.8
- [x] 08 生产验证：VL 4 页 5.3s、MinerU 1 页 20.2s
- [x] 更新 CHANGELOG / 分析文档的“实测结论”
- [x] 记录 08 切换、回滚命令与显存余量
- [x] 最终审查 + push（安全审查 + 审查代理问题修复）
- [x] 汇总交付

**版本**：`1.3.8 → 1.3.9`（审查修复）。

## 测试记录模板

每个步骤在测试记录文档中追加：

```markdown
### YYYY-MM-DD HH:MM 步骤 N

- 命令：
- 输入：
- 输出/关键日志：
- 结论：通过 / 失败
- 失败处理：
```
