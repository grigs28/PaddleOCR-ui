<template>
  <div class="ocr-upload">
    <el-upload
      ref="uploadRef"
      class="ocr-uploader"
      drag
      multiple
      :auto-upload="false"
      :show-file-list="false"
      :on-change="handleFiles"
      accept=".pdf,.jpg,.jpeg,.png,.bmp,.tiff,.tif,.webp,.doc,.docx,.odt,.rtf,.xls,.xlsx,.ods,.csv,.ppt,.pptx,.odp,.txt,.html,.htm,.dwg,.dxf"
    >
      <div class="ocr-dropzone">
        <el-icon class="ocr-dropzone-icon"><UploadFilled /></el-icon>
        <span class="ocr-dropzone-title">拖拽文件到此处，或点击上传</span>
        <span class="ocr-dropzone-hint">PDF / 图片 / Office / CAD，单文件 ≤ 1GB</span>
      </div>
    </el-upload>

    <div v-if="uploadStore.hasMixedCadPdf" class="ocr-hint is-error">
      不能同时上传 DWG 和 PDF 文件
    </div>

    <!-- 输出格式 -->
    <section class="ocr-upload-section">
      <div class="ocr-section-head">
        <span>输出格式</span>
        <span v-if="uploadStore.hasCadFiles && uploadStore.outputFormats.length === 0" class="ocr-section-note">DWG 默认仅转 PDF</span>
      </div>
      <el-checkbox-group :model-value="uploadStore.outputFormats" size="small" class="ocr-format-group">
        <el-checkbox v-for="fmt in uploadStore.availableFormats" :key="fmt.value"
          :label="fmt.value"
          :model-value="uploadStore.outputFormats.includes(fmt.value)"
          :disabled="fmt.value !== 'dwg' && uploadStore.outputFormats.includes('dwg')"
          @change="uploadStore.toggleFormat(fmt.value)">{{ fmt.label }}</el-checkbox>
      </el-checkbox-group>
      <p v-if="uploadStore.hasCadFiles && uploadStore.outputFormats.length > 0 && !uploadStore.outputFormats.includes('dwg')"
        class="ocr-hint is-warning">将对转换后的 PDF 进行 OCR 文字识别</p>
      <p v-if="!uploadStore.hasCadFiles && uploadStore.outputFormats.includes('dwg') && !uploadStore.hasPdfFiles"
        class="ocr-hint is-warning">DWG 仅对 PDF 文件生效，且与其他格式互斥</p>
      <!-- DWG PDF 模式选择：单页/合并 互斥 -->
      <div v-if="uploadStore.hasCadFiles" class="ocr-inline-options">
        <el-checkbox v-model="uploadStore.singlePagePdf" size="small"
          :disabled="uploadStore.outputFormats.includes('dwg')"
          @change="uploadStore.singlePagePdf && (uploadStore.mergePdf = false)">单页 PDF</el-checkbox>
        <el-checkbox v-model="uploadStore.mergePdf" size="small"
          :disabled="uploadStore.outputFormats.includes('dwg')"
          @change="uploadStore.mergePdf && (uploadStore.singlePagePdf = false)">合并 PDF</el-checkbox>
      </div>
    </section>

    <!-- 识别设置（默认折叠，避免窄栏把主操作与文件列表推出视口） -->
    <section class="ocr-upload-section ocr-settings-section">
      <button type="button" class="ocr-settings-toggle"
        :aria-expanded="settingsOpen ? 'true' : 'false'"
        aria-controls="ocr-recognition-settings"
        @click="settingsOpen = !settingsOpen">
        <span class="ocr-section-title">识别设置</span>
        <span class="ocr-settings-summary">{{ settingsSummary }}</span>
        <el-icon class="ocr-settings-caret">
          <ArrowUp v-if="settingsOpen" />
          <ArrowDown v-else />
        </el-icon>
      </button>
      <div v-show="settingsOpen" id="ocr-recognition-settings" class="ocr-settings-body">
        <el-checkbox
          class="ocr-ppocrv6-switch"
          :model-value="uploadStore.ppocrv6Enabled"
          :disabled="!canEditPpocrv6 || uploadStore.ppocrv6Saving"
          @change="togglePpocrv6">
          启用 PP-OCRv6
        </el-checkbox>
        <p class="ocr-hint ocr-ppocrv6-hint">
          {{ userStore.isAdmin ? '全局开关，仅影响新任务；开启不会立即加载引擎。' : '由管理员控制，普通用户只读。' }}
        </p>
        <label class="ocr-field">
          <span class="ocr-field-label">引擎</span>
          <el-select v-model="uploadStore.engine" size="small" class="ocr-engine-select"
            popper-class="ocr-select-popper">
            <el-option label="PaddleOCR-VL 1.8" value="vl16" />
            <el-option label="PP-OCRv6" value="ppocrv6" :disabled="!uploadStore.ppocrv6Enabled" />
            <el-option label="MinerU" value="mineru" />
          </el-select>
        </label>
        <el-tooltip
          content="适用于 AutoCAD 图纸、密集小字表格等场景，VLM 输入分辨率提升至 ~10MP，识别更清晰但耗时增加约 50%。仅 PaddleOCR-VL 引擎生效。"
          placement="top">
          <div class="ocr-switch-row">
            <div class="ocr-switch-text">
              <span class="ocr-switch-title">高精度</span>
              <span class="ocr-switch-desc">仅 VL 引擎 · CAD / 密集小字</span>
            </div>
            <el-switch v-model="uploadStore.highPrecision" size="small" />
          </div>
        </el-tooltip>
        <el-tooltip :content="forceOcrTip" placement="top">
          <div class="ocr-switch-row" :class="{ 'is-disabled': !uploadStore.hasPdfFiles }">
            <div class="ocr-switch-text">
              <span class="ocr-switch-title">强制 OCR</span>
              <span class="ocr-switch-desc">{{ forceOcrDesc }}</span>
            </div>
            <el-switch v-model="uploadStore.forceOcr" size="small" :disabled="!uploadStore.hasPdfFiles" />
          </div>
        </el-tooltip>
      </div>
    </section>

    <!-- 提交与文件列表：主操作放在吸底条，文件项加入后自动滚入可视区 -->
    <section v-if="uploadStore.files.length" class="ocr-upload-section ocr-files-section">
      <div ref="fileListRef" class="ocr-file-list">
        <div v-for="f in uploadStore.files" :key="f.id" class="ocr-file-item">
          <div class="ocr-file-main">
            <span class="ocr-file-name" :title="f.name">{{ f.name }}</span>
            <span class="ocr-file-size">{{ formatSize(f.size) }}</span>
          </div>
          <span v-if="f.status !== 'pending'" class="ocr-file-state" :class="`is-${f.status}`" :title="f.errorMsg || ''">
            {{ fileStateText(f) }}
          </span>
          <button v-if="f.status === 'pending' || f.status === 'error'" type="button"
            class="ocr-file-remove" @click="uploadStore.removeFile(f.id)">移除</button>
        </div>
      </div>
    </section>
    <div v-if="uploadStore.files.length" class="ocr-upload-footer">
      <div class="ocr-upload-actions">
        <el-button type="primary" size="small" class="ocr-submit-button"
          @click="uploadStore.startUpload()"
          :loading="uploadStore.uploading"
          :disabled="uploadStore.pendingFiles.length === 0 || (!uploadStore.hasCadFiles && uploadStore.outputFormats.length === 0) || uploadStore.hasMixedCadPdf">
          开始转换 ({{ uploadStore.pendingFiles.length }})
        </el-button>
        <el-button size="small" @click="uploadStore.clearCompleted()">清除已完成</el-button>
      </div>
      <div class="ocr-file-meta">共 {{ uploadStore.files.length }} 个文件 · 待转换 {{ uploadStore.pendingFiles.length }}</div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { ArrowDown, ArrowUp, UploadFilled } from '@element-plus/icons-vue'
