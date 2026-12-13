<template>
  <div class="pdf-viewer">
    <div class="pdf-toolbar">
      <div class="pdf-nav">
        <button type="button" class="pdf-icon-btn" title="上一页" aria-label="上一页"
          :disabled="!canPrev" @click="goPrev">‹</button>
        <input class="pdf-page-input" type="number" min="1" :max="numPages || 1"
          :value="pageInput" :disabled="!numPages" aria-label="页码"
          @change="commitPageInput" @keydown.enter.prevent="commitPageInput" />
        <span class="pdf-page-total">/ {{ numPages || '–' }}</span>
        <button type="button" class="pdf-icon-btn" title="下一页" aria-label="下一页"
          :disabled="!canNext" @click="goNext">›</button>
      </div>
      <div class="pdf-zoom">
        <button type="button" class="pdf-icon-btn" title="缩小" aria-label="缩小"
          :disabled="!numPages" @click="zoomOut">−</button>
        <input class="pdf-zoom-input" type="number" min="25" max="400" step="5"
          :value="zoomPercent" :disabled="!numPages" aria-label="缩放百分比"
          @change="commitZoomInput" @keydown.enter.prevent="commitZoomInput" />
        <span class="pdf-zoom-unit">%</span>
        <button type="button" class="pdf-icon-btn" title="放大" aria-label="放大"
          :disabled="!numPages" @click="zoomIn">＋</button>
        <button type="button" class="pdf-fit-btn" :class="{ 'is-active': fitMode }"
          :disabled="!numPages" @click="toggleFitWidth">适应宽度</button>
      </div>
    </div>

    <div ref="stageRef" class="pdf-stage" :data-task-id="taskId ?? ''">
      <div v-if="!src" class="pdf-placeholder">暂无 PDF 文件</div>
      <div v-else-if="error" class="pdf-placeholder is-error">
        <div>{{ error }}</div>
        <button type="button" class="pdf-retry" @click="reload">重试</button>
      </div>
      <div v-else-if="!numPages" class="pdf-placeholder">PDF 加载中…</div>
      <div v-else class="pdf-page" :style="pageStyle">
        <canvas ref="canvasRef" class="pdf-canvas" :data-page="renderedPage || currentDisplayPage"></canvas>
        <div class="pdf-overlay">
          <button v-for="hotspot in overlayBlocks" :key="hotspot.key" type="button" class="pdf-hotspot"
            :class="{ 'is-active': hotspot.key === activeKey }" :style="hotspotStyle(hotspot.rect)"
            :data-block-key="hotspot.key" :title="hotspot.content || hotspot.label || hotspot.key"
            :aria-label="hotspot.content || hotspot.label || hotspot.key"
            @click="selectBlock(hotspot.key)"></button>
        </div>
        <div v-if="loading || rendering" class="pdf-rendering">{{ loading ? 'PDF 加载中…' : '渲染中…' }}</div>
        <div v-if="pageError" class="pdf-page-error">
          <span>{{ pageError }}</span>
          <button type="button" class="pdf-retry" @click="retryPage">重试</button>
        </div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { getDocument, GlobalWorkerOptions } from 'pdfjs-dist'
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'
import {
  activeOverlayKey,
  canvasRenderScale,
  clampZoomScale,
  isRenderablePageSize,
  pageOverlayBlocks,
  scaledPageSize,
} from '../utils/pdfGeometry.js'
import { createPdfDocumentOptions } from '../utils/pdfDocumentOptions.js'

// Vite 会把 worker 作为资源输出；必须与 pdfjs-dist 同版本
GlobalWorkerOptions.workerSrc = pdfWorkerUrl

const PDFJS_ASSET_BASE = '/pdfjs/'
const STAGE_PADDING = 12

const props = defineProps({
  src: { type: String, default: '' },
  taskId: { type: Number, default: null },
  pages: { type: Array, default: () => [] },
  currentPage: { type: Number, default: 1 },
  activeBlockKey: { type: String, default: null },
  scale: { type: Number, default: 1 },
  overlayEnabled: { type: Boolean, default: true },
  syncSource: { type: String, default: null },
})

const emit = defineEmits(['page-change', 'scale-change', 'block-select', 'page-size'])

const stageRef = ref(null)
const canvasRef = ref(null)
const stageSize = ref({ width: 0, height: 0 })
const baseSize = ref({ width: 0, height: 0 })
const pdfDoc = shallowRef(null)
const numPages = ref(0)
const loading = ref(false)
const rendering = ref(false)
const error = ref('')
const pageError = ref('')
const renderedPage = ref(0)
const pageInput = ref(1)
const fitMode = ref(false)

