import assert from 'node:assert/strict'
import test from 'node:test'

import axios from 'axios'
import { createPinia, setActivePinia } from 'pinia'

import { useTaskStore } from '../src/stores/task.js'

function responseFor(taskId, overrides = {}) {
  return {
    data: {
      task: {
        id: taskId,
        input_filename: `source-${taskId}.pdf`,
        status: 'completed',
      },
      result: `result-${taskId}`,
      result_json: `json-${taskId}`,
      ppocr_data: { taskId },
      ...overrides,
    },
  }
}

// 返回可手动 resolve/reject 的 axios.get mock，按 URL 记录 deferred
function mockDeferredGet(t) {
  const pending = new Map()
  t.mock.method(axios, 'get', (url) => new Promise((resolve, reject) => {
    pending.set(url, { resolve, reject })
  }))
  return pending
}

function mockGetByUrl(t, handler) {
  t.mock.method(axios, 'get', (url) => handler(url))
}

function freshStore() {
  setActivePinia(createPinia())
  return useTaskStore()
}

test('快速切换 A→B：迟到的 A 响应不得覆盖 B 的结果与预览', async (t) => {
  const store = freshStore()
  const pending = mockDeferredGet(t)

  const first = store.selectTask('A')
  const second = store.selectTask('B')

  pending.get('/api/v1/tasks/B').resolve(responseFor('B'))
  await second

  // A 的响应迟到，必须被丢弃
  pending.get('/api/v1/tasks/A').resolve(responseFor('A'))
  await first

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.selectedTask.id, 'B')
  assert.equal(store.selectedResult, 'result-B')
  assert.equal(store.selectedResultJson, 'json-B')
  assert.deepEqual(store.selectedPpocrData, { taskId: 'B' })
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/B/preview', type: 'pdf' })
  assert.equal(store.selectionLoading, false)
})

test('selectionLoading 只跟随最新请求，旧请求结束不改变它', async (t) => {
  const store = freshStore()
  const pending = mockDeferredGet(t)

  const first = store.selectTask('A')
  assert.equal(store.selectionLoading, true)

  const second = store.selectTask('B')
  assert.equal(store.selectionLoading, true)

  pending.get('/api/v1/tasks/B').resolve(responseFor('B'))
  await second
  assert.equal(store.selectionLoading, false)

  // 旧请求 A 此时才结束，不应把最近一次选择标记为 loading
  pending.get('/api/v1/tasks/A').resolve(responseFor('A'))
  await first
  assert.equal(store.selectionLoading, false)
})

test('旧请求晚于新请求失败时，不得清空新选中结果', async (t) => {
  const store = freshStore()
  const pending = mockDeferredGet(t)

  const first = store.selectTask('A')
  const second = store.selectTask('B')

  pending.get('/api/v1/tasks/B').resolve(responseFor('B'))
  await second
  pending.get('/api/v1/tasks/A').reject(new Error('stale failure'))
  await first

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.selectedResult, 'result-B')
  assert.equal(store.selectedResultJson, 'json-B')
  assert.equal(store.selectionLoading, false)
})

test('selectTask(null) 清空全部结果、页码与活动块', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async () => responseFor('A'))

  await store.selectTask('A')
  store.setCurrentPage(2, 'pdf')
  store.setActiveBlock('2:1:0', 'text')
  assert.equal(store.selectedResult, 'result-A')

  await store.selectTask(null)

  assert.equal(store.selectedTaskId, null)
  assert.equal(store.selectedTask, null)
  assert.equal(store.selectedResult, '')
  assert.equal(store.selectedResultJson, '')
  assert.equal(store.selectedPpocrData, null)
  assert.equal(store.selectedPreview, null)
  assert.equal(store.currentPage, 1)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, null)
  assert.equal(store.selectionLoading, false)
})

