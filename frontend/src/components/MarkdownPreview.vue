<template>
  <div class="markdown-preview">
    <div v-if="taskId" class="markdown-toolbar">
      <el-button-group>
        <el-button v-if="showBlocksTab" :type="viewMode === 'blocks' ? 'primary' : ''"
          size="small" @click="selectView('blocks')">块视图</el-button>
        <el-button v-if="showVisualTab" :type="viewMode === 'visual' ? 'primary' : ''"
          size="small" @click="selectView('visual')">可视化</el-button>
        <el-button :type="viewMode === 'md' ? 'primary' : ''"
          size="small" @click="selectView('md')">Markdown</el-button>
        <el-button :type="viewMode === 'text' ? 'primary' : ''"
          size="small" @click="selectView('text')">纯文本</el-button>
        <el-button :type="viewMode === 'json' ? 'primary' : ''"
          size="small" @click="selectView('json')">JSON</el-button>
      </el-button-group>
      <el-button size="small" @click="copyResult">复制</el-button>
    </div>

    <!-- 非 PDF 多页任务也必须能翻页：块视图/可视化/JSON 共用受控页码 -->
    <div v-if="showPagePager" class="markdown-pager">
      <button type="button" class="markdown-pager-btn" title="上一页" aria-label="上一页"
        :disabled="currentSafePage <= 1" @click="goPage(-1)">‹</button>
      <span class="markdown-pager-count">{{ currentSafePage }} / {{ pageTotal }} 页</span>
      <button type="button" class="markdown-pager-btn" title="下一页" aria-label="下一页"
        :disabled="currentSafePage >= pageTotal" @click="goPage(1)">›</button>
    </div>

    <!-- PP-OCRv6 受控文字层：只渲染当前页 -->
    <div v-if="viewMode === 'visual'" class="markdown-body-area markdown-visual">
      <PPOCRPreview v-if="pages.length" :pages="pages" :current-page="currentPage"
        :zoom="visualZoom" :active-block-key="activeBlockKey" :sync-source="syncSource"
        :fallback-width="fallbackWidth" :fallback-height="fallbackHeight"
        @page-change="$emit('page-change', $event)"
        @zoom-change="visualZoom = $event"
        @block-select="$emit('block-select', $event, currentSafePage)" />
      <div v-else class="markdown-empty">暂无可视化文字层</div>
    </div>

    <!-- VL/MinerU 块视图：只渲染当前页块 -->
    <div v-else-if="viewMode === 'blocks'" ref="blocksBodyRef" class="markdown-body-area markdown-blocks">
      <div v-if="!currentPageData" class="markdown-empty">暂无可用的分页结果</div>
      <div v-else-if="currentPageBlocks.length === 0" class="markdown-empty">本页没有可显示的块</div>
      <section v-for="block in currentPageBlocks" :key="block.key" :ref="(el) => registerBlockRef(block.key, el)"
        class="markdown-block" :class="{ 'is-active': block.key === activeBlockKey }"
        :data-page="currentPageData.pageNumber" :data-block-key="block.key"
        tabindex="0" @click="selectBlock(block)" @focus="selectBlock(block)">
        <div v-if="block.label && block.label !== 'text'" class="markdown-block-label">{{ block.label }}</div>
        <div class="markdown-body" v-html="block.html"></div>
      </section>
    </div>

    <!-- Markdown / 纯文本 / JSON -->
    <div v-else class="markdown-body-area markdown-plain">
      <div v-if="!result && viewMode !== 'json'" class="markdown-empty">选择已完成任务查看结果</div>
      <div v-else-if="viewMode === 'md'" class="markdown-body">
        <!-- 长 legacy Markdown：首屏只挂第一段，后续段逐帧追加 -->
        <template v-if="isChunkedMarkdown">
          <div v-for="(chunkHtml, chunkIndex) in chunkedHtml" :key="chunkIndex"
            class="markdown-chunk" :class="{ 'markdown-chunk--deferred': chunkIndex > 0 }"
            :data-markdown-chunk="chunkIndex" v-html="chunkHtml"></div>
        </template>
        <div v-else v-html="renderedHtml"></div>
      </div>
      <pre v-else-if="viewMode === 'text'" class="markdown-text">{{ plainText }}</pre>
      <ResultJsonView v-else-if="viewMode === 'json'" ref="jsonViewRef" :raw="resultJson"
        :pages="pages" :current-page="currentPage" :task-id="taskId" />
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { ElMessage } from 'element-plus'
import MarkdownIt from 'markdown-it'
import PPOCRPreview from './PPOCRPreview.vue'
import ResultJsonView from './ResultJsonView.vue'
import { clampPageNumber, findPageByNumber, pageCountOf } from '../utils/resultView.js'
import {
  createPreviewViewState,
  reducePreviewViewState,
} from '../utils/previewTabs.js'
import { sanitizeHtml } from '../utils/sanitizeHtml.js'
import {
  MARKDOWN_CHUNK_SIZE,
  buildMarkdownChunkPlan,
  createChunkRenderScheduler,
  isChunkedMarkdownResult,
  renderMarkdownChunk,
} from '../utils/markdownChunks.js'