import { useUploadStore } from '../stores/upload'
import { useUserStore } from '../stores/user'
import { canEditPpocrv6 as roleCanEditPpocrv6 } from '../utils/engineCapabilities'
import { formatSize } from '../utils/format'

const ENGINE_LABELS = { mineru: 'MinerU', vl16: 'PaddleOCR-VL', vl18: 'PaddleOCR-VL', ppocrv6: 'PP-OCRv6' }

const uploadStore = useUploadStore()
const userStore = useUserStore()
const settingsOpen = ref(false)
const fileListRef = ref(null)

const canEditPpocrv6 = computed(() => roleCanEditPpocrv6(userStore.isAdmin))

onMounted(() => {
  uploadStore.fetchEngineCapabilities()
})

const togglePpocrv6 = async (value) => {
  try {
    await uploadStore.setPpocrv6Enabled(value)
  } catch (e) {
    ElMessage.error('切换 PP-OCRv6 失败: ' + (e.response?.data?.detail || e.message))
  }
}

const settingsSummary = computed(() => {
  const parts = [ENGINE_LABELS[uploadStore.engine] || uploadStore.engine]
  parts.push(uploadStore.highPrecision ? '高精度' : '标准')
  if (uploadStore.forceOcr) parts.push('强制 OCR')
  return parts.join(' · ')
})

