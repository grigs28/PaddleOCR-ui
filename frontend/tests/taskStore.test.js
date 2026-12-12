import assert from 'node:assert/strict'
import test from 'node:test'

import axios from 'axios'
import { createPinia, setActivePinia } from 'pinia'

import { useTaskStore } from '../src/stores/task.js'

const flush = () => new Promise((resolve) => setTimeout(resolve, 0))

// 详情端点是 /tasks/{id}，结果端点是 /tasks/{id}/result，列表是 /tasks
function parseTaskUrl(url) {
  if (url === '/api/v1/tasks') return { id: null, kind: 'list' }
  const match = /^\/api\/v1\/tasks\/([^/?]+)(\/result)?$/.exec(url)
  if (!match) return null
  return { id: match[1], kind: match[2] ? 'result' : 'meta' }
}

function metaResponseFor(taskId, taskOverrides = {}, dataOverrides = {}) {
  return {
    data: {
      task: {
        id: taskId,
        input_filename: `source-${taskId}.pdf`,
        status: 'completed',
        engine: 'vl16',
        ...taskOverrides,
      },
      result: '',
      result_json: '',
      ppocr_data: null,
      ...dataOverrides,
    },
  }
}

function resultResponseFor(taskId, overrides = {}) {
  return {
    data: {
      result: `result-${taskId}`,
      result_json: `json-${taskId}`,
      ppocr_data: { taskId },
      ...overrides,
    },
  }
}

// 可手动 resolve/reject 的 axios.get mock；按 "{taskId}:{meta|result}" 记录 deferred
function mockDeferredGet(t) {
  const pending = new Map()
  const calls = []
  t.mock.method(axios, 'get', (url, config = {}) => {
    const parsed = parseTaskUrl(url)
    calls.push({ url, config, parsed })
    return new Promise((resolve, reject) => {
      if (!parsed) {
        reject(new Error(`unexpected url: ${url}`))
        return
      }
      pending.set(`${parsed.id}:${parsed.kind}`, { resolve, reject })
    })
  })
  return { pending, calls }
}

function mockGetByUrl(t, handler) {
  t.mock.method(axios, 'get', (url, config = {}) => handler(parseTaskUrl(url), config, url))
}

function defaultHandler() {
  return async ({ id, kind }) => (kind === 'result' ? resultResponseFor(id) : metaResponseFor(id))
}

function freshStore() {
  setActivePinia(createPinia())
  return useTaskStore()
}

test('快速切换 A→B：迟到的 A 响应不得覆盖 B 的结果与预览', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)

  const first = store.selectTask('A')
  const second = store.selectTask('B')

  pending.get('B:meta').resolve(metaResponseFor('B'))
  pending.get('B:result').resolve(resultResponseFor('B'))
  await second

  // A 的响应迟到，必须被丢弃
  pending.get('A:meta').resolve(metaResponseFor('A'))
  pending.get('A:result').resolve(resultResponseFor('A'))
  await first

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.selectedTask.id, 'B')
  assert.equal(store.selectedResult, 'result-B')
  assert.equal(store.selectedResultJson, 'json-B')
  assert.deepEqual(store.selectedPpocrData, { taskId: 'B' })
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/B/preview', type: 'pdf' })
  assert.equal(store.selectionLoading, false)
  assert.equal(store.resultLoading, false)
})

test('selectionLoading 只跟随元数据请求，结果请求不改变它', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)

  const first = store.selectTask('A')
  assert.equal(store.selectionLoading, true)

  const second = store.selectTask('B')
  assert.equal(store.selectionLoading, true)

  // 结果先返回，但元数据仍在途：selectionLoading 必须保持 true
  pending.get('B:result').resolve(resultResponseFor('B'))
  await flush()
  assert.equal(store.resultLoading, false)
  assert.equal(store.selectionLoading, true)

  pending.get('B:meta').resolve(metaResponseFor('B'))
  await flush()
  assert.equal(store.selectionLoading, false)

  // 旧请求 A 此时才结束，不应把最近一次选择标记为 loading
  pending.get('A:meta').resolve(metaResponseFor('A'))
  pending.get('A:result').resolve(resultResponseFor('A'))
  await first
  assert.equal(store.selectionLoading, false)
  await second
})

test('旧请求晚于新请求失败时，不得清空新选中结果', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)

  const first = store.selectTask('A')
  const second = store.selectTask('B')

  pending.get('B:meta').resolve(metaResponseFor('B'))
  pending.get('B:result').resolve(resultResponseFor('B'))
  await second
  pending.get('A:meta').reject(new Error('stale failure'))
  pending.get('A:result').reject(new Error('stale failure'))
  await first

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.selectedResult, 'result-B')
  assert.equal(store.selectedResultJson, 'json-B')
  assert.equal(store.selectionLoading, false)
  assert.equal(store.resultError, '')
})

