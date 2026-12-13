<template>
  <div class="file-preview">
    <div v-if="!preview" class="file-preview-empty">
      <el-icon class="file-preview-empty-icon"><Document /></el-icon>
      <div>选择任务查看原文件</div>
    </div>
    <img v-else-if="preview.type === 'image'" :src="preview.url" class="file-preview-image" />
    <template v-else-if="preview.type === 'office'">
      <PdfViewer v-if="officeStatus === 'ready' && preview.url" class="file-preview-pdf"
        :src="preview.url" :task-id="taskId" :pages="pages" :current-page="currentPage"
        :active-block-key="activeBlockKey" :scale="scale" :overlay-enabled="overlayEnabled"
        :sync-source="syncSource"
        @page-change="$emit('page-change', $event)"
        @scale-change="$emit('scale-change', $event)"
        @block-select="$emit('block-select', $event)"
        @page-size="$emit('page-size', $event)" />
      <div v-else-if="officeStatus === 'unsupported'" class="file-preview-unsupported">
        无法预览此文件类型，可下载原文件查看
      </div>
      <div v-else class="file-preview-office">
        <template v-if="officeStatus === 'failed'">
          <div class="file-preview-office-title">预览生成失败</div>
          <div class="file-preview-office-hint">{{ officeErrorText }}</div>
          <div class="file-preview-office-actions">
            <el-button size="small" type="primary" plain @click="$emit('retry-office')">重试</el-button>
            <a class="file-preview-office-download"
              :href="`/api/v1/files/${taskId}/original`" download>下载原文件</a>
          </div>
        </template>
        <template v-else-if="officeStatus === 'idle' && officeError === 'task_not_completed'">
          <div class="file-preview-office-title">任务完成后可生成原文件预览</div>
          <div class="file-preview-office-hint">识别结果可先行查看</div>
        </template>
        <template v-else>
          <div class="file-preview-office-title">正在生成原文件预览…</div>
          <div class="file-preview-office-hint">首次生成可能需要几十秒，识别结果可先行查看</div>
        </template>
      </div>
    </template>
    <PdfViewer v-else-if="preview.type === 'pdf' && preview.url" class="file-preview-pdf"
      :src="preview.url" :task-id="taskId" :pages="pages" :current-page="currentPage"
      :active-block-key="activeBlockKey" :scale="scale" :overlay-enabled="overlayEnabled"
      :sync-source="syncSource"
      @page-change="$emit('page-change', $event)"
      @scale-change="$emit('scale-change', $event)"
      @block-select="$emit('block-select', $event)"
      @page-size="$emit('page-size', $event)" />
    <div v-else class="file-preview-unsupported">无法预览此文件类型</div>
  </div>
</template>

<script setup>
import { computed, defineAsyncComponent, h } from 'vue'
import { Document } from '@element-plus/icons-vue'

const PdfViewerLoading = {
  name: 'PdfViewerLoading',
  render: () => h('div', { class: 'ocr-preview-loading' }, 'PDF 查看器加载中…'),
}

const PdfViewerError = {
  name: 'PdfViewerError',
  render: () => h('div', { class: 'ocr-preview-error' }, 'PDF 查看器加载失败，请刷新页面重试'),
}

// PDF.js 体积较大，只在真正预览 PDF 时加载
const PdfViewer = defineAsyncComponent({
  loader: () => import('./PdfViewer.vue'),
  loadingComponent: PdfViewerLoading,
  errorComponent: PdfViewerError,
  delay: 120,
  timeout: 30000,
})

const props = defineProps({
  preview: { type: Object, default: null },
  taskId: { type: Number, default: null },
  pages: { type: Array, default: () => [] },
  currentPage: { type: Number, default: 1 },
  activeBlockKey: { type: String, default: null },
  scale: { type: Number, default: 1 },
  overlayEnabled: { type: Boolean, default: true },
  syncSource: { type: String, default: null },
  officeStatus: { type: String, default: 'idle' },
  officeError: { type: String, default: '' },
})

defineEmits(['page-change', 'scale-change', 'block-select', 'page-size', 'retry-office'])

// 只负责把稳定错误码转成文案，不包含任何 ensure/轮询逻辑
const OFFICE_ERROR_MESSAGES = {
  convert_failed: '转换失败，可重试或下载原文件',
  invalid_output: '转换结果无效，可重试',
  timeout: '转换超时，可重试',
  unavailable: '服务器暂不支持转换，可下载原文件',
  request_failed: '请求失败，可重试',
  cancelled: '转换已取消，可重试',
}

const officeErrorText = computed(() => (
  OFFICE_ERROR_MESSAGES[props.officeError] || '预览生成失败，可重试或下载原文件'
))
</script>

<style scoped>
.file-preview {
  display: flex;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
}

.file-preview-empty,
.file-preview-unsupported {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  color: var(--ocr-muted-weak);
  text-align: center;
}

.file-preview-empty-icon {
  font-size: 48px;
}

.file-preview-unsupported {
  color: var(--ocr-muted);
}

.file-preview-image {
  max-width: 100%;
  max-height: 100%;
  margin: auto;
  object-fit: contain;
}

.file-preview-office {
  display: flex;
  flex: 1 1 auto;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 16px;
  color: var(--ocr-text);
  text-align: center;
}

.file-preview-office-title {
  font-size: 14px;
  font-weight: 600;
}

.file-preview-office-hint {
  font-size: 12px;
  color: var(--ocr-muted);
}

.file-preview-office-actions {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-top: 4px;
}

.file-preview-office-download {
  font-size: 12px;
  color: var(--ocr-accent);
  text-decoration: none;
}

.file-preview-office-download:hover {
  text-decoration: underline;
}

/* PdfViewer 异步 loading/error 的根节点会继承本组件的 scoped 属性 */
.ocr-preview-loading,
.ocr-preview-error {
  display: flex;
  flex: 1 1 auto;
  align-items: center;
  justify-content: center;
  padding: 16px;
  font-size: 13px;
  text-align: center;
}

.ocr-preview-loading {
  color: var(--ocr-muted);
}

.ocr-preview-error {
  color: var(--ocr-danger);
}

.file-preview-pdf {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
}
</style>
