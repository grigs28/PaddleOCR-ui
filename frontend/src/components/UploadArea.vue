<template>
  <div class="ocr-parse-page">
    <header class="ocr-parse-header">
      <button type="button" class="ocr-parse-back" @click="emit('close')">
        <el-icon><ArrowLeft /></el-icon>
        <span>返回任务队列</span>
      </button>
      <div class="ocr-parse-heading">
        <span class="ocr-parse-brand">PaddleOCR</span>
        <span class="ocr-parse-divider" aria-hidden="true">·</span>
        <h1 class="ocr-parse-title">新建解析</h1>
      </div>
    </header>

    <div class="ocr-parse-grid">
      <!-- 左列：介绍、拖拽区、错误提示、已选文件 -->
      <section class="ocr-parse-main">
        <div class="ocr-parse-intro">
          <h2 class="ocr-parse-intro-title">让文档为你所用</h2>
          <p class="ocr-parse-intro-desc">上传文档，保留结构，导出你需要的结果。</p>
        </div>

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
            <span class="ocr-dropzone-title">拖拽文件到此处，或点击选择</span>
            <span class="ocr-dropzone-hint">PDF / 图片 / Office / CAD，单文件 ≤ 1GB</span>
          </div>
        </el-upload>

        <div v-if="uploadStore.hasMixedCadPdf" class="ocr-hint is-error">
          不能同时上传 DWG 和 PDF 文件
        </div>

        <section class="ocr-parse-files">
          <div class="ocr-section-head">
            <span>已选文件（{{ uploadStore.files.length }}）</span>
            <span class="ocr-section-note">待处理 {{ uploadStore.submittableFiles.length }}</span>
          </div>
          <p v-if="!uploadStore.files.length" class="ocr-parse-empty">
            还没有选择文件，拖拽到上方区域或使用右侧「选择文件」添加。
          </p>
          <div v-else ref="fileListRef" class="ocr-file-list">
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
      </section>

      <!-- 右列：文件摘要与全部解析参数 -->
      <aside class="ocr-parse-settings">
        <section class="ocr-settings-card">
          <header class="ocr-settings-head">
            <h2 class="ocr-settings-title">解析设置</h2>
            <span class="ocr-file-meta">共 {{ uploadStore.files.length }} 个文件 · 待处理 {{ uploadStore.submittableFiles.length }}</span>
          </header>

          <div class="ocr-file-summary">
            <div class="ocr-file-summary-text">
              <span class="ocr-file-summary-title">{{ fileSummary }}</span>
              <span class="ocr-file-summary-meta">PDF / DOCX / XLSX / PPTX / HTML / 图片 / DWG / DXF · 单文件 ≤ 1GB</span>
            </div>
            <el-button size="small" class="ocr-choose-button" @click="chooseFiles">选择文件</el-button>
          </div>

          <!-- 全局开关放在引擎选择之前：先允许启用，才能在引擎下拉中选择 PP-OCRv6 -->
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

          <section class="ocr-settings-block">
            <span class="ocr-block-title">识别选项</span>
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
            <div class="ocr-switch-row" :class="{ 'is-disabled': cadOptionsDisabled }">
              <div class="ocr-switch-text">
                <span class="ocr-switch-title">合并 PDF</span>
                <span class="ocr-switch-desc">仅 CAD 转换生效</span>
              </div>
              <el-switch v-model="uploadStore.mergePdf" size="small" :disabled="cadOptionsDisabled"
                @change="uploadStore.mergePdf && (uploadStore.singlePagePdf = false)" />
            </div>
            <div class="ocr-switch-row" :class="{ 'is-disabled': cadOptionsDisabled }">
              <div class="ocr-switch-text">
                <span class="ocr-switch-title">单页 PDF</span>
                <span class="ocr-switch-desc">仅 CAD 转换生效</span>
              </div>
              <el-switch v-model="uploadStore.singlePagePdf" size="small" :disabled="cadOptionsDisabled"
                @change="uploadStore.singlePagePdf && (uploadStore.mergePdf = false)" />
            </div>
          </section>

          <section class="ocr-settings-block">
            <div class="ocr-section-head">
              <span>导出格式</span>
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
          </section>

          <div class="ocr-parse-actions">
            <el-button type="primary" size="small" class="ocr-submit-button"
              @click="handleSubmit"
              :loading="uploadStore.uploading"
              :disabled="submitDisabled">
              {{ uploadStore.uploading ? submitProgressText : `开始解析（${uploadStore.submittableFiles.length}）` }}
            </el-button>
            <el-button size="small" :disabled="uploadStore.uploading" @click="uploadStore.clearCompleted()">清除已完成</el-button>
          </div>
        </section>
      </aside>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import { ArrowLeft, UploadFilled } from '@element-plus/icons-vue'