test('selectTask(null) 清空全部结果、页码与活动块', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, defaultHandler())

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
  assert.equal(store.resultLoading, false)
  assert.equal(store.resultError, '')
})

test('removeTask 只清理当前选中任务的全部联动状态', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, defaultHandler())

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
  mockGetByUrl(t, defaultHandler())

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

test('clearSelectedTask 中止在途请求且迟到响应无法再写状态', async (t) => {
  const store = freshStore()
  const { pending, calls } = mockDeferredGet(t)

  const inFlight = store.selectTask('A')
  store.clearSelectedTask()
  assert.equal(store.selectionLoading, false)
  assert.equal(store.resultLoading, false)
  // 元数据与结果两个请求都必须被 abort
  const taskCalls = calls.filter((call) => call.parsed?.id === 'A')
  assert.equal(taskCalls.length, 2)
  assert.ok(taskCalls.every((call) => call.config.signal?.aborted))

  pending.get('A:meta').resolve(metaResponseFor('A'))
  pending.get('A:result').resolve(resultResponseFor('A'))
  await inFlight

  assert.equal(store.selectedTaskId, null)
  assert.equal(store.selectedResult, '')
  assert.equal(store.selectedResultJson, '')
  assert.equal(store.selectionLoading, false)
  assert.equal(store.resultLoading, false)
})

test('setCurrentPage 非法值不改变状态', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, defaultHandler())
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
  mockGetByUrl(t, defaultHandler())
  await store.selectTask('A')
  store.setActiveBlock('1:0:0', 'text')

  store.setCurrentPage(3, 'pdf')

  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, 'pdf')
})

test('setCurrentPage 同页重复上报保留活动块，仅更新 source', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, defaultHandler())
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
  mockGetByUrl(t, defaultHandler())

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
  mockGetByUrl(t, async ({ id, kind }) => {
    if (id === 'A') {
      return kind === 'result' ? resultResponseFor('A') : metaResponseFor('A')
    }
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
  assert.equal(store.resultLoading, false)
})

test('新选择会重置页码、活动块与同步来源', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, defaultHandler())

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
  let phase = 1
  let refresh = null
  mockGetByUrl(t, ({ id, kind }) => {
    if (phase === 1) {
      return kind === 'result' ? resultResponseFor(id) : metaResponseFor(id)
    }
    return new Promise((resolve, reject) => {
      refresh = refresh || {}
      refresh[kind] = { resolve, reject }
    })
  })

  await store.selectTask('A')
  store.setCurrentPage(3, 'pdf')
  store.setActiveBlock('3:1:0', 'text')

  phase = 2
  const pendingRefresh = store.selectTask('A', { preserveView: true })
  // 刷新在途时保留旧结果和阅读视图，避免结果区闪烁；selectionLoading 只表示元数据
  assert.equal(store.selectedTask.id, 'A')
  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, '3:1:0')
  assert.equal(store.selectionLoading, false)
  assert.equal(store.resultLoading, true)

  refresh.meta.resolve(metaResponseFor('A'))
  refresh.result.resolve(resultResponseFor('A', { result: 'result-A-fresh' }))
  await pendingRefresh

  assert.equal(store.selectedResult, 'result-A-fresh')
  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, '3:1:0')
  assert.equal(store.resultLoading, false)
})

test('updateTaskProgress 完成同任务时保留页码与活动块', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async ({ id, kind }) => (
    kind === 'result'
      ? resultResponseFor(id, { result: 'result-A-fresh' })
      : metaResponseFor(id)
  ))

  await store.selectTask('A')
  store.addActiveTask({ id: 'A', status: 'processing', created_at: '2026-01-01T00:00:00Z' })
  store.setCurrentPage(5, 'pdf')
  store.setActiveBlock('5:2:0', 'text')

  store.updateTaskProgress('A', { status: 'completed', processing_time: 12 })
  await flush()

  assert.equal(store.selectedTask.status, 'completed')
  assert.equal(store.selectedResult, 'result-A-fresh')
  assert.equal(store.currentPage, 5)
  assert.equal(store.activeBlockKey, '5:2:0')
})

test('preserveView 只对同一任务生效，切换新任务仍重置阅读视图', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, defaultHandler())

  await store.selectTask('A')
  store.setCurrentPage(4, 'pdf')
  store.setActiveBlock('4:0:0', 'pdf')

  await store.selectTask('B', { preserveView: true })

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.currentPage, 1)
  assert.equal(store.activeBlockKey, null)
  assert.equal(store.syncSource, null)
})