let loadingTask = null
let pageProxy = null
let renderTask = null
let loadSeq = 0
let renderSeq = 0
let resizeObserver = null

function clampPage(value) {
  const max = numPages.value || 1
  const parsed = Number.isFinite(value) ? Math.trunc(value) : 1
  return Math.min(max, Math.max(1, parsed))
}

function isCancelled(reason) {
  return reason?.name === 'RenderingCancelledException'
    || reason?.name === 'AbortException'
    || /Loading aborted/i.test(reason?.message || '')
}

const currentDisplayPage = computed(() => clampPage(props.currentPage))
const canPrev = computed(() => numPages.value > 0 && currentDisplayPage.value > 1)
const canNext = computed(() => numPages.value > 0 && currentDisplayPage.value < numPages.value)

const fitScale = computed(() => {
  const available = stageSize.value.width - 1
  if (!baseSize.value.width || available <= 0) return null
  return clampZoomScale(available / baseSize.value.width)
})

const effectiveScale = computed(() => {
  if (fitMode.value && fitScale.value) return fitScale.value
  return clampZoomScale(props.scale)
})

const zoomPercent = computed(() => Math.round(effectiveScale.value * 100))

const pageStyle = computed(() => {
  const display = scaledPageSize(baseSize.value.width, baseSize.value.height, effectiveScale.value)
  if (!display) return {}
  return { width: `${display.width}px`, height: `${display.height}px` }
})

const currentPageData = computed(() => {
  const pageNumber = currentDisplayPage.value
  return (props.pages || []).find((page) => page && page.pageNumber === pageNumber) || null
})

// PP-OCRv6 页宽高可能为 null；此时用 PDF 实际页尺寸回退，仍无法定位则不产生热点
// 新页渲染完成前不展示旧页热点，避免页切换瞬间使用上一页尺寸
const overlayBlocks = computed(() => {
  if (!props.overlayEnabled) return []
  if (renderedPage.value !== currentDisplayPage.value) return []
  return pageOverlayBlocks(
    currentPageData.value,
    baseSize.value.width,
    baseSize.value.height,
  )
})

// 切换任务后残留的旧活动块 key 不在当前页热点中，不会高亮
const activeKey = computed(() => activeOverlayKey(overlayBlocks.value, props.activeBlockKey))

function hotspotStyle(rect) {
  return {
    left: `${rect.left}%`,
    top: `${rect.top}%`,
    width: `${rect.width}%`,
    height: `${rect.height}%`,
  }
}

function cancelActiveRender() {
  if (!renderTask) return
  try { renderTask.cancel() } catch { /* 渲染任务已结束 */ }
  renderTask = null
}

function clearCanvas() {
  const canvas = canvasRef.value
  if (!canvas) return
  canvas.width = 0
  canvas.height = 0
}

function cleanupPage(page) {
  if (!page?.cleanup) return
  try {
    const result = page.cleanup()
    // pdfjs-dist v5 的 cleanup 返回 Promise；拒绝时安全忽略，避免未捕获异常
    if (result?.catch) result.catch(() => {})
  } catch { /* 页面已释放 */ }
}

function destroyDocument() {
  renderSeq += 1
  cancelActiveRender()
  cleanupPage(pageProxy)
  pageProxy = null
  pdfDoc.value = null
  numPages.value = 0
  renderedPage.value = 0
  pageError.value = ''
  baseSize.value = { width: 0, height: 0 }
  emit('page-size', null)
  clearCanvas()
}

function destroyLoadingTask() {
  const task = loadingTask
  loadingTask = null
  if (!task) return
  try {
    const result = task.destroy()
    if (result?.catch) result.catch(() => {})
  } catch { /* 加载任务已销毁 */ }
}