import { useUploadStore } from '../stores/upload'
import { useUserStore } from '../stores/user'
import { canEditPpocrv6 as roleCanEditPpocrv6 } from '../utils/engineCapabilities'
import { formatSize } from '../utils/format'

const emit = defineEmits(['close', 'submitted'])

const uploadStore = useUploadStore()
const userStore = useUserStore()
const uploadRef = ref(null)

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

// 右侧“选择文件”复用 el-upload 内部同一个 file input，不新增第二套文件状态
const chooseFiles = () => {
  const input = uploadRef.value?.$el?.querySelector('input[type="file"]')
  if (!input) return
  // 选择后主动复位：移除文件再选同一个文件时仍能触发 change
  input.value = ''
  input.click()
}

const fileSummary = computed(() => (
  uploadStore.files.length ? `${uploadStore.files.length} 个文件` : '未选择任何文件'
))

// 合并/单页 PDF 只对 CAD 转换生效；选 DWG 纯转 PDF 时同样不适用
const cadOptionsDisabled = computed(() => (
  !uploadStore.hasCadFiles || uploadStore.outputFormats.includes('dwg')
))

const submitDisabled = computed(() => (
  uploadStore.submittableFiles.length === 0
  || (!uploadStore.hasCadFiles && uploadStore.outputFormats.length === 0)
  || uploadStore.hasMixedCadPdf
))

// 提交进度只统计本次点击时的可提交文件（pending + error），不受历史已提交项影响
const submittingIds = ref(new Set())
const handleSubmit = async () => {
  submittingIds.value = new Set(uploadStore.submittableFiles.map(f => f.id))
  try {
    const result = await uploadStore.startUpload()
    emit('submitted', result)
  } catch (e) {
    // startUpload 已在 finally 复位 uploading；这里兜底提示，避免未捕获异常
    ElMessage.error('提交失败: ' + (e?.response?.data?.detail || e?.message || '未知错误'))
  }
}

const submitProgressText = computed(() => {
  const ids = submittingIds.value
  const done = uploadStore.files.filter(f => ids.has(f.id) && f.status === 'done').length
  return `正在提交 ${done}/${ids.size}…`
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

// 新文件加入后滚到列表末尾，文件多时也能看到刚添加的项
const fileListRef = ref(null)
watch(() => uploadStore.files.length, async (next, prev) => {
  if (next <= prev) return
  await nextTick()
  const items = fileListRef.value?.querySelectorAll('.ocr-file-item')
  items?.[items.length - 1]?.scrollIntoView({ block: 'end', behavior: 'smooth' })
})

const fileStateText = (f) => {
  if (f.status === 'uploading') return '上传中'
  if (f.status === 'done') return '已提交'
  if (f.status === 'error') return f.errorMsg || '上传失败'
  return ''
}
</script>

<style scoped>
.ocr-parse-page {
  display: flex;
  flex-direction: column;
  gap: 16px;
  width: 100%;
  padding: 18px 20px 28px;
  background: var(--ocr-page);
  color: var(--ocr-text);
}

.ocr-parse-header {
  display: flex;
  align-items: center;
  gap: 14px;
  flex-wrap: wrap;
}

.ocr-parse-back {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 5px 10px;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-item);
  background: var(--ocr-panel);
  color: var(--ocr-muted);
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s, color 0.15s;
}

.ocr-parse-back:hover {
  border-color: var(--ocr-accent);
  color: var(--ocr-text);
}

.ocr-parse-back:focus-visible {
  outline: 2px solid var(--ocr-accent);
  outline-offset: 2px;
}

.ocr-parse-heading {
  display: flex;
  align-items: baseline;
  gap: 6px;
}

.ocr-parse-brand {
  color: var(--ocr-muted);
  font-size: 18px;
  font-weight: 500;
}

.ocr-parse-divider { color: var(--ocr-muted-weak); }

.ocr-parse-title {
  color: var(--ocr-text);
  font-size: 20px;
  font-weight: 600;
}

/* 桌面两栏：左上传，右设置 */
.ocr-parse-grid {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 360px;
  gap: 20px;
  align-items: start;
  width: 100%;
  max-width: 1320px;
  margin: 0 auto;
}

.ocr-parse-main {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 16px;
  padding: 20px;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-panel);
  background: var(--ocr-panel);
  box-shadow: var(--ocr-shadow-panel);
}