test('重结果未返回时，activeTasks 元数据与原文件预览已就绪', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)
  store.activeTasks = [{
    id: 'A',
    input_filename: 'source-A.pdf',
    status: 'completed',
    engine: 'vl16',
    created_at: '2026-01-01T00:00:00Z',
  }]

  const pendingSelection = store.selectTask('A')
  // selectTask 尚未 await，重结果也未 resolve，但预览已可渲染
  assert.equal(store.selectedTask.id, 'A')
  assert.equal(store.selectedTask.input_filename, 'source-A.pdf')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'pdf' })
  assert.equal(store.selectedResult, '')
  assert.equal(store.selectionLoading, true)
  assert.equal(store.resultLoading, true)

  store.setCurrentPage(3, 'pdf')
  store.setActiveBlock('3:1:0', 'text')

  pending.get('A:meta').resolve(metaResponseFor('A'))
  await flush()
  assert.equal(store.selectionLoading, false)
  assert.equal(store.selectedResult, '')
  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, '3:1:0')

  pending.get('A:result').resolve(resultResponseFor('A'))
  await pendingSelection

  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.selectedResultJson, 'json-A')
  assert.deepEqual(store.selectedPpocrData, { taskId: 'A' })
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'pdf' })
  // 结果到达不得改动阅读状态
  assert.equal(store.currentPage, 3)
  assert.equal(store.activeBlockKey, '3:1:0')
})

test('activeTasks 为空时，元数据到达立即构建预览，不等重结果', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)

  const pendingSelection = store.selectTask('A')
  assert.equal(store.selectedPreview, null)

  pending.get('A:meta').resolve(metaResponseFor('A'))
  await flush()

  // 结果仍未 resolve，但轻量元数据已足以渲染原文件
  assert.equal(store.resultLoading, true)
  assert.equal(store.selectedTask.id, 'A')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'pdf' })

  pending.get('A:result').resolve(resultResponseFor('A'))
  await pendingSelection
  assert.equal(store.selectedResult, 'result-A')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'pdf' })
})

test('结果先到、元数据后到：轻量响应只写 task，不覆盖结果', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)

  const pendingSelection = store.selectTask('A')

  pending.get('A:result').resolve(resultResponseFor('A'))
  await flush()
  assert.equal(store.resultLoading, false)
  assert.equal(store.selectionLoading, true)
  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.selectedResultJson, 'json-A')
  assert.deepEqual(store.selectedPpocrData, { taskId: 'A' })

  // 轻量响应即使携带 result 字段也必须被忽略，只写 task
  pending.get('A:meta').resolve(metaResponseFor(
    'A',
    { status: 'completed' },
    { result: 'meta-leak', result_json: 'meta-json-leak', ppocr_data: { leak: true } },
  ))
  await pendingSelection

  assert.equal(store.selectedTask.id, 'A')
  assert.equal(store.selectedTask.status, 'completed')
  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.selectedResultJson, 'json-A')
  assert.deepEqual(store.selectedPpocrData, { taskId: 'A' })
})

test('结果响应只写结果字段，不改 task、预览与阅读状态', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)
  store.activeTasks = [{
    id: 'A',
    input_filename: 'source-A.pdf',
    status: 'processing',
    engine: 'vl16',
    created_at: '2026-01-01T00:00:00Z',
  }]
  const pendingSelection = store.selectTask('A')
  pending.get('A:meta').resolve(metaResponseFor('A', { status: 'completed' }))
  await flush()

  store.setCurrentPage(2, 'pdf')
  store.setActiveBlock('2:0:0', 'text')

  // 结果响应夹带 task 字段也必须被忽略
  pending.get('A:result').resolve({
    data: {
      task: { id: 'A', input_filename: 'other.docx', status: 'failed' },
      result: 'result-A',
      result_json: 'json-A',
      ppocr_data: { taskId: 'A' },
    },
  })
  await pendingSelection

  assert.equal(store.selectedTask.status, 'completed')
  assert.equal(store.selectedTask.input_filename, 'source-A.pdf')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'pdf' })
  assert.equal(store.currentPage, 2)
  assert.equal(store.activeBlockKey, '2:0:0')
  assert.equal(store.resultError, '')
})

