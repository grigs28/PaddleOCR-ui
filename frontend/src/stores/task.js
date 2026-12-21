import { markRaw } from 'vue'
import { defineStore } from 'pinia'
import axios from 'axios'

// 排序权重：处理中 > 排队中 > 等待中 > 已完成/失败
const STATUS_ORDER = {
  processing: 0,
  queued: 1,
  pending: 2,
  completed: 3,
  failed: 4,
  cancelled: 5,
}

const IMAGE_EXTENSIONS = new Set(['jpg', 'jpeg', 'png', 'bmp', 'tiff', 'tif', 'webp'])
const OFFICE_EXTENSIONS = new Set(['doc', 'docx'])
const OFFICE_POLL_INTERVAL = 2000
const OFFICE_POLL_MAX_ATTEMPTS = 100

function isEmptyOffice() {
  return { taskId: null, status: 'idle', error: '' }
}

function sortTasks(tasks) {
  return [...tasks].sort((a, b) => {
    const wa = STATUS_ORDER[a.status] ?? 9
    const wb = STATUS_ORDER[b.status] ?? 9
    if (wa !== wb) return wa - wb
    // 同状态按创建时间倒序
    return new Date(b.created_at || 0) - new Date(a.created_at || 0)
  })
}

// 原文件预览只依赖文件名，拿到任务元数据即可立即构建，无需等待识别结果
function buildPreview(task, taskId) {
  const filename = task?.input_filename
  if (!filename || taskId == null) return null
  const ext = filename.split('.').pop().toLowerCase()
  if (ext === 'pdf') {
    return { url: `/api/v1/files/${taskId}/preview`, type: 'pdf' }
  }
  if (IMAGE_EXTENSIONS.has(ext)) {
    return { url: `/api/v1/files/${taskId}/preview`, type: 'image' }
  }
  if (OFFICE_EXTENSIONS.has(ext)) {
    // 状态由 store 的 officePreview 维护；ready 后同一 URL 交给 PdfViewer
    return { url: `/api/v1/files/${taskId}/preview`, type: 'office' }
  }
  return null
}

