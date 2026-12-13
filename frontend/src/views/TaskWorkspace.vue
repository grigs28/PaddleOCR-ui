<template>
  <UploadArea v-if="uploadStore.parseOpen" @close="uploadStore.closeParse()" @submitted="onParseSubmitted" />
  <div v-else class="ocr-workbench" :class="{ 'is-left-collapsed': leftCollapsed }">
    <!-- 左栏：任务队列（可折叠为窄展开栏） -->
    <aside id="ocr-left-pane" class="ocr-pane ocr-queue-pane">
      <div v-if="leftCollapsed" class="ocr-queue-rail">
        <button type="button" class="ocr-queue-rail-toggle"
          aria-label="展开任务队列栏" aria-expanded="false" aria-controls="ocr-left-pane"
          title="展开任务队列栏" @click="toggleLeftRail">
          <el-icon><Expand /></el-icon>
          <span class="ocr-queue-rail-label">任务队列</span>
        </button>
      </div>
      <template v-else>
        <header class="ocr-pane-header">
          <div class="ocr-pane-heading">
            <h2 class="ocr-pane-title">任务队列</h2>
            <span class="ocr-pane-count">{{ taskStore.sortedTasks.length || 0 }}</span>
          </div>
          <div class="ocr-pane-heading ocr-pane-heading-end">
            <button type="button" class="ocr-rail-toggle"
              aria-label="收起任务队列栏" aria-expanded="true" aria-controls="ocr-left-pane"
              title="收起任务队列栏" @click="toggleLeftRail">
              <el-icon><Fold /></el-icon>
            </button>
          </div>
        </header>
        <div class="ocr-pane-body ocr-queue-pane-body">
          <TaskQueue />
        </div>
      </template>
    </aside>

    <!-- 中栏：原文件 -->
    <section class="ocr-pane ocr-source-pane">
      <header class="ocr-pane-header">
        <div class="ocr-pane-heading">
          <h2 class="ocr-pane-title">原文件</h2>
          <span v-if="selectedFileName" class="ocr-pane-file" :title="selectedFileName">{{ selectedFileName }}</span>
          <span v-else class="ocr-pane-file is-muted">未选择任务</span>
        </div>
        <span v-if="selectedMeta && selectedMeta.status"
          class="ocr-status-chip" :class="`is-${selectedMeta.status}`">{{ statusText(selectedMeta.status) }}</span>
      </header>
      <div class="ocr-pane-body ocr-source-body">
        <FilePreview :preview="taskStore.selectedPreview" :task-id="taskStore.selectedTaskId"
          :pages="scopedPages" :current-page="taskStore.currentPage"
          :active-block-key="taskStore.activeBlockKey" :scale="taskStore.pdfScale"
          :overlay-enabled="pdfOverlayEnabled" :sync-source="taskStore.syncSource"
          :office-status="officePreviewStatus" :office-error="officePreviewError"
          @page-change="onPageChange" @scale-change="onScaleChange"
          @block-select="onPdfBlockSelect" @page-size="onPdfPageSize"
          @retry-office="onRetryOffice" />
      </div>
    </section>

    <!-- 右栏：识别结果 -->
    <section class="ocr-pane ocr-result-pane">
      <header class="ocr-pane-header">
        <div class="ocr-pane-heading">
          <h2 class="ocr-pane-title">识别结果</h2>
          <span v-if="engineLabel" class="ocr-engine-chip">{{ engineLabel }}</span>
          <span v-if="taskStore.selectionLoading" class="ocr-pane-note">加载中…</span>
          <span v-else-if="taskStore.selectedTaskId && !taskStore.selectedTask" class="ocr-pane-note is-error">加载失败</span>
          <span v-else-if="taskStore.resultLoading" class="ocr-pane-note">结果加载中…</span>
          <span v-else-if="taskStore.resultError" class="ocr-pane-note is-error">{{ taskStore.resultError }}</span>
        </div>
      </header>
      <div class="ocr-pane-body ocr-result-body">
        <MarkdownPreview :result="taskStore.selectedResult" :result-json="taskStore.selectedResultJson"
          :task-id="taskStore.selectedTaskId" :pages="scopedPages"
          :mode="normalizedResult.mode" :engine="selectedMeta?.engine || ''"
          :current-page="taskStore.currentPage" :active-block-key="taskStore.activeBlockKey"
          :sync-source="taskStore.syncSource"
          :fallback-width="taskStore.pdfPageSize?.width ?? null"
          :fallback-height="taskStore.pdfPageSize?.height ?? null"
          @page-change="onTextPageChange" @block-select="onTextBlockSelect" />
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { Expand, Fold } from '@element-plus/icons-vue'
import { useTaskStore } from '../stores/task'
import { useUploadStore } from '../stores/upload'
import { useWebSocket } from '../composables/useWebSocket'
import { statusText } from '../utils/format'
import { normalizeOcrResult } from '../utils/ocrResult'
import { prefixBlockKeys } from '../utils/resultView'
import UploadArea from '../components/UploadArea.vue'
import FilePreview from '../components/FilePreview.vue'
import TaskQueue from '../components/TaskQueue.vue'
import MarkdownPreview from '../components/MarkdownPreview.vue'

