import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

// Task 1 范围：MinerU 保持普通展示，PDF overlay 只开放 VL/PP。
// Task 4 才允许把 mineru 加入坐标系联动；这里用静态断言防止提前放开。
const taskWorkspaceSource = readFileSync(
  fileURLToPath(new URL('../src/views/TaskWorkspace.vue', import.meta.url)),
  'utf8',
)

test('TaskWorkspace 的 PDF_OVERLAY_ENGINES 只含 VL/PP，不含 mineru', () => {
  const match = /const PDF_OVERLAY_ENGINES = new Set\(\[([^\]]*)\]\)/.exec(taskWorkspaceSource)
  assert.ok(match, '未找到 PDF_OVERLAY_ENGINES 定义')

  const engines = [...match[1].matchAll(/'([^']+)'/g)].map((item) => item[1])
  assert.deepEqual(engines, ['vl16', 'vl18', 'ppocrv6'])
  assert.equal(engines.includes('mineru'), false, 'Task 4 之前不得为 MinerU 开启 overlay')
})
