<template>
  <div class="ocr-workbench">
    <!-- 左栏：上传设置 + 任务队列 -->
    <aside class="ocr-pane ocr-queue-pane">
      <header class="ocr-pane-header">
        <div class="ocr-pane-heading">
          <h2 class="ocr-pane-title">上传与队列</h2>
          <span class="ocr-pane-count">{{ taskStore.sortedTasks.length || 0 }}</span>
        </div>
        <span class="ocr-pane-note">单文件 ≤ 1GB</span>
      </header>
      <div class="ocr-pane-body ocr-queue-pane-body">
        <div class="ocr-upload-block">
          <UploadArea />
        </div>
        <TaskQueue />
      </div>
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
        <FilePreview :preview="taskStore.selectedPreview" :task-id="taskStore.selectedTaskId" />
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
        </div>
      </header>
      <div class="ocr-pane-body ocr-result-body">
        <MarkdownPreview :result="taskStore.selectedResult" :result-json="taskStore.selectedResultJson"
          :task-id="taskStore.selectedTaskId" :ppocr-data="taskStore.selectedPpocrData" />
      </div>
    </section>
  </div>
</template>

<script setup>
import { computed, onMounted } from 'vue'
import { useTaskStore } from '../stores/task'
import { useWebSocket } from '../composables/useWebSocket'
import { statusText } from '../utils/format'
import UploadArea from '../components/UploadArea.vue'
import FilePreview from '../components/FilePreview.vue'
import TaskQueue from '../components/TaskQueue.vue'
import MarkdownPreview from '../components/MarkdownPreview.vue'

const ENGINE_LABELS = { mineru: 'MinerU', vl16: 'PaddleOCR-VL', vl18: 'PaddleOCR-VL', ppocrv6: 'PP-OCRv6' }

const taskStore = useTaskStore()
// WebSocket 只允许在整个工作区挂载一次
useWebSocket()

// selectedTask 在加载中或失败时为 null，统一判空后再取展示字段
const selectedMeta = computed(() => {
  if (taskStore.selectedTask) return taskStore.selectedTask
  return taskStore.activeTasks.find(t => t.id === taskStore.selectedTaskId) || null
})
const selectedFileName = computed(() => selectedMeta.value?.input_filename || '')
const engineLabel = computed(() => ENGINE_LABELS[selectedMeta.value?.engine] || '')

onMounted(() => { taskStore.restoreFromApi() })
</script>
