<template>
  <div class="ws3">
    <!-- 左栏：新建解析 + 任务队列 -->
    <aside class="ws-left">
      <div class="ws-left-upload">
        <UploadArea />
      </div>
      <div class="ws-left-queue">
        <div class="ws-left-title">任务队列</div>
        <TaskQueue />
      </div>
    </aside>

    <!-- 中栏：源文件 PDF -->
    <section class="ws-mid">
      <div class="ws-pane-head">
        <span class="ws-pane-title">{{ taskStore.selectedTask?.input_filename || '源文件' }}</span>
        <span v-if="pdfUrl" class="ws-pane-sub">第 {{ pdfPage }} 页</span>
      </div>
      <div class="ws-mid-body">
        <PdfViewer
          v-if="pdfUrl"
          ref="pdfRef"
          :url="pdfUrl"
          @page-change="onPdfPage"
          @page-click="onPdfClick"
        />
        <div v-else-if="imageUrl" class="ws-image-wrap">
          <img :src="imageUrl" alt="源文件" />
        </div>
        <div v-else class="ws-empty">选择左侧任务，或上传文件开始解析</div>
      </div>
    </section>

    <!-- 右栏：Markdown / JSON -->
    <section class="ws-right">
      <div class="ws-pane-head">
        <span class="ws-pane-title">解析结果</span>
        <div class="ws-actions">
          <el-button size="small" text @click="copyMarkdown">复制</el-button>
          <el-button size="small" text @click="downloadZip">下载 ZIP</el-button>
        </div>
      </div>
      <el-tabs v-model="rightTab" class="ws-tabs" @tab-change="onTabChange">
        <el-tab-pane label="Markdown" name="md">
          <div class="ws-tab-body">
            <LinkedMarkdown
              v-if="structuredPages.length"
              ref="mdRef"
              :pages="structuredPages"
              :asset-url="makeAssetUrl"
              @page-change="onRightPage"
              @block-click="onBlockClick"
            />
            <MarkdownPreview
              v-else
              :result="taskStore.selectedResult"
              :result-json="taskStore.selectedResultJson"
              :task-id="taskStore.selectedTaskId"
              :ppocr-data="taskStore.selectedPpocrData"
            />
          </div>
        </el-tab-pane>
        <el-tab-pane v-if="taskStore.selectedPpocrData" label="可视化" name="visual">
          <div class="ws-tab-body">
            <PPOCRPreview :ocr-data="taskStore.selectedPpocrData" />
          </div>
        </el-tab-pane>
        <el-tab-pane label="JSON" name="json">
          <div class="ws-tab-body">
            <LinkedJson
              v-if="structuredPages.length"
              ref="jsonRef"
              :pages="structuredPages"
              @page-change="onRightPage"
              @block-click="onBlockClick"
            />
            <pre v-else class="ws-json-fallback">{{ jsonFallback }}</pre>
          </div>
        </el-tab-pane>
      </el-tabs>
    </section>
  </div>
</template>

<script setup>
import { ref, computed, watch, onMounted, onUnmounted } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import { useTaskStore } from '../stores/task'
import { useWebSocket } from '../composables/useWebSocket'
import UploadArea from '../components/UploadArea.vue'
import TaskQueue from '../components/TaskQueue.vue'
import MarkdownPreview from '../components/MarkdownPreview.vue'
import PdfViewer from '../components/PdfViewer.vue'
import LinkedMarkdown from '../components/LinkedMarkdown.vue'
import LinkedJson from '../components/LinkedJson.vue'
import PPOCRPreview from '../components/PPOCRPreview.vue'

const taskStore = useTaskStore()
const { disconnect } = useWebSocket()

const pdfRef = ref(null)
const mdRef = ref(null)
const jsonRef = ref(null)
const rightTab = ref('md')
const pdfPage = ref(1)
const structuredPages = ref([])
const structuredTaskId = ref(null)
const structuredDir = ref('')

let syncUntil = 0
let structuredToken = 0

const pdfUrl = computed(() => {
  const preview = taskStore.selectedPreview
  if (!preview || preview.type !== 'pdf') return ''
  return preview.url
})

const imageUrl = computed(() => {
  const preview = taskStore.selectedPreview
  if (!preview || preview.type !== 'image') return ''
  return preview.url
})

const jsonFallback = computed(() => {
  const raw = taskStore.selectedResultJson
  if (!raw) return '选择已完成任务查看 JSON'
  try {
    return JSON.stringify(JSON.parse(raw), null, 2)
  } catch {
    return raw
  }
})

function makeAssetUrl(relativePath) {
  const id = structuredTaskId.value
  if (!id || !relativePath) return ''
  const rel = structuredDir.value ? `${structuredDir.value}/${relativePath}` : relativePath
  return `/api/v1/files/${id}/asset?path=${encodeURIComponent(rel)}`
}

function activeRight() {
  return rightTab.value === 'json' ? jsonRef.value : mdRef.value
}

function guard() {
  const now = Date.now()
  if (now < syncUntil) return false
  syncUntil = now + 650
  return true
}

