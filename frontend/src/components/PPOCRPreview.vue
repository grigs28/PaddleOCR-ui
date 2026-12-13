<template>
  <div class="ppocr-preview">
    <div v-if="pages.length" class="ppocr-toolbar">
      <button type="button" class="ppocr-nav" title="上一页" aria-label="上一页"
        :disabled="displayPage <= 1" @click="goPage(-1)">‹</button>
      <span class="ppocr-page-count">{{ displayPage }} / {{ pageTotal }} 页</span>
      <button type="button" class="ppocr-nav" title="下一页" aria-label="下一页"
        :disabled="displayPage >= pageTotal" @click="goPage(1)">›</button>
      <el-slider :model-value="zoom" :min="20" :max="200" style="width: 120px;" size="small"
        @update:model-value="$emit('zoom-change', $event)" />
      <span class="ppocr-zoom">{{ zoom }}%</span>
    </div>

    <div v-if="!pages.length" class="ppocr-empty">暂无可视化文字层</div>
    <div v-else ref="stageRef" class="ppocr-stage">
      <div v-if="!currentPageData" class="ppocr-empty">本页没有数据</div>
      <div v-else class="ppocr-panel" :data-page="currentPageData.pageNumber"
        :style="panelStyle">
        <div v-if="positionedLines.length === 0" class="ppocr-empty-page">
          {{ currentPageData.blocks?.length ? '本页文字缺少可定位坐标' : '本页无文字' }}
        </div>
        <span v-for="line in positionedLines" :key="line.key" :ref="(el) => registerLineRef(line.key, el)"
          class="ppocr-line" :class="{ 'is-active': line.key === activeBlockKey }"
          :data-block-key="line.key" :style="lineStyle(line)" :title="line.title"
          @click="selectLine(line)">{{ line.text }}</span>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { bboxToPercentRect } from '../utils/pdfGeometry.js'
import { clampPageNumber, findPageByNumber, pageCountOf } from '../utils/resultView.js'

const props = defineProps({
  pages: { type: Array, default: () => [] },
  currentPage: { type: Number, default: 1 },
  zoom: { type: Number, default: 100 },
  activeBlockKey: { type: String, default: null },
  syncSource: { type: String, default: null },
  fallbackWidth: { type: Number, default: null },
  fallbackHeight: { type: Number, default: null },
})

const emit = defineEmits(['page-change', 'zoom-change', 'block-select'])

const stageRef = ref(null)
const lineElements = new Map()

const pageTotal = computed(() => pageCountOf(props.pages))
const displayPage = computed(() => clampPageNumber(props.currentPage, pageTotal.value))
// 按 pageNumber 取页，缺页/跳页时不因数组下标错位
const currentPageData = computed(() => findPageByNumber(props.pages, displayPage.value))

function positiveNumber(value) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null
}

// 页宽高缺失时与 PDF 实际视口统一；仍缺失才回退默认画布
const pageWidth = computed(() => (
  positiveNumber(currentPageData.value?.width)
  || positiveNumber(props.fallbackWidth)
  || 800
))
const pageHeight = computed(() => (
  positiveNumber(currentPageData.value?.height)
  || positiveNumber(props.fallbackHeight)
  || 600
))

const scale = computed(() => (Number.isFinite(props.zoom) ? Math.max(0.2, props.zoom / 100) : 1))

const positionedLines = computed(() => {
  const page = currentPageData.value
  if (!page || !Array.isArray(page.blocks)) return []
  const width = pageWidth.value
  const height = pageHeight.value
  const lines = []
  for (const block of page.blocks) {
    const rect = bboxToPercentRect(block?.bbox, width, height)
    if (!rect) continue
    const score = block.raw?.score
    lines.push({
      key: block.key,
      text: block.content || '',
      rect,
      title: typeof score === 'number' ? `${block.content || ''} (${Math.round(score * 100)}%)` : (block.content || ''),
    })
  }
  return lines
})

const panelStyle = computed(() => ({
  width: `${pageWidth.value * scale.value}px`,
  height: `${pageHeight.value * scale.value}px`,
}))

