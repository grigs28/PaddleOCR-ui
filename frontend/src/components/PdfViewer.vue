<template>
  <div class="pdf-viewer">
    <div v-if="error" class="pdf-empty">{{ error }}</div>
    <div v-else ref="scroller" class="pdf-scroll" @scroll.passive="onScroll">
      <div
        v-for="n in numPages"
        :key="n"
        :ref="(el) => setWrap(n, el)"
        class="pdf-page-wrap"
        :data-page="n"
        @click="onPageClick(n)"
      >
        <canvas :ref="(el) => setCanvas(n, el)" class="pdf-canvas"></canvas>
        <div
          v-if="highlightPage === n && highlightBox"
          class="pdf-bbox"
          :style="bboxStyle"
        ></div>
      </div>
    </div>
  </div>
</template>

<script setup>
import { ref, computed, nextTick, onMounted, onBeforeUnmount, watch } from 'vue'
import * as pdfjsLib from 'pdfjs-dist'
import pdfWorkerUrl from 'pdfjs-dist/build/pdf.worker.min.mjs?url'

pdfjsLib.GlobalWorkerOptions.workerSrc = pdfWorkerUrl

const props = defineProps({
  url: { type: String, default: '' },
})
const emit = defineEmits(['page-change', 'page-click'])

const scroller = ref(null)
const numPages = ref(0)
const error = ref('')
const highlightPage = ref(0)
const highlightBox = ref(null)

const wraps = new Map()
const canvases = new Map()
const rendered = new Set()

let pdfDoc = null
let observer = null
let rafId = 0
let currentPage = 1
let suppressUntil = 0
let lastWidth = 0

const bboxStyle = computed(() => {
  const b = highlightBox.value
  if (!b) return {}
  return {
    left: `${b[0] * 100}%`,
    top: `${b[1] * 100}%`,
    width: `${(b[2] - b[0]) * 100}%`,
    height: `${(b[3] - b[1]) * 100}%`,
  }
})

function setWrap(n, el) {
  if (el) wraps.set(n, el)
}

function setCanvas(n, el) {
  if (el) canvases.set(n, el)
}

function cleanup() {
  if (observer) {
    observer.disconnect()
    observer = null
  }
  wraps.clear()
  canvases.clear()
  rendered.clear()
  pdfDoc = null
  numPages.value = 0
  highlightPage.value = 0
  highlightBox.value = null
}

async function load() {
  cleanup()
  error.value = ''
  if (!props.url) return
  try {
    pdfDoc = await pdfjsLib.getDocument({ url: props.url, withCredentials: true }).promise
    numPages.value = pdfDoc.numPages
    await nextTick()
    setupObserver()
    const first = wraps.get(1)
    if (first) renderPage(1)
  } catch (e) {
    error.value = 'PDF 加载失败'
  }
}

function setupObserver() {
  observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) {
          renderPage(Number(entry.target.dataset.page))
        }
      }
    },
    { root: scroller.value, rootMargin: '600px 0px' }
  )
  wraps.forEach((el) => observer.observe(el))
}

async function renderPage(n) {
  if (!pdfDoc || !n || rendered.has(n)) return
  rendered.add(n)
  const page = await pdfDoc.getPage(n)
  const canvas = canvases.get(n)
  const wrap = wraps.get(n)
  if (!canvas || !wrap) return
  const base = page.getViewport({ scale: 1 })
  const width = Math.max(240, (scroller.value?.clientWidth || 800) - 24)
  const scale = width / base.width
  const viewport = page.getViewport({ scale })
  const ratio = window.devicePixelRatio || 1
  canvas.width = Math.floor(viewport.width * ratio)
  canvas.height = Math.floor(viewport.height * ratio)
  canvas.style.width = '100%'
  canvas.style.height = 'auto'
  const ctx = canvas.getContext('2d')
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0)
  await page.render({ canvasContext: ctx, viewport }).promise
  wrap.style.minHeight = '0'
}

function onScroll() {
  if (rafId) return
  rafId = requestAnimationFrame(() => {
    rafId = 0
    updatePageFromScroll()
  })
}

function updatePageFromScroll() {
  if (!scroller.value || !wraps.size) return
  const top = scroller.value.getBoundingClientRect().top
  let best = currentPage
  let bestDistance = Infinity
  for (const [n, el] of wraps) {
    const distance = Math.abs(el.getBoundingClientRect().top - top - 8)
    if (distance < bestDistance) {
      bestDistance = distance
      best = n
    }
  }
  if (best !== currentPage) {
    currentPage = best
    if (Date.now() > suppressUntil) emit('page-change', best)
  }
}

function onPageClick(n) {
  emit('page-click', n)
}

function scrollToPage(n) {
  const el = wraps.get(Number(n))
  if (!el) return
  suppressUntil = Date.now() + 700
  currentPage = Number(n)
  el.scrollIntoView({ block: 'start', behavior: 'smooth' })
}

function highlight(pageNumber, bbox) {
  highlightPage.value = Number(pageNumber) || 0
  highlightBox.value = Array.isArray(bbox) && bbox.length === 4 ? bbox : null
  if (highlightPage.value) {
    const el = wraps.get(highlightPage.value)
    if (el && scroller.value) {
      const rect = el.getBoundingClientRect()
      const view = scroller.value.getBoundingClientRect()
      if (rect.top < view.top || rect.bottom > view.bottom) {
        suppressUntil = Date.now() + 700
        el.scrollIntoView({ block: 'nearest', behavior: 'smooth' })
      }
    }
  }
}

function clearHighlight() {
  highlightPage.value = 0
  highlightBox.value = null
}

function onResize() {
  const width = scroller.value?.clientWidth || 0
  if (!width || Math.abs(width - lastWidth) < 24) return
  lastWidth = width
  if (!pdfDoc) return
  rendered.clear()
  const visible = []
  for (const [n, el] of wraps) {
    const rect = el.getBoundingClientRect()
    if (rect.bottom > 0 && rect.top < window.innerHeight + 600) visible.push(n)
  }
  visible.forEach((n) => renderPage(n))
}

onMounted(() => {
  lastWidth = scroller.value?.clientWidth || 0
  load()
  window.addEventListener('resize', onResize)
})

onBeforeUnmount(() => {
  window.removeEventListener('resize', onResize)
  cleanup()
})

watch(() => props.url, load)

defineExpose({ scrollToPage, highlight, clearHighlight, getCurrentPage: () => currentPage })
</script>

<style scoped>
.pdf-viewer,
.pdf-scroll {
  height: 100%;
  min-height: 0;
}
.pdf-scroll {
  overflow: auto;
  background: #eef2f9;
  padding: 12px;
  box-sizing: border-box;
}
.pdf-page-wrap {
  position: relative;
  width: 100%;
  max-width: 1100px;
  margin: 0 auto 14px;
  min-height: 320px;
  background: #fff;
  box-shadow: 0 8px 20px rgba(33, 116, 253, 0.05);
  border-radius: 8px;
  overflow: hidden;
}
.pdf-canvas {
  display: block;
}
.pdf-bbox {
  position: absolute;
  border: 2px solid #2174fd;
  background: rgba(33, 116, 253, 0.14);
  pointer-events: none;
  box-sizing: border-box;
}
.pdf-empty {
  display: flex;
  align-items: center;
  justify-content: center;
  height: 100%;
  color: #98a2b3;
  font-size: 14px;
}
</style>