// 新文件加入后把首个文件滚入可视区，确保吸底操作条旁至少能看到第一个文件
watch(() => uploadStore.files.length, async (next, prev) => {
  if (next <= prev) return
  await nextTick()
  fileListRef.value?.querySelector('.ocr-file-item')?.scrollIntoView({
    block: 'nearest',
    behavior: 'smooth',
  })
})

const forceOcrTip = computed(() => uploadStore.hasPdfFiles
  ? '跳过 PDF 原生文本直转，使用所选识别引擎生成结果；耗时可能增加，DOCX 不再由 exactdoc 保留原版式。'
  : '强制 OCR 只影响 PDF 原生文本直转；当前没有 PDF 文件，添加 PDF 后可用。')
const forceOcrDesc = computed(() => uploadStore.hasPdfFiles
  ? '跳过 PDF 原生文本直转'
  : '仅影响 PDF 原生文本直转 · 当前无 PDF')

const handleFiles = (uploadFile) => {
  uploadStore.addFiles([uploadFile.raw])
}

const fileStateText = (f) => {
  if (f.status === 'uploading') return '上传中'
  if (f.status === 'done') return '已提交'
  if (f.status === 'error') return f.errorMsg || '上传失败'
  return ''
}
</script>

<style scoped>
.ocr-upload {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 12px;
}

.ocr-uploader :deep(.el-upload) { width: 100%; }

.ocr-uploader :deep(.el-upload-dragger) {
  padding: 14px 10px;
  border: 1px dashed var(--ocr-border-strong);
  border-radius: var(--ocr-radius-control);
  background: var(--ocr-panel-sub);
  transition: border-color 0.15s, background 0.15s;
}

.ocr-uploader :deep(.el-upload-dragger:hover) {
  border-color: var(--ocr-accent);
  background: var(--ocr-accent-soft);
}

.ocr-dropzone {
  display: flex;
  flex-direction: column;
  align-items: center;
  gap: 3px;
}

.ocr-dropzone-icon {
  margin-bottom: 2px;
  color: var(--ocr-accent);
  font-size: 26px;
}

.ocr-dropzone-title {
  color: var(--ocr-text);
  font-size: 12.5px;
  font-weight: 500;
}

.ocr-dropzone-hint {
  color: var(--ocr-muted);
  font-size: 11px;
  line-height: 1.5;
}

.ocr-upload-section {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 10px;
  border-top: 1px solid var(--ocr-border);
}

.ocr-section-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 6px;
  color: var(--ocr-text);
  font-size: 12px;
  font-weight: 600;
}

.ocr-settings-section { gap: 4px; }

.ocr-settings-toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  width: 100%;
  padding: 3px 0;
  border: 0;
  background: transparent;
  color: var(--ocr-text);
  font-family: inherit;
  font-size: 12px;
  font-weight: 600;
  text-align: left;
  cursor: pointer;
}

.ocr-settings-toggle:focus-visible {
  outline: 2px solid var(--ocr-accent);
  outline-offset: 2px;
  border-radius: 4px;
}