const props = defineProps({
  result: { type: String, default: '' },
  resultJson: { type: [String, Object, Array], default: '' },
  taskId: { type: Number, default: null },
  pages: { type: Array, default: () => [] },
  mode: { type: String, default: 'legacy' },
  engine: { type: String, default: '' },
  currentPage: { type: Number, default: 1 },
  activeBlockKey: { type: String, default: null },
  syncSource: { type: String, default: null },
  fallbackWidth: { type: Number, default: null },
  fallbackHeight: { type: Number, default: null },
})

const emit = defineEmits(['page-change', 'block-select'])

const md = new MarkdownIt({ html: true, linkify: true, breaks: true }).enable('table')

const viewState = ref(createPreviewViewState())
const viewMode = computed(() => viewState.value.mode)
const visualZoom = ref(100)
const blocksBodyRef = ref(null)
const jsonViewRef = ref(null)
const blockElements = new Map()

// MinerU 与 VL 一样使用分页块视图；可视化文字层仍只用于 PP-OCRv6 lines。
const showBlocksTab = computed(() => props.mode === 'blocks' && props.pages.length > 0)
const showVisualTab = computed(() => props.mode === 'lines' && props.pages.length > 0)
const pageTotal = computed(() => pageCountOf(props.pages))
const currentSafePage = computed(() => clampPageNumber(props.currentPage, pageTotal.value))
// 只按 pageNumber 找页；缺页/跳页时不回退到相邻数组元素
const currentPageData = computed(() => findPageByNumber(props.pages, currentSafePage.value))
const showPagePager = computed(() => (
  pageTotal.value > 0 && ['blocks', 'visual', 'json'].includes(viewMode.value)
))

const renderedHtml = computed(() => (props.result ? sanitizeHtml(md.render(props.result)) : ''))
const plainText = computed(() => props.result || '')

// Task 3：只有 legacy 大结果进入分块路径；VL/PP 的块/文字层不产生分块 DOM。
const isChunkedMarkdown = computed(() => isChunkedMarkdownResult(props.result, {
  viewMode: viewMode.value,
  mode: props.mode,
}))
const chunkedHtml = ref([])
const resultVersion = ref(0)
let chunkPlanCache = { source: null, plan: null }

const chunkScheduler = createChunkRenderScheduler()

// 整篇 parse 只做一次；来回切换页签时复用同一 result 的分段与 references。
function getChunkPlan(source) {
  if (chunkPlanCache.source === source && chunkPlanCache.plan) return chunkPlanCache.plan
  const plan = buildMarkdownChunkPlan(md, source, { chunkSize: MARKDOWN_CHUNK_SIZE })
  chunkPlanCache = { source, plan }
  return plan
}

// 同一任务的新结果也必须有新版本号，使旧的逐帧调度立即失效。
watch(
  () => props.result,
  () => { resultVersion.value += 1 },
)

function startChunkedRender() {
  chunkScheduler.cancel()
  chunkedHtml.value = []
  if (!isChunkedMarkdown.value) return

  const source = props.result || ''
  const plan = getChunkPlan(source)
  const taskId = props.taskId
  const mode = viewMode.value
  const version = resultVersion.value

  chunkScheduler.start({
    chunks: plan.chunks,
    render: (index) => renderMarkdownChunk(md, plan.chunks[index], {
      references: plan.references,
    }),
    onUpdate: (mounted) => { chunkedHtml.value = mounted },
    shouldContinue: () => (
      props.taskId === taskId
      && viewMode.value === mode
      && resultVersion.value === version
    ),
  })
}

// 切任务、切页签、同任务新结果都取消旧调度并重新挂载。
watch(
  [() => props.taskId, viewMode, resultVersion, isChunkedMarkdown],
  startChunkedRender,
  { immediate: true },
)

onBeforeUnmount(() => {
  chunkScheduler.cancel()
  chunkPlanCache = { source: null, plan: null }
})

// 只渲染当前页块；markdown-it 生成后立即消毒
const currentPageBlocks = computed(() => {
  const page = currentPageData.value
  if (!page || !Array.isArray(page.blocks)) return []
  return page.blocks.map((block) => ({
    ...block,
    html: sanitizeHtml(md.render(block.content || '')),
  }))
})

