import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

// Task 4：MinerU 的 0–1000 坐标也可进入 PDF overlay；VL/PP 保持原有像素/四点框联动。
const taskWorkspaceSource = readFileSync(
  fileURLToPath(new URL('../src/views/TaskWorkspace.vue', import.meta.url)),
  'utf8',
)

test('TaskWorkspace 的 PDF_OVERLAY_ENGINES 包含 VL/PP 与 mineru', () => {
  const match = /const PDF_OVERLAY_ENGINES = new Set\(\[([^\]]*)\]\)/.exec(taskWorkspaceSource)
  assert.ok(match, '未找到 PDF_OVERLAY_ENGINES 定义')

  const engines = [...match[1].matchAll(/'([^']+)'/g)].map((item) => item[1])
  assert.deepEqual(engines, ['vl16', 'vl18', 'ppocrv6', 'mineru'])
})

test('TaskWorkspace 仍把同一 scopedPages 交给原文件与结果面板', () => {
  assert.match(taskWorkspaceSource, /prefixBlockKeys\(\s*normalizedResult\.value\.pages/)
  assert.match(taskWorkspaceSource, /:pages="scopedPages"/)
  assert.equal(
    (taskWorkspaceSource.match(/:pages="scopedPages"/g) || []).length,
    2,
    'PDF 与结果面板必须共用同一 scopedPages',
  )
  assert.match(taskWorkspaceSource, /@block-select="onPdfBlockSelect"/)
  assert.match(taskWorkspaceSource, /@block-select="onTextBlockSelect"/)
})