test('removeTask 只清理当前选中任务的全部联动状态', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async () => responseFor('A'))

  await store.selectTask('A')
  store.setCurrentPage(3, 'text')
  store.setActiveBlock('3:0:0', 'text')

  store.removeTask('other-task')
  // 删除非选中任务不影响当前选中
  assert.equal(store.selectedTaskId, 'A')
  assert.equal(store.currentPage, 3)

  store.removeTask('A')
  assert.equal(store.selectedTaskId, null)
  assert.equal(store.selectedTask, null)
  assert.equal(store.selectedResult, '')
  assert.equal(store.selectedResultJson, '')
  assert.equal(store.selectedPpocrData, null)
  assert.equal(store.selectedPreview, null)
  assert.equal(store.currentPage, 1)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, null)
})

test('clearTasks 清空任务列表与全部选中联动状态', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async () => responseFor('A'))

  await store.selectTask('A')
  store.addActiveTask({ id: 'A', status: 'completed', created_at: '2026-01-01T00:00:00Z' })
  store.setCurrentPage(2, 'pdf')
  store.setActiveBlock('2:0:0', 'pdf')

  store.clearTasks()

  assert.deepEqual(store.activeTasks, [])
  assert.equal(store.selectedTaskId, null)
  assert.equal(store.selectedTask, null)
  assert.equal(store.selectedResult, '')
  assert.equal(store.selectedResultJson, '')
  assert.equal(store.selectedPpocrData, null)
  assert.equal(store.selectedPreview, null)
  assert.equal(store.currentPage, 1)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, null)
})

test('clearSelectedTask 使在途请求无法再写状态', async (t) => {
  const store = freshStore()
  const pending = mockDeferredGet(t)

  const inFlight = store.selectTask('A')
  store.clearSelectedTask()
  assert.equal(store.selectionLoading, false)

  pending.get('/api/v1/tasks/A').resolve(responseFor('A'))
  await inFlight

  assert.equal(store.selectedTaskId, null)
  assert.equal(store.selectedResult, '')
  assert.equal(store.selectedResultJson, '')
  assert.equal(store.selectionLoading, false)
})

test('setCurrentPage 非法值不改变状态', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async () => responseFor('A'))
  await store.selectTask('A')
  store.setCurrentPage(2, 'pdf')
  store.setActiveBlock('2:1:0', 'text')

  for (const invalid of [0, -1, 1.5, '3', NaN, null, undefined]) {
    store.setCurrentPage(invalid, 'text')
    assert.equal(store.currentPage, 2)
    assert.equal(store.activeBlockKey, '2:1:0')
    assert.equal(store.syncSource, 'text')
  }
})

test('setCurrentPage 合法翻页清除旧活动块并记录 source', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async () => responseFor('A'))
  await store.selectTask('A')
  store.setActiveBlock('1:0:0', 'text')

  store.setCurrentPage(3, 'pdf')

  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, 'pdf')
})

test('setCurrentPage 同页重复上报保留活动块，仅更新 source', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async () => responseFor('A'))
  await store.selectTask('A')
  store.setCurrentPage(2, 'pdf')
  store.setActiveBlock('2:1:0', 'text')

  store.setCurrentPage(2, 'pdf')

  assert.equal(store.currentPage, 2)
  assert.equal(store.activeBlockKey, '2:1:0')
  assert.equal(store.syncSource, 'pdf')
})

test('setActiveBlock 记录 key 与 source', () => {
  const store = freshStore()

  store.setActiveBlock('2:3:1', 'text')
  assert.equal(store.activeBlockKey, '2:3:1')
  assert.equal(store.syncSource, 'text')

  store.setActiveBlock(null, 'pdf')
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, 'pdf')
})

test('setPdfScale 只接受正数', () => {
  const store = freshStore()

  store.setPdfScale(1.5)
  assert.equal(store.pdfScale, 1.5)

  for (const invalid of [0, -1, NaN, Infinity, '2', null]) {
    store.setPdfScale(invalid)
    assert.equal(store.pdfScale, 1.5)
  }
})