.ocr-parse-intro-title {
  color: var(--ocr-text);
  font-size: 18px;
  font-weight: 600;
}

.ocr-parse-intro-desc {
  margin-top: 4px;
  color: var(--ocr-muted);
  font-size: 12.5px;
}

.ocr-parse-empty {
  padding: 18px 12px;
  border: 1px dashed var(--ocr-border);
  border-radius: var(--ocr-radius-control);
  color: var(--ocr-muted-weak);
  font-size: 12px;
  text-align: center;
}

.ocr-parse-files { display: flex; flex-direction: column; gap: 8px; }

.ocr-uploader :deep(.el-upload) { width: 100%; }

.ocr-uploader :deep(.el-upload-dragger) {
  padding: 34px 16px;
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
  gap: 5px;
}

.ocr-dropzone-icon {
  margin-bottom: 4px;
  color: var(--ocr-accent);
  font-size: 36px;
}

.ocr-dropzone-title {
  color: var(--ocr-text);
  font-size: 14px;
  font-weight: 500;
}

.ocr-dropzone-hint {
  color: var(--ocr-muted);
  font-size: 11.5px;
  line-height: 1.5;
}

.ocr-parse-settings {
  min-width: 0;
}

.ocr-settings-card {
  display: flex;
  flex-direction: column;
  gap: 12px;
  padding: 18px;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-panel);
  background: var(--ocr-panel);
  box-shadow: var(--ocr-shadow-panel);
}

.ocr-settings-head {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}

.ocr-settings-title {
  color: var(--ocr-text);
  font-size: 15px;
  font-weight: 600;
}

.ocr-file-summary {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding: 10px;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-control);
  background: var(--ocr-panel-sub);
}

.ocr-file-summary-text {
  display: flex;
  min-width: 0;
  flex-direction: column;
  gap: 2px;
}

.ocr-file-summary-title {
  color: var(--ocr-text);
  font-size: 12.5px;
  font-weight: 500;
}

.ocr-file-summary-meta {
  color: var(--ocr-muted);
  font-size: 10.5px;
  line-height: 1.5;
}

.ocr-choose-button { flex: 0 0 auto; }

.ocr-settings-block {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding-top: 10px;
  border-top: 1px solid var(--ocr-border);
}

.ocr-block-title {
  color: var(--ocr-text);
  font-size: 12px;
  font-weight: 600;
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
.ocr-ppocrv6-hint { margin: -4px 0 0; }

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

/* 右列提交区粘在视口底部，设置再长也能直接开始解析 */
.ocr-parse-actions {
  position: sticky;
  bottom: 0;
  z-index: 2;
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding-top: 10px;
  border-top: 1px solid var(--ocr-border);
  background: var(--ocr-panel);
}

.ocr-parse-actions :deep(.el-button + .el-button) { margin-left: 0; }
.ocr-submit-button { width: 100%; }

.ocr-file-meta {
  color: var(--ocr-muted);
  font-family: var(--ocr-font-mono);
  font-size: 10.5px;
}

.ocr-file-list {
  display: flex;
  flex-direction: column;
  gap: 6px;
  max-height: 360px;
  overflow-y: auto;
}

.ocr-file-item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 7px 9px;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-item);
  background: var(--ocr-panel-sub);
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
/* 失败原因可能较长：允许换行并放宽宽度，触屏也能看到完整文案 */
.ocr-file-state.is-error {
  max-width: 220px;
  overflow: visible;
  color: var(--ocr-danger);
  background: var(--ocr-danger-bg);
  line-height: 1.4;
  text-align: right;
  text-overflow: clip;
  white-space: normal;
  overflow-wrap: anywhere;
}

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

/* 窄屏单列：设置面板落到上传区下方，页面无横向滚动 */
@media (max-width: 1000px) {
  .ocr-parse-page { padding: 14px 12px 22px; }

  .ocr-parse-grid {
    grid-template-columns: minmax(0, 1fr);
    gap: 16px;
  }

  .ocr-parse-main { padding: 16px; }

  .ocr-parse-actions {
    position: static;
    padding-bottom: 2px;
  }
}
</style>