export const useTaskStore = defineStore('task', {
  state: () => ({
    activeTasks: [],     // 所有任务（含已完成，不清空）
    queueSelectedIds: [],  // 任务队列勾选的任务 ID（工具栏/标题行动作共用）
    selectedTaskId: null,
    selectedTask: null,       // 当前选中任务的元数据
    selectedResult: '',
    selectedResultJson: '',
    selectedPpocrData: null,  // PP-OCRv6 可视化坐标数据
    selectedPreview: null,  // { url, type: 'pdf'|'image'|'office' }
    officePreview: isEmptyOffice(),  // DOC/DOCX: { taskId, status: idle/running/ready/failed/unsupported, error }
    selectionLoading: false,  // 仅表示元数据请求
    resultLoading: false,     // 识别结果独立请求
    resultError: '',          // 识别结果加载失败信息（不清空原文件）
    _officePollTimer: null,
    _officePollAttempts: 0,
    _officePollPaused: false,
    _officeRequestSeq: 0,
    _officeInFlight: null,
    // 三窗格共享联动状态
    currentPage: 1,
    activeBlockKey: null,
    syncSource: null,     // 'pdf' | 'text' | null，标记最近一次联动来源
    pdfScale: 1,
    pdfPageSize: null,    // 当前 PDF 页实际视口尺寸，供 PP-OCR 缺失页宽高时回退
    _selectionSeq: 0,     // 单调递增的选择请求序号，只有最新请求可写状态
    _selectionController: null,  // 当前选择的 AbortController（新选择/清空时取消）
  }),
  getters: {
    sortedTasks: (state) => sortTasks(state.activeTasks),
  },
  actions: {
    async fetchActive() {
      const { data } = await axios.get('/api/v1/tasks')
      this.activeTasks = sortTasks(data.tasks || [])
      this._pruneQueueSelection()
    },
    addActiveTask(task) {
      this.activeTasks.push(task)
      this.activeTasks = sortTasks(this.activeTasks)
    },
    _pruneQueueSelection() {
      const valid = new Set(this.activeTasks.map(t => t.id))
      this.queueSelectedIds = this.queueSelectedIds.filter(id => valid.has(id))
    },
    setQueueSelection(ids = []) {
      const valid = new Set(this.activeTasks.map(t => t.id))
      const unique = []
      for (const id of ids) {
        if (valid.has(id) && !unique.includes(id)) unique.push(id)
      }
      this.queueSelectedIds = unique
    },
    toggleQueueSelection(id, checked) {
      if (checked) {
        if (!this.queueSelectedIds.includes(id) && this.activeTasks.some(t => t.id === id)) {
          this.queueSelectedIds = [...this.queueSelectedIds, id]
        }
      } else {
        this.queueSelectedIds = this.queueSelectedIds.filter(item => item !== id)
      }
    },
    clearQueueSelection() {
      this.queueSelectedIds = []
    },
    // 单一清理动作：清空选中任务及其全部联动状态，不处理请求序号
    _resetSelection() {
      this.selectedTaskId = null
      this.selectedTask = null
      this.selectedResult = ''
      this.selectedResultJson = ''
      this.selectedPpocrData = null
      this.selectedPreview = null
      this.currentPage = 1
      this.activeBlockKey = null
      this.syncSource = null
      this.pdfPageSize = null
      this.resultLoading = false
      this.resultError = ''
      this._resetOfficePreview()
    },
    _resetOfficePreview() {
      this._officeRequestSeq += 1
      this._officeInFlight = null
      this._officePollPaused = false
      this._stopOfficePoll()
      this.officePreview = isEmptyOffice()
    },
    _stopOfficePoll() {
      if (this._officePollTimer != null) {
        try {
          clearTimeout(this._officePollTimer)
        } catch {
          // 非浏览器/测试环境可能没有 timer，忽略
        }
        this._officePollTimer = null
      }
      this._officePollAttempts = 0
    },
    // 工作区卸载时暂停轮询；重新挂载后 restoreFromApi 会恢复
    stopOfficePolling() {
      this._officePollPaused = true
      this._stopOfficePoll()
    },
    _isOfficeFilename(filename) {
      if (!filename || typeof filename !== 'string') return false
      const ext = filename.split('.').pop().toLowerCase()
      return OFFICE_EXTENSIONS.has(ext)
    },
    _officeTaskSnapshot(taskId) {
      if (this.selectedTaskId === taskId && this.selectedTask) return this.selectedTask
      return this.activeTasks.find((item) => item.id === taskId) || null
    },
    _isCurrentOffice(taskId, requestId) {
      return this.selectedTaskId === taskId && this._officeRequestSeq === requestId
    },
    _setOfficeState(taskId, status, error = '') {
      // 任务切换后迟到响应不得串状态
      if (this.selectedTaskId !== taskId) return
      this.officePreview = { taskId, status, error }
    },
    // 只在 idle（含卸载后 running 无轮询）时自动 ensure；failed 需用户手动重试
    _maybeEnsureOffice(taskId) {
      if (taskId == null) return
      // 工作区已卸载：不发起新 ensure，也不恢复轮询；由 restoreFromApi 解除暂停
      if (this._officePollPaused) return
      const task = this._officeTaskSnapshot(taskId)
      if (!this._isOfficeFilename(task?.input_filename)) return
      if (task.status !== 'completed') {
        this._setOfficeState(taskId, 'idle', 'task_not_completed')
        return
      }
      const state = this.officePreview
      if (state.taskId === taskId) {
        if (state.status === 'ready' || state.status === 'failed' || state.status === 'unsupported') return
        // 仍在有界轮询中，不重复 ensure
        if (state.status === 'running' && this._officePollTimer != null) return
      }
      if (this._officeInFlight === taskId) return
      this._ensureOfficePreview(taskId)
    },
    async _ensureOfficePreview(taskId) {
      const task = this._officeTaskSnapshot(taskId)
      if (!this._isOfficeFilename(task?.input_filename)) return
      if (task.status !== 'completed') {
        this._setOfficeState(taskId, 'idle', 'task_not_completed')
        return
      }
      if (this._officeInFlight === taskId) return
      this._officeInFlight = taskId
      const requestId = ++this._officeRequestSeq
      this._stopOfficePoll()
      this._setOfficeState(taskId, 'running')
      try {
        const { data } = await axios.post(`/api/v1/files/${taskId}/preview/ensure`)
        if (!this._isCurrentOffice(taskId, requestId)) return
        this._applyOfficeResponse(taskId, data || {}, requestId)
      } catch (error) {
        if (!this._isCurrentOffice(taskId, requestId)) return
        const detail = error?.response?.data?.detail
        if (detail === 'unsupported') {
          this._setOfficeState(taskId, 'unsupported', 'unsupported')
        } else if (detail === 'task_not_completed') {
          this._setOfficeState(taskId, 'idle', 'task_not_completed')
        } else {
          this._setOfficeState(taskId, 'failed', 'request_failed')
        }
      } finally {
        if (this._officeInFlight === taskId) this._officeInFlight = null
      }
    },
    _applyOfficeResponse(taskId, data, requestId) {
      if (!this._isCurrentOffice(taskId, requestId)) return
      const status = data.status
      if (status === 'ready') {
        this._stopOfficePoll()
        this._setOfficeState(taskId, 'ready')
        return
      }
      if (status === 'failed') {
        this._stopOfficePoll()
        this._setOfficeState(taskId, 'failed', data.error || 'convert_failed')
        return
      }
      if (status === 'unsupported') {
        this._stopOfficePoll()
        this._setOfficeState(taskId, 'unsupported', 'unsupported')
        return
      }
      if (status === 'idle') {
        this._stopOfficePoll()
        this._setOfficeState(taskId, 'idle')
        // 服务端状态丢失（如进程重启）时重新 ensure，避免空转到轮询上限
        this._maybeEnsureOffice(taskId)
        return
      }
      // running
      this._setOfficeState(taskId, 'running')
      this._scheduleOfficePoll(taskId, requestId)
    },
    _scheduleOfficePoll(taskId, requestId) {
      if (!this._isCurrentOffice(taskId, requestId)) return
      // 工作区已卸载：不在后台恢复定时器，等 restoreFromApi 主动恢复
      if (this._officePollPaused) return
      if (this._officePollAttempts >= OFFICE_POLL_MAX_ATTEMPTS) {
        this._stopOfficePoll()
        this._setOfficeState(taskId, 'failed', 'timeout')
        return
      }
      this._officePollAttempts += 1
      if (this._officePollTimer != null) {
        try {
          clearTimeout(this._officePollTimer)
        } catch {
          // ignore
        }
      }
      this._officePollTimer = setTimeout(() => {
        this._pollOfficeStatus(taskId, requestId)
      }, OFFICE_POLL_INTERVAL)
    },
    async _pollOfficeStatus(taskId, requestId) {
      this._officePollTimer = null
      if (!this._isCurrentOffice(taskId, requestId)) return
      try {
        const { data } = await axios.get(`/api/v1/files/${taskId}/preview/status`)
        if (!this._isCurrentOffice(taskId, requestId)) return
        this._applyOfficeResponse(taskId, data || {}, requestId)
      } catch {
        if (!this._isCurrentOffice(taskId, requestId)) return
        // 网络抖动仍按转换中继续有界轮询
        this._scheduleOfficePoll(taskId, requestId)
      }
    },
    async retryOfficePreview() {
      const taskId = this.selectedTaskId
      if (taskId == null) return
      this._officeInFlight = null
      await this._ensureOfficePreview(taskId)
    },
    // 用任务列表里的现有元数据立即填充选中态，原文件预览无需等待任何请求
    _seedFromActiveTask(taskId) {
      const task = this.activeTasks.find((item) => item.id === taskId)
      if (!task) return
      this.selectedTask = task
      const preview = buildPreview(task, taskId)
      if (preview) this.selectedPreview = preview
    },
    _newSelectionController() {
      if (typeof AbortController === 'undefined') return null
      // AbortController 有内部槽位，必须 markRaw，避免 Vue 代理后 abort() 非法调用
      return markRaw(new AbortController())
    },
    async _loadTaskMeta(taskId, requestId, signal, sameTask) {
      try {
        const { data } = await axios.get(`/api/v1/tasks/${taskId}`, {
          params: { include_results: false },
          signal,
        })
        // 只有最新请求且选中任务未变时才允许写入
        if (requestId !== this._selectionSeq || this.selectedTaskId !== taskId) return
        const task = data.task || data
        // 轻量响应只写 task；结果字段一律由独立结果请求负责
        this.selectedTask = task
        // 元数据一到就补建预览（仅当列表快照没有预览），不等待重结果
        if (!this.selectedPreview) {
          const preview = buildPreview(task, taskId)
          if (preview) this.selectedPreview = preview
        }
        // Office 预览不阻塞元数据/结果；已完成任务自动 ensure
        this._maybeEnsureOffice(taskId)
      } catch {
        // 陈旧请求的失败不得清空当前最新选中的结果
        if (requestId !== this._selectionSeq || this.selectedTaskId !== taskId) return
        // 元数据失败按选择失败处理，但不触碰由结果请求维护的结果字段
        if (!sameTask) {
          this.selectedTask = null
          this.selectedPreview = null
        }
      } finally {
        // 只有最新请求可以结束 loading，避免旧请求提前把新请求标记为完成
        if (requestId === this._selectionSeq) this.selectionLoading = false
      }
    },
    async _loadTaskResult(taskId, requestId, signal) {
      this.resultLoading = true
      this.resultError = ''
      try {
        const { data } = await axios.get(`/api/v1/tasks/${taskId}/result`, { signal })
        if (requestId !== this._selectionSeq || this.selectedTaskId !== taskId) return
        // 结果响应只写结果字段，绝不改 task/预览/阅读状态
        this.selectedResult = data.result || ''
        this.selectedResultJson = data.result_json || ''
        this.selectedPpocrData = data.ppocr_data ?? null
        this.resultError = ''
      } catch {
        if (requestId !== this._selectionSeq || this.selectedTaskId !== taskId) return
        // 结果失败只显示结果错误，保留已经可用的原文件与旧结果
        this.resultError = '结果加载失败'
      } finally {
        if (requestId === this._selectionSeq) this.resultLoading = false
      }
    },
    // 外部主动清空：同时作废并中止所有在途请求
    clearSelectedTask() {
      this._selectionSeq += 1
      if (this._selectionController) {
        this._selectionController.abort()
        this._selectionController = null
      }
      this.selectionLoading = false
      this._resetSelection()
    },
    async selectTask(taskId, options = {}) {
      const preserveView = options && options.preserveView === true
      // 只有“同一任务且已有结果”的刷新才保留阅读视图与旧数据，避免闪烁
      const sameTask = preserveView && !!taskId && this.selectedTaskId === taskId && this.selectedTask !== null
      // 每次选择先递增序号；旧请求全部中止，迟到的响应仍会被序号挡住
      const requestId = ++this._selectionSeq
      if (this._selectionController) this._selectionController.abort()
      const controller = this._newSelectionController()
      this._selectionController = controller
      const signal = controller ? controller.signal : undefined
      if (!sameTask) {
        this._resetSelection()
        this.selectedTaskId = taskId || null
      }
      if (!taskId) {
        this.selectionLoading = false
        return
      }
      if (!sameTask) {
        this.selectionLoading = true
        // 先用 activeTasks 元数据填充 task 与预览，重结果请求随后独立进行
        this._seedFromActiveTask(taskId)
      }
      // 后台触发 office 预览（不 await，不影响识别结果加载）
      this._maybeEnsureOffice(taskId)
      // 元数据与结果彼此独立；任一失败都不能取消另一个
      await Promise.allSettled([
        this._loadTaskMeta(taskId, requestId, signal, sameTask),
        this._loadTaskResult(taskId, requestId, signal),
      ])
    },
    // 重试当前任务的结果请求，不重置阅读状态，也不取消元数据请求
    async reloadSelectedResult() {
      const taskId = this.selectedTaskId
      if (taskId == null) return
      const signal = this._selectionController ? this._selectionController.signal : undefined
      await this._loadTaskResult(taskId, this._selectionSeq, signal)
    },
    setCurrentPage(pageNumber, source = null) {
      if (!Number.isInteger(pageNumber) || pageNumber < 1) return
      // 同页重复上报只更新同步来源，避免误清当前块高亮
      if (pageNumber !== this.currentPage) {
        this.currentPage = pageNumber
        this.activeBlockKey = null
      }
      this.syncSource = source ?? null
    },
    setActiveBlock(key, source = null) {
      this.activeBlockKey = key ?? null
      this.syncSource = source ?? null
    },
    setPdfScale(scale) {
      if (typeof scale !== 'number' || !Number.isFinite(scale) || scale <= 0) return
      this.pdfScale = scale
    },
    setPdfPageSize(size) {
      const width = size?.width
      const height = size?.height
      if (typeof width === 'number' && Number.isFinite(width) && width > 0
        && typeof height === 'number' && Number.isFinite(height) && height > 0) {
        this.pdfPageSize = { width, height }
        return
      }
      this.pdfPageSize = null
    },
    updateTaskProgress(taskId, data) {
      const task = this.activeTasks.find(t => t.id === taskId)
      if (task) {
        if (data.status) task.status = data.status
        if (data.progress !== undefined) task.progress = data.progress
        if (data.phase !== undefined) task.phase = data.phase
        if (data.processing_time !== undefined) task.processing_time = data.processing_time
        // 完成时刷新结果，但保留当前阅读视图，避免页码/高亮被重置
        if (data.status === 'completed' || data.status === 'failed') {
          if (data.processing_time) task.processing_time = data.processing_time
          if (this.selectedTaskId === taskId) {
            this.selectTask(taskId, { preserveView: true })
          }
        }
        // 被取消/删除时从队列移除
        if (data.status === 'cancelled') {
          this.activeTasks = this.activeTasks.filter(t => t.id !== taskId)
          if (this.selectedTaskId === taskId) {
            this.clearSelectedTask()
          }
          return
        }
      }
      // 重新排序
      this.activeTasks = sortTasks(this.activeTasks)
    },
    removeTask(taskId) {
      this.activeTasks = this.activeTasks.filter(t => t.id !== taskId)
      this._pruneQueueSelection()
      if (this.selectedTaskId === taskId) {
        this.clearSelectedTask()
      }
    },
    clearTasks() {
      this.activeTasks = []
      this.queueSelectedIds = []
      this.clearSelectedTask()
    },
    async restoreFromApi() {
      await this.fetchActive()
      if (this.activeTasks.length === 0) return
      // 如果有活跃任务且尚未选择，选中第一个
      if (!this.selectedTaskId) {
        await this.selectTask(this.activeTasks[0].id)
        return
      }
      // 已有在途请求时不要重复发起；解除卸载暂停并恢复预览状态
      if (this.selectionLoading || this.resultLoading) {
        this._officePollPaused = false
        this._maybeEnsureOffice(this.selectedTaskId)
        return
      }
      // 元数据缺失时按新选择完整恢复
      if (!this.selectedTask) {
        await this.selectTask(this.selectedTaskId)
        return
      }
      // 卸载期间任务可能已 processing→completed：必须刷新元数据，
      // 同时不触碰 currentPage/activeBlockKey 等阅读状态
      const taskId = this.selectedTaskId
      const requestId = this._selectionSeq
      const signal = this._selectionController
        ? this._selectionController.signal
        : undefined
      const pending = [this._loadTaskMeta(taskId, requestId, signal, true)]
      const hasResult = this.selectedResult || this.selectedResultJson || this.selectedPpocrData
      if (!hasResult) pending.push(this.reloadSelectedResult())
      await Promise.allSettled(pending)
      // 恢复期间用户可能已切换到其他任务：任务变化时不得解除暂停或对旧任务
      // ensure；同一任务的 preserveView 刷新只递增 _selectionSeq，仍应解除
      // 暂停并按最新 selectedTask 恢复预览。
      if (this.selectedTaskId !== taskId) return
      // 恢复状态所有权：解除卸载暂停，再按刷新后的 completed 状态 ensure/继续轮询
      this._officePollPaused = false
      this._maybeEnsureOffice(taskId)
    },
  },
})
