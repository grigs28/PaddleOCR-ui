<template>
  <div class="ocr-task-queue">
    <div class="ocr-queue-toolbar">
      <el-checkbox :model-value="allSelected" :indeterminate="someSelected && !allSelected"
        :disabled="allTasks.length === 0" @change="toggleSelectAll">全选</el-checkbox>
      <span class="ocr-queue-total">{{ allTasks.length }} 项</span>
      <span class="ocr-queue-summary">
        <span v-if="completedCount" class="is-ok">成 {{ completedCount }}</span>
        <span v-if="failedCount" class="is-fail">败 {{ failedCount }}</span>
      </span>
      <div v-if="selectedIds.length" class="ocr-queue-actions">
        <el-tooltip content="打包下载选中" placement="top">
          <button type="button" class="ocr-queue-action" @click="batchDownload">
            <el-icon><Download /></el-icon>
          </button>
        </el-tooltip>
        <el-dropdown trigger="click" popper-class="ocr-dropdown-popper" @command="handleBatchCommand">
          <button type="button" class="ocr-queue-action" title="更多批量操作">
            <el-icon><MoreFilled /></el-icon>
          </button>
          <template #dropdown>
            <el-dropdown-menu>
              <el-dropdown-item command="download">打包下载（{{ selectedIds.length }}）</el-dropdown-item>
              <el-dropdown-item command="delete" divided>删除选中（{{ selectedIds.length }}）</el-dropdown-item>
            </el-dropdown-menu>
          </template>
        </el-dropdown>
      </div>
    </div>

    <div class="ocr-queue-list">
      <div v-for="task in taskStore.sortedTasks" :key="task.id" class="ocr-task-item"
        :class="{ 'is-selected': task.id === taskStore.selectedTaskId }"
        role="button" tabindex="0"
        @click="handleSelect(task)"
        @keydown.enter.prevent="handleSelect(task)">
        <el-checkbox class="ocr-task-check"
          :model-value="selectedIds.includes(task.id)"
          @change="(v) => toggleSelect(task.id, v)"
          @click.stop
          size="small" />
        <div class="ocr-task-body">
          <div class="ocr-task-top">
            <span class="ocr-task-name" :title="task.input_filename">{{ task.input_filename || '未命名任务' }}</span>
            <span class="ocr-status-chip" :class="`is-${task.status}`">{{ statusText(task.status) }}</span>
          </div>
          <div class="ocr-task-sub">
            <el-tooltip v-if="engineText(task.engine)" :content="engineTooltip(task.engine)" placement="top">
              <span class="ocr-engine-chip">{{ engineText(task.engine) }}</span>
            </el-tooltip>
            <span v-if="task.status === 'processing'" class="ocr-task-phase">{{ phaseText(task) }}</span>
            <span v-if="task.processing_time" class="ocr-task-duration">{{ formatDuration(task.processing_time) }}</span>
          </div>
          <el-progress v-if="task.status === 'processing'" :percentage="task.progress || 0"
            :stroke-width="3" :show-text="false" class="ocr-task-progress" />
        </div>
        <button type="button" class="ocr-task-remove"
          :disabled="task.status === 'processing'" title="删除任务"
          @click.stop="deleteOne(task.id)">
          <el-icon><Delete /></el-icon>
        </button>
      </div>
      <div v-if="taskStore.sortedTasks.length === 0" class="ocr-queue-empty">
        暂无任务<br />上传文件并开始转换后会出现在这里
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue'
import { Delete, Download, MoreFilled } from '@element-plus/icons-vue'
import { useTaskStore } from '../stores/task'
import { useFileStore } from '../stores/file'
import { statusText } from '../utils/format'
import { ElMessage, ElMessageBox } from 'element-plus'
import axios from 'axios'

const taskStore = useTaskStore()
const fileStore = useFileStore()
const selectedIds = ref([])

const allTasks = computed(() => taskStore.sortedTasks)
const allSelected = computed(() =>
  allTasks.value.length > 0 && allTasks.value.every(t => selectedIds.value.includes(t.id))
)
const someSelected = computed(() => selectedIds.value.length > 0)
const completedCount = computed(() => allTasks.value.filter(t => t.status === 'completed').length)
const failedCount = computed(() => allTasks.value.filter(t => t.status === 'failed').length)

const ENGINE_LABELS = { mineru: 'MinerU', vl16: 'Paddle', vl18: 'Paddle', ppocrv6: 'PP-OCRv6' }
const engineText = (engine) => ENGINE_LABELS[engine] || ''
const engineTooltip = (engine) => (engine === 'vl16' || engine === 'vl18') ? 'PaddleOCR-VL 1.8' : engineText(engine)

// 已加载且状态未变化时不重复请求；加载中不打断；加载失败或状态已推进时允许点击刷新
const handleSelect = (task) => {
  if (task.id === taskStore.selectedTaskId) {
    const alreadyFresh = taskStore.selectedTask && taskStore.selectedTask.status === task.status
    if (taskStore.selectionLoading || alreadyFresh) return
  }
  taskStore.selectTask(task.id)
}

const toggleSelect = (id, checked) => {
  if (checked) {
    if (!selectedIds.value.includes(id)) selectedIds.value.push(id)
  } else {
    selectedIds.value = selectedIds.value.filter(i => i !== id)
  }
}

const toggleSelectAll = () => {
  if (allSelected.value) {
    selectedIds.value = []
  } else {
    selectedIds.value = allTasks.value.map(t => t.id)
  }
}

const deleteOne = async (id) => {
  await ElMessageBox.confirm('确认删除？', '提示', { type: 'warning', customClass: 'ocr-message-box' })
  try {
    await axios.delete(`/api/v1/files/${id}`)
  } catch {}
  taskStore.removeTask(id)
  selectedIds.value = selectedIds.value.filter(i => i !== id)
  ElMessage.success('已删除')
}