.ocr-settings-summary {
  min-width: 0;
  margin-left: auto;
  overflow: hidden;
  color: var(--ocr-muted);
  font-size: 10.5px;
  font-weight: 400;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ocr-settings-caret {
  flex: 0 0 auto;
  color: var(--ocr-muted);
  font-size: 12px;
}

.ocr-settings-body {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 4px;
}

/* 展开设置时给吸底操作条留出空间，控件滚入后不被操作条遮挡 */
.ocr-settings-body .ocr-field,
.ocr-settings-body .ocr-switch-row {
  scroll-margin-bottom: 76px;
}

.ocr-section-note {
  color: var(--ocr-muted);
  font-size: 10.5px;
  font-weight: 400;
}

.ocr-hint {
  color: var(--ocr-muted);
  font-size: 11.5px;
  line-height: 1.5;
}

.ocr-hint.is-warning { color: var(--ocr-warning); }
.ocr-hint.is-error { color: var(--ocr-danger); }

.ocr-ppocrv6-switch { height: 24px; }
.ocr-ppocrv6-hint { margin: -2px 0 2px; }

.ocr-format-group {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 10px;
}

.ocr-format-group :deep(.el-checkbox) {
  height: 24px;
  margin-right: 0;
}

.ocr-format-group :deep(.el-checkbox__label) {
  padding-left: 5px;
  font-size: 12px;
}

.ocr-inline-options {
  display: flex;
  flex-wrap: wrap;
  gap: 2px 10px;
}

.ocr-inline-options :deep(.el-checkbox) {
  height: 22px;
  margin-right: 0;
}

.ocr-inline-options :deep(.el-checkbox__label) {
  padding-left: 5px;
  font-size: 11.5px;
}

.ocr-field {
  display: flex;
  flex-direction: column;
  gap: 5px;
}

.ocr-field-label {
  color: var(--ocr-muted);
  font-size: 11.5px;
}

.ocr-engine-select { width: 100%; }

.ocr-switch-row {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 0;
}

.ocr-switch-text {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 1px;
}

.ocr-switch-title {
  color: var(--ocr-text);
  font-size: 12.5px;
}

.ocr-switch-desc {
  overflow: hidden;
  color: var(--ocr-muted);
  font-size: 10.5px;
  line-height: 1.4;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ocr-switch-row.is-disabled .ocr-switch-title,
.ocr-switch-row.is-disabled .ocr-switch-desc { color: var(--ocr-muted-weak); }

.ocr-upload-actions {
  display: flex;
  align-items: center;
  gap: 6px;
}

.ocr-upload-actions :deep(.el-button + .el-button) { margin-left: 0; }
.ocr-submit-button { flex: 1 1 auto; }

.ocr-file-meta {
  color: var(--ocr-muted);
  font-family: var(--ocr-font-mono);
  font-size: 10.5px;
}

.ocr-file-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 132px;
  overflow-y: auto;
}

.ocr-file-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-item);
  background: var(--ocr-panel-sub);
  scroll-margin-bottom: 76px;
}

/* 吸底主操作条：窄栏内部滚动时始终可见，文件列表向上滚动不被裁切 */
.ocr-upload-footer {
  position: sticky;
  bottom: 0;
  z-index: 3;
  display: flex;
  flex-direction: column;
  gap: 6px;
  margin: 8px -12px -12px;
  padding: 10px 12px 12px;
  border-top: 1px solid var(--ocr-border);
  background: var(--ocr-panel);
}

.ocr-file-main {
  display: flex;
  min-width: 0;
  flex: 1 1 auto;
  flex-direction: column;
  gap: 1px;
}

.ocr-file-name {
  overflow: hidden;
  color: var(--ocr-text);
  font-size: 12px;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ocr-file-size {
  color: var(--ocr-muted);
  font-family: var(--ocr-font-mono);
  font-size: 10px;
}

.ocr-file-state {
  flex: 0 0 auto;
  max-width: 108px;
  overflow: hidden;
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10.5px;
  line-height: 1.6;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.ocr-file-state.is-uploading { color: var(--ocr-warning-text); background: var(--ocr-warning-bg); }
.ocr-file-state.is-done { color: var(--ocr-success); background: var(--ocr-success-bg); }
.ocr-file-state.is-error { color: var(--ocr-danger); background: var(--ocr-danger-bg); }

.ocr-file-remove {
  flex: 0 0 auto;
  padding: 2px 5px;
  border: 0;
  border-radius: 6px;
  background: none;
  color: var(--ocr-muted);
  font-size: 11px;
  cursor: pointer;
}

.ocr-file-remove:hover {
  background: var(--ocr-danger-bg);
  color: var(--ocr-danger);
}
</style>