async function renderCurrentPage() {
  const doc = pdfDoc.value
  if (!doc) return

  const requestId = ++renderSeq
  cancelActiveRender()
  rendering.value = true
  // 页级错误不进入整份文档错误分支，canvas 保留以便重试/换页恢复
  pageError.value = ''
  const pageChanged = renderedPage.value !== currentDisplayPage.value

  try {
    // 错误恢复后 canvas 可能刚重新出现，先等一次 DOM 更新
    await nextTick()
    if (requestId !== renderSeq || doc !== pdfDoc.value) return

    const page = await doc.getPage(currentDisplayPage.value)
    if (requestId !== renderSeq || doc !== pdfDoc.value) return

    if (pageProxy && pageProxy !== page) cleanupPage(pageProxy)
    pageProxy = page

    const base = page.getViewport({ scale: 1 })
    // 异常页尺寸必须在写入 baseSize / canvas 前拒绝，避免占位和超大分配
    if (!isRenderablePageSize(base.width, base.height)) {
      pageError.value = 'PDF 页面尺寸异常，无法渲染'
      return
    }
    baseSize.value = { width: base.width, height: base.height }
    // 把 PDF 实际视口尺寸交给结果面板，PP-OCRv6 缺页尺寸时用它回退
    emit('page-size', { width: base.width, height: base.height })

    const display = scaledPageSize(base.width, base.height, effectiveScale.value)
    const renderScale = canvasRenderScale(
      base.width,
      base.height,
      effectiveScale.value,
      window.devicePixelRatio || 1,
    )
    if (!display || !renderScale) {
      pageError.value = 'PDF 页面尺寸异常，无法渲染'
      return
    }

    let canvas = canvasRef.value
    if (!canvas) {
      await nextTick()
      canvas = canvasRef.value
    }
    if (!canvas) {
      pageError.value = 'PDF 画布未就绪，请重试'
      return
    }

    const context = canvas.getContext('2d')
    if (!context) {
      pageError.value = '无法创建 PDF 画布，请重试'
      return
    }

    canvas.width = Math.max(1, Math.floor(base.width * renderScale))
    canvas.height = Math.max(1, Math.floor(base.height * renderScale))
    const viewport = page.getViewport({ scale: renderScale })

    let task
    try {
      task = page.render({ canvasContext: context, viewport })
    } catch (reason) {
      if (!isCancelled(reason)) pageError.value = 'PDF 渲染失败，请重试'
      return
    }
    renderTask = task

    try {
      await task.promise
      if (requestId === renderSeq && doc === pdfDoc.value) {
        renderedPage.value = currentDisplayPage.value
        // 仅换页回到顶部；缩放不改变滚动位置
        if (pageChanged && stageRef.value) stageRef.value.scrollTop = 0
      }
    } catch (reason) {
      if (!isCancelled(reason) && requestId === renderSeq) {
        pageError.value = 'PDF 渲染失败，请重试'
      }
    } finally {
      if (renderTask === task) renderTask = null
    }
  } catch (reason) {
    if (requestId === renderSeq && !isCancelled(reason)) {
      pageError.value = 'PDF 页面加载失败，请重试'
    }
  } finally {
    // 任何异常路径都不能让 rendering 卡在 true
    if (requestId === renderSeq) rendering.value = false
  }
}

// watcher/事件入口统一兜底，避免未捕获 rejection 或 rendering 卡死
function requestRender() {
  return renderCurrentPage().catch((reason) => {
    if (!isCancelled(reason)) pageError.value = 'PDF 渲染失败，请重试'
    rendering.value = false
  })
}

function retryPage() {
  pageError.value = ''
  requestRender()
}

async function loadDocument() {
  const seq = ++loadSeq
  destroyLoadingTask()
  destroyDocument()
  error.value = ''
  rendering.value = false
  loading.value = true

  if (!props.src) {
    loading.value = false
    return
  }

  let task
  try {
    task = getDocument(createPdfDocumentOptions({
      url: props.src,
      assetBase: PDFJS_ASSET_BASE,
    }))
  } catch {
    loading.value = false
    error.value = 'PDF 加载失败'
    return
  }
  loadingTask = task

  try {
    const doc = await task.promise
    if (seq !== loadSeq) {
      try { await doc.destroy() } catch { /* 旧任务已丢弃 */ }
      return
    }
    pdfDoc.value = doc
    numPages.value = doc.numPages || 0
    pageInput.value = clampPage(props.currentPage)
    await nextTick()
    await requestRender()
  } catch (reason) {
    if (seq !== loadSeq) return
    if (!isCancelled(reason)) error.value = 'PDF 加载失败'
  } finally {
    if (seq === loadSeq) loading.value = false
  }
}

function reload() {
  loadDocument()
}

watch([() => props.src, () => props.taskId], () => {
  loadDocument()
})

watch(currentDisplayPage, () => {
  pageInput.value = clampPage(props.currentPage)
  if (pdfDoc.value) requestRender()
})