const batchDelete = async () => {
  await ElMessageBox.confirm(`确认删除 ${selectedIds.value.length} 个任务？`, '批量删除', { type: 'warning', customClass: 'ocr-message-box' })
  for (const id of selectedIds.value) {
    try { await axios.delete(`/api/v1/files/${id}`) } catch {}
    taskStore.removeTask(id)
  }
  selectedIds.value = []
  ElMessage.success('已删除')
}

const batchDownload = () => {
  if (selectedIds.value.length) fileStore.batchDownload(selectedIds.value)
}

const handleBatchCommand = (command) => {
  if (command === 'download') batchDownload()
  if (command === 'delete') batchDelete()
}

const formatDuration = (seconds) => {
  if (!seconds) return ''
  const m = Math.floor(seconds / 60)
  const s = seconds % 60
  return m > 0 ? `${m}分${s}秒` : `${s}秒`
}

const phaseText = (task) => {
  if (task.phase === 'converting') return `转换PDF ${task.progress}%`
  if (task.phase === 'ocr') return `OCR ${task.progress}%`
  return `${task.progress}%`
}
</script>

<style scoped>
.ocr-task-queue {
  display: flex;
  min-height: 0;
  flex: 1 1 auto;
  flex-direction: column;
}

.ocr-queue-toolbar {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  gap: 8px;
  padding: 7px 12px;
  border-bottom: 1px solid var(--ocr-border);
  background: var(--ocr-panel);
}

.ocr-queue-toolbar :deep(.el-checkbox) { margin-right: 0; }
.ocr-queue-toolbar :deep(.el-checkbox__label) {
  padding-left: 5px;
  font-size: 12px;
}

.ocr-queue-total {
  color: var(--ocr-muted);
  font-family: var(--ocr-font-mono);
  font-size: 10.5px;
  white-space: nowrap;
}

.ocr-queue-summary {
  display: flex;
  gap: 6px;
  margin-left: auto;
  font-family: var(--ocr-font-mono);
  font-size: 10.5px;
  white-space: nowrap;
}

.ocr-queue-summary .is-ok { color: var(--ocr-success); }
.ocr-queue-summary .is-fail { color: var(--ocr-danger); }

.ocr-queue-actions {
  display: flex;
  align-items: center;
  gap: 4px;
}

.ocr-queue-action {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 26px;
  height: 26px;
  padding: 0;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-item);
  background: var(--ocr-panel);
  color: var(--ocr-muted);
  cursor: pointer;
}

.ocr-queue-action:hover {
  border-color: var(--ocr-accent);
  background: var(--ocr-accent-soft);
  color: var(--ocr-accent);
}

.ocr-queue-list {
  display: flex;
  min-height: 0;
  flex: 1 1 auto;
  flex-direction: column;
  gap: 6px;
  overflow-y: auto;
  padding: 8px;
}

.ocr-task-item {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  padding: 8px 8px 8px 10px;
  border: 1px solid var(--ocr-border);
  border-left: 3px solid transparent;
  border-radius: var(--ocr-radius-item);
  background: var(--ocr-panel);
  cursor: pointer;
  transition: border-color 0.15s, background 0.15s;
}

.ocr-task-item:hover {
  border-color: var(--ocr-border-strong);
  border-left-color: var(--ocr-border-strong);
}

.ocr-task-item.is-selected {
  border-color: var(--ocr-accent);
  border-left-color: var(--ocr-accent);
  background: var(--ocr-accent-soft);
}

.ocr-task-check {
  flex: 0 0 auto;
  height: auto;
  margin-top: 1px;
}

.ocr-task-check :deep(.el-checkbox__label) { display: none; }

.ocr-task-body {
  display: flex;
  min-width: 0;
  flex: 1 1 auto;
  flex-direction: column;
  gap: 3px;
}

.ocr-task-top {
  display: flex;
  align-items: center;
  gap: 6px;
  min-width: 0;
}

.ocr-task-name {
  overflow: hidden;
  flex: 1 1 auto;
  color: var(--ocr-text);
  font-size: 12.5px;
  font-weight: 500;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ocr-task-sub {
  display: flex;
  align-items: center;
  gap: 6px;
  min-height: 15px;
}

.ocr-task-phase,
.ocr-task-duration {
  color: var(--ocr-muted);
  font-family: var(--ocr-font-mono);
  font-size: 10px;
  white-space: nowrap;
}

.ocr-task-phase { margin-left: auto; }

.ocr-task-progress { margin-top: 2px; }

.ocr-task-progress :deep(.el-progress-bar__outer) { background: var(--ocr-progress-track); }
.ocr-task-progress :deep(.el-progress-bar__inner) { background: var(--ocr-accent); }

.ocr-task-remove {
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: center;
  width: 22px;
  height: 22px;
  padding: 0;
  border: 0;
  border-radius: 6px;
  background: transparent;
  color: var(--ocr-muted-weak);
  cursor: pointer;
}

.ocr-task-remove:hover {
  background: var(--ocr-danger-bg);
  color: var(--ocr-danger);
}

.ocr-task-remove:disabled {
  opacity: 0.35;
  cursor: not-allowed;
}

.ocr-queue-empty {
  padding: 26px 12px;
  color: var(--ocr-muted);
  font-size: 12px;
  line-height: 1.8;
  text-align: center;
}

@media (max-width: 1180px) and (min-width: 821px) {
  .ocr-queue-list {
    display: grid;
    align-content: start;
    grid-template-columns: repeat(auto-fill, minmax(235px, 1fr));
  }
}
</style>