function lineStyle(line) {
  const heightPx = (line.rect.height / 100) * pageHeight.value * scale.value
  return {
    left: `${line.rect.left}%`,
    top: `${line.rect.top}%`,
    width: `${line.rect.width}%`,
    height: `${line.rect.height}%`,
    fontSize: `${Math.max(8, heightPx * 0.72)}px`,
    lineHeight: `${heightPx}px`,
  }
}

function registerLineRef(key, element) {
  if (element) lineElements.set(key, element)
  else lineElements.delete(key)
}

function selectLine(line) {
  if (!line?.key) return
  if (line.key === props.activeBlockKey && props.syncSource === 'text') return
  emit('block-select', line.key)
}

function goPage(delta) {
  const next = clampPageNumber(displayPage.value + delta, pageTotal.value)
  if (next !== displayPage.value) emit('page-change', next)
}

// PDF 点击块后把当前页对应行滚动到视口中部；文本自身点击不触发滚动
watch(
  [() => props.activeBlockKey, () => props.currentPage],
  async () => {
    if (!props.activeBlockKey || props.syncSource === 'text') return
    await nextTick()
    const stage = stageRef.value
    const element = lineElements.get(props.activeBlockKey)
    if (!stage || !element) return
    const stageRect = stage.getBoundingClientRect()
    const elementRect = element.getBoundingClientRect()
    const targetTop = stage.scrollTop
      + (elementRect.top - stageRect.top)
      + elementRect.height / 2
      - stage.clientHeight / 2
    const targetLeft = stage.scrollLeft
      + (elementRect.left - stageRect.left)
      + elementRect.width / 2
      - stage.clientWidth / 2
    stage.scrollTop = Math.max(0, targetTop)
    stage.scrollLeft = Math.max(0, targetLeft)
  },
)
</script>

<style scoped>
.ppocr-preview {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
}

.ppocr-toolbar {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  border-bottom: 1px solid var(--ocr-border);
  background: var(--ocr-pdf-toolbar);
  color: var(--ocr-muted);
  font-size: 12px;
}

.ppocr-nav {
  width: 24px;
  height: 24px;
  padding: 0;
  border: 1px solid var(--ocr-border);
  border-radius: 6px;
  background: var(--ocr-pdf-toolbar);
  color: var(--ocr-muted);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
}

.ppocr-nav:hover:not(:disabled) {
  border-color: var(--ocr-accent);
  color: var(--ocr-accent);
}

.ppocr-nav:disabled {
  color: var(--ocr-muted-weak);
  cursor: not-allowed;
}

.ppocr-page-count,
.ppocr-zoom {
  font-family: var(--ocr-font-mono, ui-monospace, monospace);
  white-space: nowrap;
}

.ppocr-stage {
  flex: 1 1 auto;
  display: flex;
  justify-content: center;
  min-height: 0;
  padding: 16px;
  overflow: auto;
  background: var(--ocr-pdf-stage);
}

.ppocr-panel {
  position: relative;
  flex-shrink: 0;
  align-self: flex-start;
  background: var(--ocr-pdf-page);
  box-shadow: var(--ocr-shadow-page);
}

.ppocr-line {
  position: absolute;
  display: flex;
  align-items: center;
  justify-content: center;
  overflow: hidden;
  border-radius: 2px;
  /* 白纸在深浅主题下都保持白色，文字固定用深色 */
  color: #303133;
  white-space: nowrap;
  cursor: pointer;
  transition: background-color 0.15s ease, box-shadow 0.15s ease;
}

.ppocr-line:hover {
  background: var(--ocr-pdf-overlay);
  z-index: 1;
}

.ppocr-line.is-active {
  background: var(--ocr-pdf-overlay-active);
  box-shadow: inset 0 0 0 1px var(--ocr-pdf-overlay-border);
  z-index: 2;
}

.ppocr-empty,
.ppocr-empty-page {
  padding: 40px 16px;
  color: var(--ocr-muted-weak);
  font-size: 13px;
  text-align: center;
}

.ppocr-empty-page {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}
</style>