watch(effectiveScale, () => {
  if (pdfDoc.value) requestRender()
})

// 适应宽度时把当前实际比例同步回全局偏好
watch(fitScale, (value) => {
  if (fitMode.value && value) emit('scale-change', value)
})

watch(numPages, () => {
  pageInput.value = clampPage(props.currentPage)
})

function goPrev() {
  if (canPrev.value) emit('page-change', currentDisplayPage.value - 1)
}

function goNext() {
  if (canNext.value) emit('page-change', currentDisplayPage.value + 1)
}

function commitPageInput(event) {
  const parsed = Number.parseInt(event.target.value, 10)
  if (!Number.isFinite(parsed)) {
    // 非法/空输入恢复当前页，不清空也不跳到第 1 页
    pageInput.value = currentDisplayPage.value
    event.target.value = String(currentDisplayPage.value)
    return
  }
  const next = clampPage(parsed)
  pageInput.value = next
  event.target.value = String(next)
  if (next !== props.currentPage) emit('page-change', next)
}

function applyScale(value) {
  fitMode.value = false
  emit('scale-change', clampZoomScale(value))
}

function zoomIn() {
  applyScale(effectiveScale.value + 0.25)
}

function zoomOut() {
  applyScale(effectiveScale.value - 0.25)
}

function commitZoomInput(event) {
  const percent = Number.parseInt(event.target.value, 10)
  const next = Number.isFinite(percent) ? clampZoomScale(percent / 100) : effectiveScale.value
  event.target.value = String(Math.round(next * 100))
  applyScale(next)
}

function toggleFitWidth() {
  fitMode.value = !fitMode.value
  if (fitMode.value && fitScale.value) emit('scale-change', fitScale.value)
}

function selectBlock(key) {
  emit('block-select', key)
}

// 结果面板点击块后，把对应热点滚动到 stage 视口中部。
// 只有来源为 text 才滚动，PDF 自身点击不会触发，避免联动回环。
async function scrollActiveBlockToCenter() {
  if (!props.activeBlockKey || props.syncSource !== 'text') return
  await nextTick()
  if (!props.activeBlockKey || props.syncSource !== 'text') return
  // 等待当前页渲染完成，避免用上一页的热点位置计算
  if (renderedPage.value !== currentDisplayPage.value) return
  const stage = stageRef.value
  if (!stage) return
  const hotspot = Array.from(stage.querySelectorAll('.pdf-hotspot'))
    .find((element) => element.dataset.blockKey === props.activeBlockKey)
  if (!hotspot) return
  const stageRect = stage.getBoundingClientRect()
  const hotspotRect = hotspot.getBoundingClientRect()
  const targetTop = stage.scrollTop
    + (hotspotRect.top - stageRect.top)
    + hotspotRect.height / 2
    - stage.clientHeight / 2
  const targetLeft = stage.scrollLeft
    + (hotspotRect.left - stageRect.left)
    + hotspotRect.width / 2
    - stage.clientWidth / 2
  stage.scrollTop = Math.max(0, targetTop)
  stage.scrollLeft = Math.max(0, targetLeft)
}

watch(
  [() => props.activeBlockKey, () => props.syncSource, renderedPage, currentDisplayPage],
  () => { scrollActiveBlockToCenter() },
)

onMounted(() => {
  const stage = stageRef.value
  if (stage) {
    stageSize.value = { width: stage.clientWidth - STAGE_PADDING * 2, height: stage.clientHeight }
    if (typeof ResizeObserver !== 'undefined') {
      resizeObserver = new ResizeObserver((entries) => {
        const entry = entries[0]
        if (!entry) return
        stageSize.value = { width: entry.contentRect.width, height: entry.contentRect.height }
      })
      resizeObserver.observe(stage)
    }
  }
  loadDocument()
})

onBeforeUnmount(() => {
  loadSeq += 1
  destroyLoadingTask()
  destroyDocument()
  if (resizeObserver) {
    resizeObserver.disconnect()
    resizeObserver = null
  }
})
</script>

<style scoped>
.pdf-viewer {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
  background: var(--ocr-pdf-stage);
}

.pdf-toolbar {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 5px 10px;
  border-bottom: 1px solid var(--ocr-border);
  background: var(--ocr-pdf-toolbar);
}

.pdf-nav,
.pdf-zoom {
  display: flex;
  align-items: center;
  gap: 4px;
}