test('结果失败只标记结果错误，不清原文件且保留阅读状态', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)
  store.activeTasks = [{
    id: 'A',
    input_filename: 'source-A.pdf',
    status: 'completed',
    engine: 'vl16',
    created_at: '2026-01-01T00:00:00Z',
  }]
  const pendingSelection = store.selectTask('A')
  pending.get('A:meta').resolve(metaResponseFor('A'))
  await flush()

  store.setCurrentPage(2, 'pdf')
  store.setActiveBlock('2:0:0', 'pdf')
  pending.get('A:result').reject(new Error('result 500'))
  await pendingSelection

  assert.equal(store.selectedTask.id, 'A')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'pdf' })
  assert.equal(store.selectedResult, '')
  assert.equal(store.resultError, '结果加载失败')
  assert.equal(store.resultLoading, false)
  assert.equal(store.currentPage, 2)
  assert.equal(store.activeBlockKey, '2:0:0')
})

test('A→B 快速切换会 abort A 的两个在途请求，且迟到的 A 不覆盖 B', async (t) => {
  const store = freshStore()
  const { pending, calls } = mockDeferredGet(t)

  const first = store.selectTask('A')
  const second = store.selectTask('B')

  const aCalls = calls.filter((call) => call.parsed?.id === 'A')
  assert.equal(aCalls.length, 2)
  assert.ok(aCalls.every((call) => call.config.signal?.aborted), 'A 的请求必须被 abort')
  const bCalls = calls.filter((call) => call.parsed?.id === 'B')
  assert.equal(bCalls.length, 2)
  assert.ok(bCalls.every((call) => !call.config.signal?.aborted), 'B 的请求不得被误取消')

  pending.get('B:meta').resolve(metaResponseFor('B'))
  pending.get('B:result').resolve(resultResponseFor('B'))
  await second

  pending.get('A:meta').resolve(metaResponseFor('A'))
  pending.get('A:result').resolve(resultResponseFor('A'))
  await first

  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.selectedTask.id, 'B')
  assert.equal(store.selectedResult, 'result-B')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/B/preview', type: 'pdf' })
})

test('工作区重挂载 restoreFromApi 恢复未完成结果并保留阅读状态', async (t) => {
  const store = freshStore()
  // 模拟工作区卸载后仍保留的选中态：元数据与预览在，结果为空
  store.selectedTaskId = 'A'
  store.selectedTask = {
    id: 'A',
    input_filename: 'source-A.pdf',
    status: 'completed',
    engine: 'vl16',
  }
  store.selectedPreview = { url: '/api/v1/files/A/preview', type: 'pdf' }
  store.currentPage = 4
  store.activeBlockKey = '4:0:0'

  const kinds = []
  mockGetByUrl(t, async ({ id, kind }) => {
    kinds.push(kind)
    if (kind === 'list') {
      return {
        data: {
          tasks: [{
            id: 'A',
            input_filename: 'source-A.pdf',
            status: 'completed',
            engine: 'vl16',
            created_at: '2026-01-01T00:00:00Z',
          }],
        },
      }
    }
    if (kind === 'result') return resultResponseFor('A')
    return metaResponseFor('A')
  })

  await store.restoreFromApi()

  assert.deepEqual(kinds, ['list', 'meta', 'result'])
  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.selectedResultJson, 'json-A')
  assert.deepEqual(store.selectedPpocrData, { taskId: 'A' })
  assert.equal(store.currentPage, 4)
  assert.equal(store.activeBlockKey, '4:0:0')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'pdf' })
})

test('restoreFromApi 在无选中任务时选中第一个任务', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async ({ id, kind }) => {
    if (kind === 'list') {
      return {
        data: {
          tasks: [{
            id: 'A',
            input_filename: 'source-A.pdf',
            status: 'completed',
            engine: 'vl16',
            created_at: '2026-01-01T00:00:00Z',
          }],
        },
      }
    }
    return kind === 'result' ? resultResponseFor(id) : metaResponseFor(id)
  })

  await store.restoreFromApi()

  assert.equal(store.selectedTaskId, 'A')
  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.selectedTask.id, 'A')
})

// ---- Task 2：DOC/DOCX office 预览状态、ensure 与有界轮询 ----

const flushMicro = () => new Promise((resolve) => setImmediate(resolve))

function officeGetHandler(overrides = {}) {
  return async (parsed, config, url) => {
    if (url === '/api/v1/tasks') {
      return { data: { tasks: overrides.tasks || [] } }
    }
    const office = /^\/api\/v1\/files\/([^/?]+)\/preview\/status$/.exec(url)
    if (office) {
      const seq = overrides.statusSequence || []
      const next = seq.length > 1 ? seq.shift() : seq[0] || { status: 'running' }
      return { data: next }
    }
    return parsed.kind === 'result'
      ? resultResponseFor(parsed.id)
      : metaResponseFor(parsed.id, { input_filename: overrides.filename || 'report.docx' })
  }
}

