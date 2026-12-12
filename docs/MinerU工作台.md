# MinerU 三栏工作台

本页说明 UI「上传任务」页的三栏工作台，以及 PDF 与 Markdown/JSON 的联动方式。

## 布局

| 区域 | 内容 |
|------|------|
| 左栏（300px） | 上传/新建任务、任务队列（状态、进度、排队） |
| 中栏 | 源文件预览：PDF（pdfjs 连续滚动）或图片 |
| 右栏 | 解析结果：Markdown / JSON；PP-OCRv6 任务额外有「可视化」Tab |

右上角提供「复制 Markdown」和「下载 ZIP」。

## 数据与接口

- 源文件：`GET /api/v1/files/{file_id}/preview`
- 结果文件列表：`GET /api/v1/files/{file_id}/assets`
  - 返回结果目录内 `.json/.md/.txt` 的相对路径，用于定位
    `<文件名>/vlm/structured_content.json`
- 单个结果文件：`GET /api/v1/files/{file_id}/asset?path=<相对路径>`
  - 仅允许读取任务 `result_path` 内的文件（路径穿越拦截）
  - 支持 JSON / Markdown / 图片（`images/...`）

这两个接口只读、沿用现有登录态与用户隔离，不改变 MinerU 侧 API。

## 联动（MinerU 任务）

数据源是 MinerU 4.4.4 的 `structured_content.json`：

- `pages[]`：每页 `page_idx`；
- `blocks[]`：`type`、`bbox`（相对页面 0–1）、`content`（Markdown）、
  `image_source`（图片相对路径）、`captions`。

行为：

1. 中栏滚动 → 取视口顶部最近的页 → 右栏滚动到该页第一个块；
2. 右栏滚动 → 取最近块所在页 → 中栏滚到该页；
3. 点击右栏任意块 → PDF 上叠加该块 bbox 高亮框；
4. 点击 PDF 页面 → 右栏定位到该页；
5. Markdown 与 JSON Tab 共用同一联动逻辑；切换 Tab 后自动对齐当前页；
6. 双向同步带 650ms 抑制窗口，避免互相触发抖动。

## 回退与兼容

- 非 MinerU 任务（`vl16` / `ppocrv6`）：右栏回退原有 Markdown/JSON 预览；
- 历史 MinerU 任务若结果目录没有 `structured_content.json`：同样回退为普通 Markdown/JSON；
- PP-OCRv6 的「可视化」文字层 Tab 保留。

## 已知限制

- 旋转页面（`/Rotate`）的 bbox 定位暂按未旋转坐标处理；
- 大文档 PDF 采用懒渲染，但已浏览页的画布会保留，超长文档内存占用随浏览页数增长；
- 公式块暂以原文显示，未接入 KaTeX 渲染。

## 验证

1. 打开 `http://192.168.0.8:5553/` →「上传任务」；
2. 选择引擎 `MinerU`，上传 PDF；
3. 任务完成后：中栏出现 PDF，右栏 Markdown/JSON；
4. 滚动中栏，右栏跟随翻页；点击右栏块，PDF 出现高亮框；
5. 切换 JSON Tab，重复第 4 步。

## 构建与部署（08）

```bash
cd frontend && npm ci && npm run build
docker build --secret id=tproxy_ca,src=/etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem \
  -t paddleocr-ui:latest -f docker/Dockerfile .
cd docker && docker compose up -d
```

- 构建前 `.fonts/` 必须存在（可从旧镜像提取：`/usr/share/fonts/truetype/custom`）；
- 部署前备份镜像：`docker tag paddleocr-ui:latest paddleocr-ui:pre-mineru-ws-YYYYMMDD`；
- 回滚：把备份镜像重新 tag 为 `latest`，再 `docker compose up -d`。