const ENGINE_LABELS = { mineru: 'MinerU', vl16: 'PaddleOCR-VL', vl18: 'PaddleOCR-VL', ppocrv6: 'PP-OCRv6' }
const LEFT_RAIL_STORAGE_KEY = 'paddleocr.workbench.leftCollapsed'

const taskStore = useTaskStore()
const uploadStore = useUploadStore()
// WebSocket 只允许在整个工作区挂载一次
useWebSocket()

// 折叠偏好本机持久化：localStorage 不可用时回退为展开，不影响功能
const readLeftCollapsed = () => {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return false
    return window.localStorage.getItem(LEFT_RAIL_STORAGE_KEY) === '1'
  } catch {
    return false
  }
}
const leftCollapsed = ref(readLeftCollapsed())
const toggleLeftRail = () => {
  leftCollapsed.value = !leftCollapsed.value
  try {
    window.localStorage.setItem(LEFT_RAIL_STORAGE_KEY, leftCollapsed.value ? '1' : '0')
  } catch {}
}

// selectedTask 在加载中或失败时为 null，统一判空后再取展示字段
const selectedMeta = computed(() => {
  if (taskStore.selectedTask) return taskStore.selectedTask
  return taskStore.activeTasks.find(t => t.id === taskStore.selectedTaskId) || null
})
const selectedFileName = computed(() => selectedMeta.value?.input_filename || '')
const engineLabel = computed(() => ENGINE_LABELS[selectedMeta.value?.engine] || '')

// 同一份归一化结果同时供 PDF overlay 与结果面板消费，避免重复解析
const normalizedResult = computed(() => normalizeOcrResult({
  engine: selectedMeta.value?.engine,
  resultJson: taskStore.selectedResultJson,
  ppocrData: taskStore.selectedPpocrData,
}))

// 块 key 加任务前缀，保证切换任务后残留 key 不会命中另一任务的块
const scopedPages = computed(() => prefixBlockKeys(
  normalizedResult.value.pages,
  taskStore.selectedTaskId,
))

// MinerU 的 bbox 是 0–1000 归一化坐标，由 pageOverlayBlocks 按坐标空间换算；
// 完整 pages 仍与 VL/PP 共用同一 scopedPages、页码和活动块联动状态。
const PDF_OVERLAY_ENGINES = new Set(['vl16', 'vl18', 'ppocrv6', 'mineru'])
const pdfOverlayEnabled = computed(() => (
  PDF_OVERLAY_ENGINES.has(String(selectedMeta.value?.engine || '').toLowerCase())
))

// 只发事件，不直接改另一个组件内部状态
function onPageChange(pageNumber) {
  taskStore.setCurrentPage(pageNumber, 'pdf')
}
function onScaleChange(scale) {
  // 缩放是全局偏好，不得顺带修改页码
  taskStore.setPdfScale(scale)
}
function onPdfBlockSelect(key) {
  taskStore.setActiveBlock(key, 'pdf')
}
function onTextPageChange(pageNumber) {
  taskStore.setCurrentPage(pageNumber, 'text')
}
function onTextBlockSelect(key, pageNumber) {
  // 文本块点击先同步页码，再设置活动块，PDF 查看器等 renderedPage 更新后再滚动
  if (Number.isInteger(pageNumber) && pageNumber !== taskStore.currentPage) {
    taskStore.setCurrentPage(pageNumber, 'text')
  }
  taskStore.setActiveBlock(key, 'text')
}
function onPdfPageSize(size) {
  taskStore.setPdfPageSize(size)
}

// 全部成功才回队列并选中首个新任务；部分/全部失败留在解析页，失败文件仍可见
async function onParseSubmitted(result) {
  const submitted = result?.submitted || []
  const failed = result?.failed || []
  if (submitted.length === 0 || failed.length > 0) return
  uploadStore.closeParse()
  await taskStore.selectTask(submitted[0])
}

// Office 预览状态只取当前任务，避免 A→B 切换时串状态
const officePreviewStatus = computed(() => (
  taskStore.officePreview.taskId === taskStore.selectedTaskId
    ? taskStore.officePreview.status
    : 'idle'
))
const officePreviewError = computed(() => (
  taskStore.officePreview.taskId === taskStore.selectedTaskId
    ? taskStore.officePreview.error
    : ''
))
function onRetryOffice() {
  taskStore.retryOfficePreview()
}

onMounted(() => { taskStore.restoreFromApi() })
// 工作区卸载（切换页签）时停止 Office 轮询；返回时 restoreFromApi 恢复
onUnmounted(() => { taskStore.stopOfficePolling() })
</script>