function mockOfficePost(t, handler) {
  const calls = []
  t.mock.method(axios, 'post', (url, body, config) => {
    calls.push({ url, body, config })
    return handler(url, body, config)
  })
  return calls
}

function mockOfficeTimers(t) {
  const timers = []
  const realSetTimeout = globalThis.setTimeout
  t.mock.method(globalThis, 'setTimeout', (fn, ms) => {
    if (!ms) return realSetTimeout(fn, ms)
    timers.push(fn)
    return 1000 + timers.length
  })
  t.mock.method(globalThis, 'clearTimeout', () => {})
  return timers
}

test('DOCX 选中后建立 office 预览，ensure 后台进行且不阻塞识别结果', async (t) => {
  const store = freshStore()
  const { pending } = mockDeferredGet(t)
  store.activeTasks = [{
    id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16',
    created_at: '2026-01-01T00:00:00Z',
  }]
  const posts = mockOfficePost(t, () => new Promise(() => {}))

  const selection = store.selectTask('A')
  // ensure 尚未返回，但原文件预览类型已可渲染，结果请求也未被阻塞
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'office' })
  assert.equal(store.officePreview.status, 'running')
  assert.equal(store.officePreview.taskId, 'A')
  assert.equal(posts.length, 1)
  assert.equal(posts[0].url, '/api/v1/files/A/preview/ensure')

  pending.get('A:meta').resolve(metaResponseFor('A', { input_filename: 'report.docx' }))
  pending.get('A:result').resolve(resultResponseFor('A'))
  await selection

  assert.equal(store.selectedResult, 'result-A')
  assert.equal(store.officePreview.status, 'running')
})