function tabAvailability() {
  return { showVisual: showVisualTab.value, showBlocks: showBlocksTab.value }
}

function selectView(mode) {
  viewState.value = reducePreviewViewState(viewState.value, {
    ...tabAvailability(),
    selectedMode: mode,
  })
}

function registerBlockRef(key, element) {
  if (element) blockElements.set(key, element)
  else blockElements.delete(key)
}

function selectBlock(block) {
  if (!block || !block.key) return
  if (block.key === props.activeBlockKey && props.syncSource === 'text') return
  emit('block-select', block.key, currentPageData.value?.pageNumber ?? currentSafePage.value)
}

function goPage(delta) {
  const next = clampPageNumber(currentSafePage.value + delta, pageTotal.value)
  if (next !== currentSafePage.value) emit('page-change', next)
}

// 来源不是文本自身时（PDF 点击），把活动块滚动到视口中部
watch(
  [() => props.activeBlockKey, () => props.currentPage, viewMode],
  async () => {
    if (viewMode.value !== 'blocks') return
    if (!props.activeBlockKey || props.syncSource === 'text') return
    await nextTick()
    const body = blocksBodyRef.value
    const element = blockElements.get(props.activeBlockKey)
    if (!body || !element) return
    const bodyRect = body.getBoundingClientRect()
    const elementRect = element.getBoundingClientRect()
    const target = body.scrollTop
      + (elementRect.top - bodyRect.top)
      + elementRect.height / 2
      - body.clientHeight / 2
    body.scrollTop = Math.max(0, target)
  },
)

// 只有任务或引擎变化才重置用户主动选择的页签
watch(
  () => [props.taskId, props.engine],
  () => {
    visualZoom.value = 100
    viewState.value = reducePreviewViewState(viewState.value, {
      ...tabAvailability(),
      identityChanged: true,
    })
  },
)

// 结果晚到 / 页数据形态变化：用户主动选过页签就保持，未选择时进入默认块视图。
// 切换任务时 identity watch 先执行，这里再按新任务可用视图补一次默认。
watch(
  () => [props.taskId, props.engine, props.mode, props.pages.length > 0],
  () => {
    visualZoom.value = 100
    viewState.value = reducePreviewViewState(viewState.value, {
      ...tabAvailability(),
      displayChanged: true,
    })
  },
  { immediate: true },
)

function getCopyText() {
  if (viewMode.value === 'blocks') {
    return currentPageBlocks.value.map((block) => block.content || '').filter(Boolean).join('\n\n')
  }
  if (viewMode.value === 'visual') {
    const blocks = currentPageData.value?.blocks || []
    return blocks.map((block) => block.content || '').filter(Boolean).join('\n')
  }
  if (viewMode.value === 'json') {
    return jsonViewRef.value?.getCopyText?.() || ''
  }
  return props.result || ''
}

async function copyResult() {
  const text = getCopyText()
  if (!text) {
    ElMessage.warning('当前视图没有可复制的内容')
    return
  }
  try {
    // HTTP 部署下 navigator.clipboard 不可用，回退到 textarea + execCommand
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text)
    } else {
      const textarea = document.createElement('textarea')
      textarea.value = text
      textarea.style.position = 'fixed'
      textarea.style.left = '-9999px'
      document.body.appendChild(textarea)
      try {
        textarea.select()
        document.execCommand('copy')
      } finally {
        textarea.remove()
      }
    }
    ElMessage.success('已复制')
  } catch {
    ElMessage.error('复制失败，请手动选择')
  }
}
</script>

<style scoped>
.markdown-preview {
  display: flex;
  flex-direction: column;
  width: 100%;
  height: 100%;
  min-width: 0;
  min-height: 0;
}

.markdown-toolbar {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 8px;
}

.markdown-body-area {
  flex: 1 1 auto;
  min-height: 0;
  overflow: auto;
  padding: 16px;
  border-radius: 4px;
  background: var(--ocr-panel);
}

.markdown-pager {
  display: flex;
  flex: 0 0 auto;
  align-items: center;
  gap: 6px;
  margin-bottom: 8px;
  color: var(--ocr-muted);
  font-size: 12px;
}

.markdown-pager-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: 1px solid var(--ocr-border);
  border-radius: 6px;
  background: var(--ocr-panel);
  color: var(--ocr-text);
  font-size: 16px;
  line-height: 1;
  cursor: pointer;
}

.markdown-pager-btn:hover:not(:disabled) {
  border-color: var(--ocr-accent);
  color: var(--ocr-accent);
}

