<template>
  <div class="file-preview">
    <div v-if="!preview" class="file-preview-empty">
      <el-icon class="file-preview-empty-icon"><Document /></el-icon>
      <div>选择任务查看原文件</div>
    </div>
    <img v-else-if="preview.type === 'image'" :src="preview.url" class="file-preview-image" />
    <PdfViewer v-else-if="preview.type === 'pdf' && preview.url" class="file-preview-pdf"
      :src="preview.url" :task-id="taskId" :pages="pages" :current-page="currentPage"
      :active-block-key="activeBlockKey" :scale="scale"
      @page-change="$emit('page-change', $event)"
      @scale-change="$emit('scale-change', $event)"
      @block-select="$emit('block-select', $event)" />
    <div v-else class="file-preview-unsupported">无法预览此文件类型</div>
  </div>
</template>

<script setup>
import { defineAsyncComponent } from 'vue'
import { Document } from '@element-plus/icons-vue'

// PDF.js 体积较大，只在真正预览 PDF 时加载
const PdfViewer = defineAsyncComponent(() => import('./PdfViewer.vue'))

defineProps({
  preview: { type: Object, default: null },
  taskId: { type: Number, default: null },
  pages: { type: Array, default: () => [] },
  currentPage: { type: Number, default: 1 },
  activeBlockKey: { type: String, default: null },
  scale: { type: Number, default: 1 },
})

defineEmits(['page-change', 'scale-change', 'block-select'])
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
  color: #c0c4cc;
  text-align: center;
}

.file-preview-empty-icon {
  font-size: 48px;
}

.file-preview-unsupported {
  color: #909399;
}

.file-preview-image {
  max-width: 100%;
  max-height: 100%;
  margin: auto;
  object-fit: contain;
}

.file-preview-pdf {
  flex: 1 1 auto;
  min-width: 0;
  min-height: 0;
}
</style>
