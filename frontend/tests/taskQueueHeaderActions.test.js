import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'
import { createPinia, setActivePinia } from 'pinia'

import { useTaskStore } from '../src/stores/task.js'

const read = (rel) => readFileSync(fileURLToPath(new URL(`../src/${rel}`, import.meta.url)), 'utf8')
const queuePane = read('components/QueuePane.vue')
const queue = read('components/TaskQueue.vue')
const mainView = read('views/MainView.vue')
const css = read('style.css')

test('任务队列标题行包含文件管理/打包下载/删除选择/清空四个图标按钮', () => {
  const header = queuePane.slice(
    queuePane.indexOf('<header class="ocr-pane-header">'),
    queuePane.indexOf('<div class="ocr-pane-body ocr-queue-pane-body">'),
  )
  for (const [label, icon, handler] of [
    ['文件管理', 'FolderOpened', "emit\\('open-files'\\)"],
    ['打包下载', 'Download', 'batchDownloadSelected'],
    ['删除选择', 'Delete', 'deleteSelected'],
    ['清空', 'DeleteFilled', 'clearAllTasks'],
  ]) {
    assert.match(header, new RegExp(`:?aria-label="[^"]*${label}`), `缺少 ${label} 按钮`)
    assert.match(header, new RegExp(`<${icon} />`), `${label} 应使用 ${icon} 图标`)
    assert.match(header, new RegExp(`@click="${handler}"`), `${label} 应调用 ${handler}`)
  }
  assert.match(header, /class="ocr-pane-action-btn"/)
  assert.match(css, /\.ocr-pane-action-btn\s*\{/)
  assert.match(css, /\.ocr-pane-action-btn:disabled\s*\{/)
})

test('TaskQueue 选择状态提升到 task store，旧批量下拉已移除', () => {
  assert.match(queue, /taskStore\.queueSelectedIds/)
  assert.match(queue, /taskStore\.toggleQueueSelection/)
  assert.match(queue, /taskStore\.setQueueSelection/)
  assert.match(queue, /taskStore\.clearQueueSelection/)
  assert.ok(!queue.includes('const selectedIds = ref('))
  assert.ok(!queue.includes('ocr-queue-actions'))
  assert.ok(!queue.includes('handleBatchCommand'))
})

test('文件管理按钮通过 open-files 事件切换主标签页', () => {
  assert.match(queuePane, /defineEmits\(\['toggle', 'open-files'\]\)/)
  assert.match(queuePane, /@click="emit\('open-files'\)"/)
  assert.match(mainView, /<QueuePane[^>]*@open-files="activeTab = 'files'"/)
  assert.equal(/<TaskWorkspace[^>]*@open-files=/.test(mainView), false)
})

test('标题行动作复用现有下载/删除/清空接口与确认框', () => {
  assert.match(queuePane, /fileStore\.batchDownload\(\[\.\.\.selectedQueueIds\.value\]\)/)
  assert.match(queuePane, /axios\.delete\(`\/api\/v1\/files\/\$\{id\}`\)/)
  assert.match(queuePane, /axios\.post\('\/api\/v1\/admin\/clear-tasks'\)/)
  assert.match(queuePane, /axios\.delete\('\/api\/v1\/files'\)/)
  assert.match(queuePane, /ElMessageBox\.confirm/)
})

test('task store 维护队列选择并在删除/清空后裁剪', () => {
  setActivePinia(createPinia())
  const store = useTaskStore()
  store.activeTasks = [
    { id: 1, status: 'completed' },
    { id: 2, status: 'completed' },
    { id: 3, status: 'failed' },
  ]
  store.toggleQueueSelection(1, true)
  store.toggleQueueSelection(2, true)
  store.toggleQueueSelection(1, true) // 重复勾选不重复添加
  assert.deepEqual(store.queueSelectedIds, [1, 2])
  store.toggleQueueSelection(2, false)
  assert.deepEqual(store.queueSelectedIds, [1])
  store.setQueueSelection([1, 3, 99, 1])
  assert.deepEqual(store.queueSelectedIds, [1, 3])
  store.removeTask(1)
  assert.deepEqual(store.queueSelectedIds, [3])
  store.clearQueueSelection()
  assert.deepEqual(store.queueSelectedIds, [])
  store.setQueueSelection([2, 3])
  store.clearTasks()
  assert.deepEqual(store.queueSelectedIds, [])
})