.markdown-pager-btn:disabled {
  color: var(--ocr-muted-weak);
  cursor: not-allowed;
}

.markdown-pager-count {
  font-family: var(--ocr-font-mono, ui-monospace, monospace);
  white-space: nowrap;
}

.markdown-visual {
  padding: 0;
}

.markdown-text {
  margin: 0;
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: anywhere;
  font-size: 14px;
}

.markdown-empty {
  padding: 40px 16px;
  color: var(--ocr-muted-weak);
  font-size: 13px;
  text-align: center;
}

/* 首屏外分段跳过屏幕外布局/绘制；首段不加，保证首屏内容立即可见。 */
.markdown-chunk--deferred {
  content-visibility: auto;
  contain-intrinsic-size: auto 1200px;
}

.markdown-block {
  position: relative;
  margin: 0 0 10px;
  padding: 8px 10px;
  border: 1px solid transparent;
  border-radius: 6px;
  outline: none;
  cursor: pointer;
  transition: background-color 0.12s ease, border-color 0.12s ease;
}

.markdown-block:hover {
  background: var(--ocr-accent-soft);
}

.markdown-block:focus-visible {
  border-color: var(--ocr-pdf-overlay-border);
}

.markdown-block.is-active {
  border-color: var(--ocr-pdf-overlay-border);
  background: var(--ocr-accent-soft);
  box-shadow: inset 0 0 0 1px var(--ocr-pdf-overlay);
}

.markdown-block-label {
  margin-bottom: 4px;
  color: var(--ocr-accent);
  font-family: var(--ocr-font-mono, ui-monospace, monospace);
  font-size: 11px;
  letter-spacing: 0.02em;
  text-transform: uppercase;
}

.markdown-body {
  font-size: 14px;
  line-height: 1.7;
  color: var(--ocr-text);
}

/* v-html 注入的子元素没有 scopeId，必须用 :deep() 才能真正命中。 */
.markdown-body :deep(h1) { font-size: 22px; margin: 20px 0 10px; padding-bottom: 6px; border-bottom: 1px solid var(--ocr-border); }
.markdown-body :deep(h2) { font-size: 18px; margin: 18px 0 8px; padding-bottom: 4px; border-bottom: 1px solid var(--ocr-border); }
.markdown-body :deep(h3) { font-size: 16px; margin: 14px 0 6px; }
.markdown-body :deep(h4),
.markdown-body :deep(h5),
.markdown-body :deep(h6) { font-size: 14px; margin: 10px 0 4px; }
.markdown-body :deep(p) { margin: 8px 0; }
.markdown-body :deep(ul),
.markdown-body :deep(ol) { padding-left: 24px; margin: 8px 0; }
.markdown-body :deep(li) { margin: 4px 0; }
.markdown-body :deep(blockquote) { margin: 8px 0; padding: 8px 16px; border-left: 4px solid var(--ocr-border-strong); background: var(--ocr-panel-sub); color: var(--ocr-muted); }
.markdown-body :deep(code) { background: var(--ocr-inline-code-bg); padding: 2px 6px; border-radius: 3px; font-size: 13px; color: var(--ocr-inline-code-text); }
.markdown-body :deep(pre) { background: var(--ocr-code-bg); padding: 12px; border-radius: 4px; overflow-x: auto; margin: 8px 0; color: var(--ocr-code-text); }
.markdown-body :deep(pre code) { background: none; padding: 0; color: inherit; }
.markdown-body :deep(img) { max-width: 100%; height: auto; margin: 8px 0; }
.markdown-body :deep(hr) { border: none; border-top: 1px solid var(--ocr-border); margin: 16px 0; }
/* 表格样式 — 单线；消毒后仍需保留正常表格 */
.markdown-body :deep(table) {
  width: 100%;
  border-collapse: collapse;
  border: none;
  border-style: solid !important;
  margin: 12px 0;
  font-size: 13px;
  table-layout: auto;
}
.markdown-body :deep(table th),
.markdown-body :deep(table td) {
  border: 1px solid var(--ocr-border);
  padding: 8px 12px;
  text-align: left;
  vertical-align: top;
  word-break: break-word;
}
.markdown-body :deep(table th) {
  background: var(--ocr-table-head-bg);
  font-weight: 600;
  color: var(--ocr-text);
}
.markdown-body :deep(table tr:hover td) {
  background: var(--ocr-accent-soft);
}
.markdown-body :deep(table tr:nth-child(even) td) {
  background: var(--ocr-zebra-bg);
}
.markdown-body :deep(table tr:nth-child(even):hover td) {
  background: var(--ocr-accent-soft);
}
.markdown-body :deep(table td[style*="text-align: center"]) {
  text-align: center;
}
</style>