test('A→B 快速切换：迟到的 A ensure 响应不得覆盖 B 的 office 状态', async (t) => {
  const store = freshStore()
  mockGetByUrl(t, async (parsed) => (
    parsed.kind === 'result'
      ? resultResponseFor(parsed.id, { result: `result-${parsed.id}` })
      : metaResponseFor(parsed.id, { input_filename: `report-${parsed.id}.docx` })
  ))
  const deferred = new Map()
  mockOfficePost(t, (url) => new Promise((resolve, reject) => deferred.set(url, { resolve, reject })))
  store.activeTasks = [
    { id: 'A', input_filename: 'report-A.docx', status: 'completed', engine: 'vl16' },
    { id: 'B', input_filename: 'report-B.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  assert.equal(store.officePreview.taskId, 'A')
  await store.selectTask('B')
  assert.equal(store.officePreview.taskId, 'B')
  assert.equal(store.officePreview.status, 'running')

  // A 的 ensure 迟到返回 ready，必须被任务归属与序号挡住
  deferred.get('/api/v1/files/A/preview/ensure').resolve({ data: { status: 'ready' } })
  await flushMicro()
  assert.equal(store.officePreview.taskId, 'B')
  assert.equal(store.officePreview.status, 'running')
  assert.equal(store.selectedPreview.url, '/api/v1/files/B/preview')

  deferred.get('/api/v1/files/B/preview/ensure').resolve({ data: { status: 'ready' } })
  await flushMicro()
  assert.equal(store.officePreview.status, 'ready')
})

test('office running 时有界轮询，ready 后停止并复用 PDF 预览 URL', async (t) => {
  const store = freshStore()
  const timers = mockOfficeTimers(t)
  mockGetByUrl(t, officeGetHandler({
    tasks: [{ id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' }],
    statusSequence: [{ status: 'running' }, { status: 'ready' }],
  }))
  mockOfficePost(t, async () => ({ data: { status: 'running' } }))
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()
  assert.equal(store.officePreview.status, 'running')
  assert.equal(timers.length, 1, 'running 后必须安排一次轮询')

  timers.shift()()
  await flushMicro()
  assert.equal(store.officePreview.status, 'running')
  assert.equal(timers.length, 1, '仍在转换时需要继续轮询')

  timers.shift()()
  await flushMicro()
  assert.equal(store.officePreview.status, 'ready')
  assert.equal(store.selectedPreview.url, '/api/v1/files/A/preview')
  assert.equal(store._officePollTimer, null, 'ready 后不得继续轮询')
})

test('office 轮询有上限，超时进入 failed 而不是无限轮询', async (t) => {
  const store = freshStore()
  const timers = mockOfficeTimers(t)
  mockGetByUrl(t, officeGetHandler({ statusSequence: [{ status: 'running' }] }))
  mockOfficePost(t, async () => ({ data: { status: 'running' } }))
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()
  for (let i = 0; i < 200 && timers.length; i += 1) {
    timers.shift()()
    await flushMicro()
  }

  assert.equal(store.officePreview.status, 'failed')
  assert.equal(store.officePreview.error, 'timeout')
  assert.equal(store._officePollTimer, null)
  assert.equal(timers.length, 0, '达到上限后不得再安排轮询')
})

test('stopOfficePolling 清理定时器，restoreFromApi 对 running 状态重新 ensure', async (t) => {
  const store = freshStore()
  mockOfficeTimers(t)
  mockGetByUrl(t, officeGetHandler({
    tasks: [{ id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' }],
  }))
  const posts = mockOfficePost(t, async () => ({ data: { status: 'running' } }))
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()
  assert.ok(store._officePollTimer != null)

  store.stopOfficePolling()
  assert.equal(store._officePollTimer, null)

  // 工作区卸载后重新挂载：选中态仍在，结果已有；running 预览必须恢复 ensure
  store.selectedTaskId = 'A'
  store.selectedTask = { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' }
  store.selectedPreview = { url: '/api/v1/files/A/preview', type: 'office' }
  store.selectedResult = 'result-A'
  store.officePreview = { taskId: 'A', status: 'running', error: '' }

  const before = posts.length
  await store.restoreFromApi()
  await flushMicro()
  assert.equal(posts.length, before + 1, 'restore 必须重新 ensure')
})

test('ensure 失败进入 failed，retryOfficePreview 可重试', async (t) => {
  const store = freshStore()
  mockOfficeTimers(t)
  mockGetByUrl(t, officeGetHandler())
  let attempt = 0
  const posts = mockOfficePost(t, async () => {
    attempt += 1
    return attempt === 1
      ? { data: { status: 'failed', error: 'convert_failed' } }
      : { data: { status: 'running' } }
  })
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()
  assert.equal(store.officePreview.status, 'failed')
  assert.equal(store.officePreview.error, 'convert_failed')

  await store.retryOfficePreview()
  await flushMicro()
  assert.equal(store.officePreview.status, 'running')
  assert.equal(posts.length, 2)
})

test('ensure 返回 ready 时直接复用 PdfViewer 的 preview URL', async (t) => {
  const store = freshStore()
  mockOfficeTimers(t)
  mockGetByUrl(t, officeGetHandler())
  mockOfficePost(t, async () => ({ data: { status: 'ready' } }))
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()

  assert.equal(store.officePreview.status, 'ready')
  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'office' })
  assert.equal(store._officePollTimer, null)
})

test('工作区卸载后，在途 status 响应不得重新安排轮询', async (t) => {
  const store = freshStore()
  const timers = mockOfficeTimers(t)
  let resolveStatus = null
  mockGetByUrl(t, async (parsed, config, url) => {
    if (url === '/api/v1/tasks') {
      return {
        data: {
          tasks: [{ id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' }],
        },
      }
    }
    if (/^\/api\/v1\/files\/A\/preview\/status$/.test(url)) {
      return new Promise((resolve) => { resolveStatus = resolve })
    }
    return parsed.kind === 'result'
      ? resultResponseFor(parsed.id)
      : metaResponseFor(parsed.id, { input_filename: 'report.docx' })
  })
  mockOfficePost(t, async () => ({ data: { status: 'running' } }))
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()
  assert.equal(timers.length, 1)

  timers.shift()()
  await flushMicro()
  assert.ok(resolveStatus, 'status 请求应已在途')

  store.stopOfficePolling()
  resolveStatus({ data: { status: 'running' } })
  await flushMicro()

  assert.equal(store.officePreview.status, 'running')
  assert.equal(store._officePollTimer, null)
  assert.equal(timers.length, 0, '卸载后不得重新安排轮询')
})

test('未完成 DOCX 不 ensure，提示任务完成后可预览', async (t) => {
  const store = freshStore()
  mockOfficeTimers(t)
  mockGetByUrl(t, async (parsed) => {
    if (parsed.kind === 'result') return resultResponseFor(parsed.id)
    return metaResponseFor(parsed.id, { input_filename: 'report.docx', status: 'processing' })
  })
  const posts = mockOfficePost(t, async () => ({ data: { status: 'running' } }))
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'processing', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()

  assert.deepEqual(store.selectedPreview, { url: '/api/v1/files/A/preview', type: 'office' })
  assert.equal(store.officePreview.status, 'idle')
  assert.equal(store.officePreview.error, 'task_not_completed')
  assert.equal(posts.length, 0, '未完成任务不得调用 ensure')
})

test('restoreFromApi 刷新 processing DOCX 元数据并在完成后 ensure', async (t) => {
  const store = freshStore()
  mockOfficeTimers(t)
  store.selectedTaskId = 'A'
  store.selectedTask = {
    id: 'A', input_filename: 'report.docx', status: 'processing', engine: 'vl16',
  }
  store.selectedPreview = { url: '/api/v1/files/A/preview', type: 'office' }
  store.officePreview = { taskId: 'A', status: 'idle', error: 'task_not_completed' }
  store.currentPage = 4
  store.activeBlockKey = '4:0:0'
  const kinds = []
  mockGetByUrl(t, async (parsed) => {
    kinds.push(parsed.kind)
    if (parsed.kind === 'list') {
      return {
        data: {
          tasks: [{
            id: 'A', input_filename: 'report.docx', status: 'completed',
            engine: 'vl16', created_at: '2026-01-01T00:00:00Z',
          }],
        },
      }
    }
    if (parsed.kind === 'result') return resultResponseFor('A')
    return metaResponseFor('A', { input_filename: 'report.docx', status: 'completed' })
  })
  const posts = mockOfficePost(t, async () => ({ data: { status: 'running' } }))

  await store.restoreFromApi()
  await flushMicro()

  assert.ok(kinds.includes('meta'), '恢复必须刷新元数据')
  assert.equal(store.selectedTask.status, 'completed')
  assert.equal(posts.length, 1, '刷新为 completed 后必须 ensure')
  assert.equal(store.officePreview.status, 'running')
  assert.equal(store.currentPage, 4, '刷新元数据不得重置阅读状态')
  assert.equal(store.activeBlockKey, '4:0:0')
})

test('ensure 未 resolve 时卸载再恢复，响应 running 后正常轮询到 ready', async (t) => {
  const store = freshStore()
  const timers = mockOfficeTimers(t)
  mockGetByUrl(t, officeGetHandler({
    tasks: [{ id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' }],
    statusSequence: [{ status: 'running' }, { status: 'ready' }],
  }))
  let resolveEnsure = null
  const posts = mockOfficePost(t, () => new Promise((resolve) => { resolveEnsure = resolve }))
  store.activeTasks = [
    { id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16' },
  ]

  await store.selectTask('A')
  await flushMicro()
  assert.equal(posts.length, 1)
  assert.ok(resolveEnsure, 'ensure 应处于在途状态')

  // 卸载：暂停轮询；随后工作区恢复（元数据刷新）
  store.stopOfficePolling()
  await store.restoreFromApi()
  await flushMicro()
  assert.equal(posts.length, 1, '在途 ensure 不得重复发起')

  // 在途 ensure 此刻才返回 running：恢复后的状态必须能重新排轮询
  resolveEnsure({ data: { status: 'running' } })
  await flushMicro()
  assert.equal(store._officePollTimer != null, true, '恢复后必须重新安排轮询')

  timers.shift()()
  await flushMicro()
  assert.equal(store.officePreview.status, 'running')
  assert.equal(timers.length, 1, 'running 需继续轮询')

  timers.shift()()
  await flushMicro()
  assert.equal(store.officePreview.status, 'ready')
  assert.equal(store._officePollTimer, null, 'ready 后停止轮询')
})

test('恢复 A 期间选择 B：A 恢复结束不得新增 A ensure 或清 B 轮询', async (t) => {
  const store = freshStore()
  const timers = mockOfficeTimers(t)
  let resolveMetaA = null
  mockGetByUrl(t, async (parsed, config, url) => {
    if (url === '/api/v1/tasks') {
      return {
        data: {
          tasks: [
            { id: 'A', input_filename: 'report-A.docx', status: 'completed', engine: 'vl16' },
            { id: 'B', input_filename: 'report-B.docx', status: 'completed', engine: 'vl16' },
          ],
        },
      }
    }
    if (/\/preview\/status$/.test(url)) return { data: { status: 'ready' } }
    if (parsed.kind === 'meta' && parsed.id === 'A') {
      return new Promise((resolve) => { resolveMetaA = resolve })
    }
    if (parsed.kind === 'result') return resultResponseFor(parsed.id)
    return metaResponseFor(parsed.id, {
      input_filename: `report-${parsed.id}.docx`, status: 'completed',
    })
  })
  const posts = mockOfficePost(t, async () => ({ data: { status: 'running' } }))
  // 工作区卸载前的 A 选中态（陈旧 processing）；结果已有，restore 只刷新元数据
  store.selectedTaskId = 'A'
  store.selectedTask = {
    id: 'A', input_filename: 'report-A.docx', status: 'processing', engine: 'vl16',
  }
  store.selectedPreview = { url: '/api/v1/files/A/preview', type: 'office' }
  store.officePreview = { taskId: 'A', status: 'idle', error: 'task_not_completed' }
  store.selectedResult = 'result-A'
  store.currentPage = 2
  store.activeBlockKey = '2:0:0'

  const restoring = store.restoreFromApi()
  await flushMicro()
  assert.ok(resolveMetaA, 'A 的恢复元数据应挂起')

  // 恢复 A 尚未结束，用户选择 B；B ensure running 并安排轮询
  await store.selectTask('B')
  await flushMicro()
  assert.equal(store.officePreview.taskId, 'B')
  assert.equal(store.officePreview.status, 'running')
  assert.equal(posts.length, 1)
  assert.ok(store._officePollTimer != null, 'B 应有轮询定时器')
  const bTimer = store._officePollTimer
  const bSeq = store._officeRequestSeq

  // A 的恢复元数据迟到返回
  resolveMetaA(metaResponseFor('A', {
    input_filename: 'report-A.docx', status: 'completed',
  }))
  await restoring
  await flushMicro()

  assert.equal(posts.length, 1, 'A 恢复结束不得新增 A ensure')
  assert.equal(store._officePollTimer, bTimer, 'A 恢复结束不得清 B 的轮询定时器')
  assert.equal(store._officeRequestSeq, bSeq, 'A 恢复结束不得推进 office 代次')
  assert.equal(store.selectedTaskId, 'B')
  assert.equal(store.officePreview.taskId, 'B')
  assert.equal(store.officePreview.status, 'running')

  // B 继续轮询到 ready
  timers.shift()()
  await flushMicro()
  assert.equal(store.officePreview.status, 'ready')
  assert.equal(store._officePollTimer, null)
})

test('卸载 processing→restore 挂起→同任务 preserveView 刷新：paused 解除且只 ensure 一次', async (t) => {
  const store = freshStore()
  const timers = mockOfficeTimers(t)
  let resolveRestoreMetaA = null
  let metaACalls = 0
  mockGetByUrl(t, async (parsed, config, url) => {
    if (url === '/api/v1/tasks') {
      return {
        data: {
          tasks: [{
            id: 'A', input_filename: 'report.docx', status: 'completed', engine: 'vl16',
          }],
        },
      }
    }
    if (/\/preview\/status$/.test(url)) return { data: { status: 'ready' } }
    if (parsed.kind === 'meta' && parsed.id === 'A') {
      metaACalls += 1
      if (metaACalls === 1) {
        // restore 发起的元数据请求挂起
        return new Promise((resolve) => { resolveRestoreMetaA = resolve })
      }
      return metaResponseFor('A', { input_filename: 'report.docx', status: 'completed' })
    }
    if (parsed.kind === 'result') return resultResponseFor('A')
    return metaResponseFor(parsed.id, { status: 'completed' })
  })
  const posts = mockOfficePost(t, async () => ({ data: { status: 'running' } }))

  // 卸载时的选中态：processing，阅读状态已有
  store.selectedTaskId = 'A'
  store.selectedTask = {
    id: 'A', input_filename: 'report.docx', status: 'processing', engine: 'vl16',
  }
  store.selectedPreview = { url: '/api/v1/files/A/preview', type: 'office' }
  store.officePreview = { taskId: 'A', status: 'idle', error: 'task_not_completed' }
  store.selectedResult = 'result-A'
  store.currentPage = 4
  store.activeBlockKey = '4:0:0'
  store.stopOfficePolling()  // 模拟工作区卸载

  const restoring = store.restoreFromApi()
  await flushMicro()
  assert.ok(resolveRestoreMetaA, 'restore 的元数据应挂起')

  // 同任务 preserveView 刷新（模拟任务完成推送）；暂停期间不得 ensure
  await store.selectTask('A', { preserveView: true })
  await flushMicro()
  assert.equal(store.selectedTask.status, 'completed')
  assert.equal(posts.length, 0, '暂停期间不得 ensure')

  // restore 的旧元数据请求迟到返回
  resolveRestoreMetaA(metaResponseFor('A', {
    input_filename: 'report.docx', status: 'completed',
  }))
  await restoring
  await flushMicro()

  assert.equal(store._officePollPaused, false, '同任务 preserveView 后必须解除暂停')
  assert.equal(posts.length, 1, '恢复只允许一次 ensure')
  assert.equal(store.officePreview.status, 'running')
  assert.equal(store.currentPage, 4, 'restore/preserveView 不得重置页码')
  assert.equal(store.activeBlockKey, '4:0:0')

  timers.shift()()
  await flushMicro()
  assert.equal(store.officePreview.status, 'ready')
  assert.equal(store._officePollTimer, null)
})
