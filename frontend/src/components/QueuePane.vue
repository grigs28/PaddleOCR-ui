<template>
  <aside id="ocr-left-pane" class="ocr-pane ocr-queue-pane">
    <div v-if="collapsed" class="ocr-queue-rail">
      <button type="button" class="ocr-queue-rail-toggle"
        aria-label="展开任务队列栏" aria-expanded="false" aria-controls="ocr-left-pane"
        title="展开任务队列栏" @click="emit('toggle')">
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
        <div class="ocr-pane-heading ocr-pane-heading-end ocr-queue-header-actions">
          <button type="button" class="ocr-pane-action-btn"
            aria-label="文件管理" title="文件管理" @click="emit('open-files')">
            <el-icon><FolderOpened /></el-icon>
          </button>
          <button type="button" class="ocr-pane-action-btn"
            :disabled="selectedQueueIds.length === 0"
            :aria-label="selectedQueueIds.length ? `打包下载（${selectedQueueIds.length}）` : '打包下载'"
            :title="selectedQueueIds.length ? `打包下载选中（${selectedQueueIds.length}）` : '打包下载（先勾选任务）'"
            @click="batchDownloadSelected">
            <el-icon><Download /></el-icon>
          </button>
          <button type="button" class="ocr-pane-action-btn"
            :disabled="selectedQueueIds.length === 0"
            :aria-label="selectedQueueIds.length ? `删除选择（${selectedQueueIds.length}）` : '删除选择'"
            :title="selectedQueueIds.length ? `删除选择（${selectedQueueIds.length}）` : '删除选择（先勾选任务）'"
            @click="deleteSelected">
            <el-icon><Delete /></el-icon>
          </button>
          <button type="button" class="ocr-pane-action-btn"
            :disabled="taskStore.sortedTasks.length === 0"
            aria-label="清空" :title="isAdmin ? '清空所有任务' : '清空任务'"
            @click="clearAllTasks">
            <el-icon><DeleteFilled /></el-icon>
          </button>
          <button type="button" class="ocr-rail-toggle"
            aria-label="收起任务队列栏" aria-expanded="true" aria-controls="ocr-left-pane"
            title="收起任务队列栏" @click="emit('toggle')">
            <el-icon><Fold /></el-icon>
          </button>
        </div>
      </header>
      <div class="ocr-pane-body ocr-queue-pane-body">
        <TaskQueue />
      </div>
    </template>
  </aside>
</template>

<script setup>
import { computed } from 'vue'
import { Delete, DeleteFilled, Download, Expand, Fold, FolderOpened } from '@element-plus/icons-vue'
import { useTaskStore } from '../stores/task'
import { useFileStore } from '../stores/file'
import { useUserStore } from '../stores/user'
import { ElMessage, ElMessageBox } from 'element-plus'
import axios from 'axios'
import { useWebSocket } from '../composables/useWebSocket'
import TaskQueue from './TaskQueue.vue'

defineProps({
  collapsed: { type: Boolean, default: false },
})
const emit = defineEmits(['toggle', 'open-files'])
const taskStore = useTaskStore()
const fileStore = useFileStore()
const userStore = useUserStore()
const selectedQueueIds = computed(() => taskStore.queueSelectedIds)
const isAdmin = computed(() => userStore.isAdmin)
// 左栏跨页签常驻，WebSocket 只在这里挂载一次
useWebSocket()

const batchDownloadSelected = () => {
  if (!selectedQueueIds.value.length) return
  fileStore.batchDownload([...selectedQueueIds.value])
}

const deleteSelected = async () => {
  const ids = [...selectedQueueIds.value]
  if (!ids.length) return
  try {
    await ElMessageBox.confirm(`确认删除 ${ids.length} 个任务？`, '删除选择', {
      type: 'warning', customClass: 'ocr-message-box',
    })
  } catch {
    return
  }
  for (const id of ids) {
    try {
      await axios.delete(`/api/v1/files/${id}`)
    } catch {}
    taskStore.removeTask(id)
  }
  taskStore.clearQueueSelection()
  ElMessage.success('已删除')
}

const clearAllTasks = async () => {
  if (!taskStore.sortedTasks.length) return
  const admin = isAdmin.value
  try {
    await ElMessageBox.confirm(
      admin ? '确认清空所有任务？此操作不可恢复！' : '确认清空任务？',
      '清空任务',
      { type: 'warning', customClass: 'ocr-message-box' },
    )
  } catch {
    return
  }
  try {
    if (admin) {
      const { data } = await axios.post('/api/v1/admin/clear-tasks')
      ElMessage.success(data?.message || '已清空')
    } else {
      const { data } = await axios.delete('/api/v1/files')
      ElMessage.success(data?.message || '已清空')
    }
    taskStore.clearTasks()
    taskStore.clearQueueSelection()
  } catch {
    ElMessage.error('清空失败')
  }
}
</script>
