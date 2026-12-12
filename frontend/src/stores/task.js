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

function sortTasks(tasks) {
  return [...tasks].sort((a, b) => {
    const wa = STATUS_ORDER[a.status] ?? 9
    const wb = STATUS_ORDER[b.status] ?? 9
    if (wa !== wb) return wa - wb
    // 同状态按创建时间倒序
    return new Date(b.created_at || 0) - new Date(a.created_at || 0)
  })
}

export const useTaskStore = defineStore('task', {
  state: () => ({
    activeTasks: [],     // 所有任务（含已完成，不清空）
    selectedTaskId: null,
    selectedTask: null,       // 当前选中任务的完整数据
    selectedResult: '',
    selectedResultJson: '',
    selectedPpocrData: null,  // PP-OCRv6 可视化坐标数据
    selectedPreview: null,  // { url, type: 'pdf'|'image' }
    selectionLoading: false,
    // 三窗格共享联动状态
    currentPage: 1,
    activeBlockKey: null,
    syncSource: null,     // 'pdf' | 'text' | null，标记最近一次联动来源
    pdfScale: 1,
    pdfPageSize: null,    // 当前 PDF 页实际视口尺寸，供 PP-OCR 缺失页宽高时回退
    _selectionSeq: 0,     // 单调递增的选择请求序号，只有最新请求可写状态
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
    },
    // 外部主动清空：同时作废所有在途请求
    clearSelectedTask() {
      this._selectionSeq += 1
      this.selectionLoading = false
      this._resetSelection()
    },
    async selectTask(taskId, options = {}) {
      const preserveView = options && options.preserveView === true
      // 只有“同一任务且已有结果”的刷新才保留阅读视图与旧数据，避免闪烁
      const sameTask = preserveView && !!taskId && this.selectedTaskId === taskId && this.selectedTask !== null
      // 每次选择先递增序号；新任务或首次加载立刻清空旧状态
      const requestId = ++this._selectionSeq
      if (!sameTask) {
        this._resetSelection()
        this.selectedTaskId = taskId || null
      }
      if (!taskId) {
        this.selectionLoading = false
        return
      }
      if (!sameTask) this.selectionLoading = true
      try {
        const { data } = await axios.get(`/api/v1/tasks/${taskId}`)
        // 只有最新请求且选中任务未变时才允许写入
        if (requestId !== this._selectionSeq || this.selectedTaskId !== taskId) return
        const task = data.task || data
        this.selectedTask = task
        this.selectedPpocrData = data.ppocr_data || null
        this.selectedResult = data.result || ''
        this.selectedResultJson = data.result_json || ''
        // 构建原文件预览 URL
        if (task && task.input_filename) {
          const ext = task.input_filename.split('.').pop().toLowerCase()
          if (['pdf'].includes(ext)) {
            this.selectedPreview = { url: `/api/v1/files/${taskId}/preview`, type: 'pdf' }
          } else if (['jpg', 'jpeg', 'png', 'bmp', 'tiff', 'tif', 'webp'].includes(ext)) {
            this.selectedPreview = { url: `/api/v1/files/${taskId}/preview`, type: 'image' }
          }
        }
      } catch {
        // 陈旧请求的失败不得清空当前最新选中的结果
        if (requestId !== this._selectionSeq || this.selectedTaskId !== taskId) return
        // 同任务后台刷新失败时保留旧数据，不把正在阅读的结果清空
        if (!sameTask) {
          this.selectedTask = null
          this.selectedResult = ''
          this.selectedResultJson = ''
          this.selectedPpocrData = null
          this.selectedPreview = null
        }
      } finally {
        // 只有最新请求可以结束 loading，避免旧请求提前把新请求标记为完成
        if (requestId === this._selectionSeq) this.selectionLoading = false
      }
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
      // 如果有活跃任务，选中第一个
      if (this.activeTasks.length > 0 && !this.selectedTaskId) {
        await this.selectTask(this.activeTasks[0].id)
      }
    },
  },
})
