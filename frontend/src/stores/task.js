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
  return null
}

export const useTaskStore = defineStore('task', {
  state: () => ({
    activeTasks: [],     // 所有任务（含已完成，不清空）
    selectedTaskId: null,
    selectedTask: null,       // 当前选中任务的元数据
    selectedResult: '',
    selectedResultJson: '',
    selectedPpocrData: null,  // PP-OCRv6 可视化坐标数据
    selectedPreview: null,  // { url, type: 'pdf'|'image' }
    selectionLoading: false,  // 仅表示元数据请求
    resultLoading: false,     // 识别结果独立请求
    resultError: '',          // 识别结果加载失败信息（不清空原文件）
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
    },
    addActiveTask(task) {
      this.activeTasks.push(task)
      this.activeTasks = sortTasks(this.activeTasks)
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
      // 元数据与结果彼此独立；任一失败都不能取消另一个
      await Promise.allSettled([
        this._loadTaskMeta(taskId, requestId, signal, sameTask),
        this._loadTaskResult(taskId, requestId, signal),
      ])
      // 列表快照缺失时，用已写入的元数据补一次原文件预览；不覆盖已有预览
      if (requestId === this._selectionSeq
        && this.selectedTaskId === taskId
        && this.selectedTask
        && !this.selectedPreview) {
        const preview = buildPreview(this.selectedTask, taskId)
        if (preview) this.selectedPreview = preview
      }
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
      if (this.selectedTaskId === taskId) {
        this.clearSelectedTask()
      }
    },
    clearTasks() {
      this.activeTasks = []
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
      // 已有在途请求时不要重复发起；卸载期间未完成的请求仍会写回状态
      if (this.selectionLoading || this.resultLoading) return
      // 元数据缺失时按新选择完整恢复
      if (!this.selectedTask) {
        await this.selectTask(this.selectedTaskId)
        return
      }
      // 工作区重新挂载但结果为空：只补结果，不重置页码/活动块
      if (this.selectedResult || this.selectedResultJson || this.selectedPpocrData) return
      await this.reloadSelectedResult()
    },
  },
})