.pdf-icon-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 1px solid transparent;
  border-radius: 6px;
  background: transparent;
  color: var(--ocr-muted);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
}

.pdf-icon-btn:hover:not(:disabled) {
  background: var(--ocr-accent-soft);
  color: var(--ocr-accent);
}

.pdf-icon-btn:disabled {
  color: var(--ocr-muted-weak);
  cursor: not-allowed;
}

.pdf-page-input,
.pdf-zoom-input {
  width: 44px;
  height: 24px;
  padding: 0 4px;
  border: 1px solid var(--ocr-border);
  border-radius: 6px;
  background: var(--ocr-pdf-toolbar);
  color: var(--ocr-text);
  font-family: var(--ocr-font-mono, ui-monospace, monospace);
  font-size: 12px;
  text-align: center;
}

.pdf-page-input::-webkit-outer-spin-button,
.pdf-page-input::-webkit-inner-spin-button,
.pdf-zoom-input::-webkit-outer-spin-button,
.pdf-zoom-input::-webkit-inner-spin-button {
  margin: 0;
  appearance: none;
}

.pdf-page-total,
.pdf-zoom-unit {
  color: var(--ocr-muted);
  font-family: var(--ocr-font-mono, ui-monospace, monospace);
  font-size: 11.5px;
  white-space: nowrap;
}

.pdf-fit-btn {
  height: 24px;
  margin-left: 2px;
  padding: 0 8px;
  border: 1px solid var(--ocr-border);
  border-radius: 6px;
  background: var(--ocr-pdf-toolbar);
  color: var(--ocr-muted);
  font-size: 11.5px;
  cursor: pointer;
}

.pdf-fit-btn:hover:not(:disabled) {
  border-color: var(--ocr-accent);
  color: var(--ocr-accent);
}

.pdf-fit-btn.is-active {
  border-color: var(--ocr-accent);
  background: var(--ocr-accent-soft);
  color: var(--ocr-accent);
}

.pdf-fit-btn:disabled {
  color: var(--ocr-muted-weak);
  cursor: not-allowed;
}

.pdf-stage {
  flex: 1 1 auto;
  min-height: 0;
  padding: 12px;
  overflow: auto;
  background: var(--ocr-pdf-stage);
}

.pdf-page {
  position: relative;
  margin: 0 auto;
  background: var(--ocr-pdf-page);
  box-shadow: var(--ocr-shadow-page);
}

.pdf-canvas {
  display: block;
  width: 100%;
  height: 100%;
}

.pdf-overlay {
  position: absolute;
  inset: 0;
  pointer-events: none;
}

.pdf-hotspot {
  position: absolute;
  padding: 0;
  border: 1px solid var(--ocr-pdf-overlay-border);
  border-radius: 2px;
  background: var(--ocr-pdf-overlay);
  cursor: pointer;
  pointer-events: auto;
  transition: background-color 0.12s ease, border-color 0.12s ease;
}

.pdf-hotspot:hover {
  background: var(--ocr-pdf-overlay-hover);
}

.pdf-hotspot.is-active {
  border-color: var(--ocr-pdf-overlay-border);
  background: var(--ocr-pdf-overlay-active);
  box-shadow: inset 0 0 0 1px var(--ocr-pdf-overlay-border);
}

.pdf-placeholder {
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  height: 100%;
  min-height: 160px;
  color: var(--ocr-muted);
  font-size: 13px;
  text-align: center;
}

.pdf-placeholder.is-error {
  color: var(--ocr-danger);
}

.pdf-retry {
  padding: 4px 12px;
  border: 1px solid var(--ocr-border);
  border-radius: 6px;
  background: var(--ocr-pdf-toolbar);
  color: var(--ocr-muted);
  font-size: 12px;
  cursor: pointer;
}

.pdf-retry:hover {
  border-color: var(--ocr-accent);
  color: var(--ocr-accent);
}

.pdf-rendering {
  position: absolute;
  top: 8px;
  right: 8px;
  padding: 2px 8px;
  border: 1px solid var(--ocr-border);
  border-radius: 999px;
  background: var(--ocr-panel);
  color: var(--ocr-text);
  font-size: 11px;
  pointer-events: none;
}

.pdf-page-error {
  position: absolute;
  inset: 0;
  z-index: 2;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 10px;
  padding: 16px;
  background: var(--ocr-backdrop);
  color: var(--ocr-danger);
  font-size: 13px;
  text-align: center;
}
</style>