function onPdfPage(page) {
  pdfPage.value = page
  if (!guard() || !structuredPages.value.length) return
  activeRight()?.scrollToPage(page)
}

function onPdfClick(page) {
  pdfPage.value = page
  if (!structuredPages.value.length) return
  activeRight()?.scrollToPage(page)
}

function onRightPage(page) {
  pdfPage.value = page
  if (!guard()) return
  pdfRef.value?.scrollToPage(page)
}

function onBlockClick(block, page, idx) {
  pdfRef.value?.highlight(page, block?.bbox)
  mdRef.value?.setActive?.(page, idx)
  jsonRef.value?.setActive?.(page, idx)
}

function onTabChange() {
  if (!structuredPages.value.length) return
  activeRight()?.scrollToPage(pdfPage.value)
}

function copyMarkdown() {
  const text = taskStore.selectedResult || ''
  if (!text) {
    ElMessage.warning('没有可复制的 Markdown')
    return
  }
  navigator.clipboard.writeText(text).then(() => ElMessage.success('已复制'))
}

function downloadZip() {
  const id = taskStore.selectedTaskId
  if (!id) return
  window.open(`/api/v1/files/${id}/download?format=zip`, '_blank')
}

async function loadStructured() {
  const id = taskStore.selectedTaskId
  const engine = taskStore.selectedTask?.engine
  const token = ++structuredToken
  structuredPages.value = []
  structuredTaskId.value = null
  structuredDir.value = ''
  if (!id || engine !== 'mineru') return
  try {
    const { data: listing } = await axios.get(`/api/v1/files/${id}/assets`)
    if (token !== structuredToken) return
    const rel = (listing.files || []).find((f) => f.endsWith('structured_content.json'))
    if (!rel) return
    const { data: doc } = await axios.get(`/api/v1/files/${id}/asset`, { params: { path: rel } })
    if (token !== structuredToken) return
    structuredPages.value = Array.isArray(doc.pages) ? doc.pages : []
    structuredTaskId.value = id
    structuredDir.value = rel.replace(/\/?structured_content\.json$/, '')
  } catch (e) {
    if (token === structuredToken) structuredPages.value = []
  }
}

watch(
  () => [taskStore.selectedTaskId, taskStore.selectedTask?.engine],
  () => loadStructured()
)

onMounted(() => { taskStore.restoreFromApi() })
onUnmounted(() => { disconnect() })
</script>

<style scoped>
.ws3 {
  display: flex;
  height: calc(100vh - 60px);
  overflow: hidden;
  background: #fafcff;
}
.ws-left {
  width: 300px;
  flex: 0 0 300px;
  display: flex;
  flex-direction: column;
  min-height: 0;
  border-right: 1px solid #e6e9f0;
  background: #fff;
}
.ws-left-upload {
  padding: 12px;
  border-bottom: 1px solid #eef2f9;
  max-height: 46%;
  overflow: auto;
}
.ws-left-queue {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 8px 12px 12px;
}
.ws-left-title {
  font-size: 13px;
  font-weight: 600;
  color: #1c2536;
  padding: 6px 2px;
}
.ws-mid {
  flex: 1 1 42%;
  min-width: 280px;
  display: flex;
  flex-direction: column;
  border-right: 1px solid #e6e9f0;
  background: #eef2f9;
}
.ws-right {
  flex: 1 1 38%;
  min-width: 320px;
  display: flex;
  flex-direction: column;
  background: #fff;
}
.ws-pane-head {
  height: 40px;
  flex: 0 0 40px;
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 14px;
  border-bottom: 1px solid #e6e9f0;
  background: #fff;
}
.ws-pane-title {
  font-size: 13px;
  font-weight: 600;
  color: #1c2536;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.ws-pane-sub {
  font-size: 12px;
  color: #66707f;
}
.ws-actions {
  display: flex;
  gap: 4px;
}
.ws-mid-body {
  flex: 1;
  min-height: 0;
}
.ws-tabs {
  flex: 1;
  min-height: 0;
  display: flex;
  flex-direction: column;
  padding: 0 12px;
}
.ws-tabs :deep(.el-tabs__content) {
  flex: 1;
  min-height: 0;
  overflow: hidden;
}
.ws-tabs :deep(.el-tab-pane) {
  height: 100%;
}
.ws-tab-body {
  height: 100%;
  min-height: 0;
}
.ws-json-fallback {
  height: 100%;
  overflow: auto;
  margin: 0;
  padding: 12px;
  font-size: 12px;
  white-space: pre-wrap;
  word-break: break-word;
  color: #303133;
}
.ws-image-wrap {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 12px;
  box-sizing: border-box;
}
.ws-image-wrap img {
  max-width: 100%;
  max-height: 100%;
  border-radius: 8px;
  box-shadow: 0 8px 20px rgba(33, 116, 253, 0.05);
}
.ws-empty {
  height: 100%;
  display: flex;
  align-items: center;
  justify-content: center;
  color: #98a2b3;
  font-size: 14px;
}
</style>
