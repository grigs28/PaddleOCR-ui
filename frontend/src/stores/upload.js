import { defineStore } from 'pinia'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { appendTaskOptions } from '../utils/taskForm.js'
import {
  buildPpocrv6TogglePayload,
  isPpocrv6Enabled,
  resolveEngineSelection,
} from '../utils/engineCapabilities.js'

const MAX_FILE_SIZE = 1024 * 1024 * 1024 // 1GB
const ALLOWED_EXTENSIONS = new Set(['pdf', 'jpg', 'jpeg', 'png', 'bmp', 'tiff', 'tif', 'webp', 'doc', 'docx', 'odt', 'rtf', 'xls', 'xlsx', 'ods', 'csv', 'ppt', 'pptx', 'odp', 'txt', 'html', 'htm', 'dwg', 'dxf'])

function getFileExtension(filename) {
  const dot = filename.lastIndexOf('.')
  if (dot === -1) return ''
  return filename.slice(dot + 1).toLowerCase()
}

export const useUploadStore = defineStore('upload', {
  state: () => ({
    files: [],
    uploading: false,
    outputFormats: ['markdown', 'json'],
    mergePdf: false,
    singlePagePdf: true,  // DWG 默认单页 PDF
    highPrecision: true,  // 高精度模式（CAD 图纸/密集小字表格），maxPixels 提升至 ~10MP
    engine: 'mineru',  // OCR 引擎：mineru(MinerU 默认) / vl16(PaddleOCR-VL-1.8，兼容别名 vl18) / ppocrv6(PP-OCRv6)
    forceOcr: false,   // 强制 OCR：跳过本项目 exactdoc 原生文本直转
    ppocrv6Enabled: false,      // 全局开关（普通用户只读；关闭时 v6 不可选）
    ppocrv6Loaded: false,
    ppocrv6Saving: false,
    parseOpen: false,           // 新建解析整页视图是否打开
  }),
  getters: {
    pendingFiles: (state) => state.files.filter(f => f.status === 'pending'),
    // 可提交集合包含上次失败的文件：再次点击“开始解析”即可重试失败项
    submittableFiles: (state) => state.files.filter(f => f.status === 'pending' || f.status === 'error'),
    hasFiles: (state) => state.files.length > 0,
    availableFormats: () => [
      { value: 'markdown', label: 'Markdown' },
      { value: 'json', label: 'JSON' },
      { value: 'txt', label: '纯文本' },
      { value: 'docx', label: 'DOCX' },
      { value: 'dwg', label: 'DWG', pdfOnly: true },
    ],
    hasPdfFiles: (state) => state.files.some(f => getFileExtension(f.name) === 'pdf'),
    hasCadFiles: (state) => state.files.some(f => {
      const ext = getFileExtension(f.name)
      return ext === 'dwg' || ext === 'dxf'
    }),
    hasMixedCadPdf: (state) => {
      const exts = new Set(state.files.map(f => getFileExtension(f.name)))
      return (exts.has('dwg') || exts.has('dxf')) && exts.has('pdf')
    },
  },
  actions: {
    openParse() {
      this.parseOpen = true
    },
    closeParse() {
      this.parseOpen = false
    },
    async fetchEngineCapabilities() {
      // 能力只需成功加载一次：解析页按需挂载后重复打开不得重复请求
      if (this.ppocrv6Loaded) return
      try {
        const { data } = await axios.get('/api/v1/engines/capabilities')
        this.ppocrv6Enabled = isPpocrv6Enabled(data)
        this.ppocrv6Loaded = true
        this.engine = resolveEngineSelection(this.engine, this.ppocrv6Enabled)
      } catch {
        // 弱网失败不改写开关，也不重置已选引擎；不标记 loaded，下次打开解析页重试
      }
    },
    async setPpocrv6Enabled(enabled) {
      const next = Boolean(enabled)
      this.ppocrv6Saving = true
      try {
        // 只写全局设置，不触发 ensure/load；关闭也不打断在途任务
        await axios.put('/api/v1/admin/settings', buildPpocrv6TogglePayload(next))
        this.ppocrv6Enabled = next
        this.engine = resolveEngineSelection(this.engine, next)
      } finally {
        this.ppocrv6Saving = false
      }
    },
    addFiles(fileList) {
      for (const file of fileList) {
        const ext = getFileExtension(file.name)
        if (!ALLOWED_EXTENSIONS.has(ext)) {
          ElMessage.warning(`不支持的文件类型: ${file.name}，仅支持 PDF/图片/Office文档`)
          continue
        }
        if (file.size > MAX_FILE_SIZE) {
          ElMessage.warning(`文件 ${file.name} 超过 1GB 限制`)
          continue
        }
        this.files.push({
          id: Date.now() + Math.random(),
          raw: file,
          name: file.name,
          size: file.size,
          status: 'pending',
          taskId: null,
          errorMsg: null,
        })
      }
      // 添加文件后检查是否含 DWG，默认不选文字格式（只转 PDF）
      if (this.hasCadFiles) {
        // splice 清空，保证 Vue 响应式更新
        const keep = this.outputFormats.filter(f => f === 'dwg')
        this.outputFormats.splice(0, this.outputFormats.length, ...keep)
        this.singlePagePdf = true
        this.mergePdf = false
      }
    },
    removeFile(id) {
      const idx = this.files.findIndex(f => f.id === id)
      if (idx !== -1) {
        const removed = this.files.splice(idx, 1)[0]
        // 删除 CAD 文件后，若无其他 CAD 文件，恢复默认格式
        if (!this.hasCadFiles && (getFileExtension(removed.name) === 'dwg' || getFileExtension(removed.name) === 'dxf')) {
          if (this.outputFormats.length === 0) {
            this.outputFormats = ['markdown', 'json']
          }
        }
      }
    },
    async startUpload() {
      // 程序化并发调用直接忽略，避免第二次调用把在途文件过滤掉
      if (this.uploading) return { submitted: [], failed: [] }
      if (this.hasMixedCadPdf) {
        ElMessage.error('不能同时上传 DWG 和 PDF 文件')
        return { submitted: [], failed: [] }
      }
      this.uploading = true
      try {
        const { useTaskStore } = await import('./task.js')
        const taskStore = useTaskStore()

        // 提交范围包含 pending 与上次失败（error）的文件：再次提交即重试失败项
        const candidates = this.files.filter(f => f.status === 'pending' || f.status === 'error')

        // 阶段1: 并行上传全部文件；失败项先复位再重新 POST
        await Promise.all(candidates.map(async (file) => {
          file.status = 'uploading'
          file.taskId = null
          file.errorMsg = null
          try {
            const formData = new FormData()
            formData.append('file', file.raw)
            formData.append('task_type', 'ocr')
            appendTaskOptions(formData, {
              outputFormats: this.outputFormats,
              mergePdf: this.mergePdf,
              highPrecision: this.highPrecision,
              engine: this.engine,
              forceOcr: this.forceOcr,
            })
            const { data } = await axios.post('/api/v1/tasks', formData)
            // 仅 null/undefined 视为缺失；数字 0 也是合法任务 ID
            if (data?.task_id == null) {
              // 缺 task_id 视为失败：关闭解析页后将没有可选中任务
              file.taskId = null
              file.status = 'error'
              file.errorMsg = '提交失败：服务端未返回任务 ID'
              return
            }
            file.taskId = data.task_id
            file.status = 'done'
          } catch (e) {
            file.status = 'error'
            file.errorMsg = e.response?.data?.detail || '上传失败'
          }
        }))

        // 只有真正拿到 task_id 的成功文件才计入 submitted / 任务队列
        const succeeded = candidates.filter(f => f.status === 'done' && f.taskId != null)
        // 先移除成功文件再入队：入队抛错也不会留下不可移除的 done 项
        this.files = this.files.filter(f => f.status === 'pending' || f.status === 'error')

        // 阶段2: 全部上传完成后，统一加入任务列表（触发并发处理）
        for (const file of succeeded) {
          taskStore.addActiveTask({ id: file.taskId, input_filename: file.name, input_file_size: file.size, status: 'queued', progress: 0, engine: this.engine })
        }

        // 按待提交顺序收集结果，不受并行请求完成顺序影响
        const submitted = succeeded.map(f => f.taskId)
        const failed = candidates.filter(f => f.status === 'error').map(f => f.id)

        return { submitted, failed }
      } finally {
        // 无论并行上传、动态导入还是入队异常，都不能让提交按钮永久 loading
        this.uploading = false
      }
    },
    toggleFormat(format) {
      const idx = this.outputFormats.indexOf(format)
      if (idx !== -1) {
        // 取消勾选
        this.outputFormats.splice(idx, 1)
      } else if (format === 'dwg') {
        // 勾选 DWG 时，清除其他所有格式和合并选项
        this.outputFormats = ['dwg']
        this.mergePdf = false
      } else {
        // 勾选非 DWG 格式时，移除 DWG
        this.outputFormats = this.outputFormats.filter(f => f !== 'dwg')
        this.outputFormats.push(format)
      }
    },
    clearCompleted() {
      this.files = this.files.filter(f => f.status !== 'done')
    },
  },
})