test('setPdfPageSize 只接受有效尺寸，切换任务时清空', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async (url) => responseFor(url.split('/').pop()))

  store.setPdfPageSize({ width: 595.3, height: 841.9 })
  assert.deepEqual(store.pdfPageSize, { width: 595.3, height: 841.9 })

  for (const invalid of [null, {}, { width: 0, height: 10 }, { width: 10, height: NaN }]) {
    store.setPdfPageSize(invalid)
    assert.equal(store.pdfPageSize, null)
  }

  store.setPdfPageSize({ width: 600, height: 800 })
  await store.selectTask('B')
  assert.equal(store.pdfPageSize, null)
})

test('请求失败时清空旧结果并结束 loading，不残留串数据', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async (url) => {
    if (url.endsWith('/A')) return responseFor('A')
    throw new Error('network down')
  })

  await store.selectTask('A')
  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.selectedResultJson, 'json-A')
  assert.deepEqual(store.selectedPpocrData, { taskId: 'A' })

  await store.selectTask('B')

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.selectedTask, null)
  assert.equal(store.selectedResult, '')
  assert.equal(store.selectedResultJson, '')
  assert.equal(store.selectedPpocrData, null)
  assert.equal(store.selectedPreview, null)
  assert.equal(store.currentPage, 1)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.selectionLoading, false)
})

test('新选择会重置页码、活动块与同步来源', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async (url) => responseFor(url.split('/').pop()))

  await store.selectTask('A')
  store.setCurrentPage(4, 'pdf')
  store.setActiveBlock('4:0:0', 'pdf')

  await store.selectTask('B')

  assert.equal(store.currentPage, 1)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, null)
  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.selectedResult, 'result-B')
})

test('同任务完成刷新保留阅读视图，且刷新期间不闪空', async (t) => {
  const store = freshStore()
  let refreshResolve = null
  let callCount = 0
  t.mock.method(axios, 'get', () => {
    callCount += 1
    if (callCount === 1) return Promise.resolve(responseFor('A'))
    return new Promise((resolve) => { refreshResolve = resolve })
  })

  await store.selectTask('A')
  store.setCurrentPage(3, 'pdf')
  store.setActiveBlock('3:1:0', 'text')

  const refresh = store.selectTask('A', { preserveView: true })
  // 刷新在途时保留旧结果和阅读视图，避免结果区闪烁
  assert.equal(store.selectedTask.id, 'A')
  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, '3:1:0')
  assert.equal(store.selectionLoading, false)

  refreshResolve(responseFor('A', { result: 'result-A-fresh' }))
  await refresh

  assert.equal(store.selectedResult, 'result-A-fresh')
  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, '3:1:0')
})

test('updateTaskProgress 完成同任务时保留页码与活动块', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async () => responseFor('A', { result: 'result-A-fresh' }))

  await store.selectTask('A')
  store.addActiveTask({ id: 'A', status: 'processing', created_at: '2026-01-01T00:00:00Z' })
  store.setCurrentPage(5, 'pdf')
  store.setActiveBlock('5:2:0', 'text')

  store.updateTaskProgress('A', { status: 'completed', processing_time: 12 })
  await new Promise((resolve) => setTimeout(resolve, 0))

  assert.equal(store.selectedTask.status, 'completed')
  assert.equal(store.selectedResult, 'result-A-fresh')
  assert.equal(store.currentPage, 5)
  assert.equal(store.activeBlockKey, '5:2:0')
})

test('preserveView 只对同一任务生效，切换新任务仍重置阅读视图', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async (url) => responseFor(url.split('/').pop()))

  await store.selectTask('A')
  store.setCurrentPage(4, 'pdf')
  store.setActiveBlock('4:0:0', 'pdf')

  await store.selectTask('B', { preserveView: true })

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.currentPage, 1)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, null)
})
