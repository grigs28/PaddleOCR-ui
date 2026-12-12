<template>
  <div ref="root" class="linked-md" @scroll.passive="onScroll">
    <div v-for="page in pages" :key="page.page_idx" class="md-page" :data-page="page.page_idx + 1">
      <div
        v-for="(block, idx) in page.blocks"
        :key="idx"
        class="md-block"
        :class="{ active: activeKey === `${page.page_idx + 1}:${idx}` }"
        :data-page="page.page_idx + 1"
        @click="onBlockClick(block, page.page_idx + 1, idx)"
        v-html="renderBlock(block)"
      ></div>
    </div>
  </div>
</template>

<script setup>
import { ref, onBeforeUnmount } from 'vue'
import MarkdownIt from 'markdown-it'

const props = defineProps({
  pages: { type: Array, default: () => [] },
  assetUrl: { type: Function, default: null },
})
const emit = defineEmits(['page-change', 'block-click'])

const md = new MarkdownIt({ html: false, linkify: true, breaks: true }).enable('table')
const root = ref(null)
const activeKey = ref('')
let rafId = 0
let currentPage = 1
let suppressUntil = 0

function renderInline(text) {
  return md.renderInline(String(text || ''))
}

function renderBlock(block) {
  const type = block?.type || 'text'
  const content = typeof block?.content === 'string' ? block.content : ''
  if (type === 'image' || block?.image_source) {
    const src = block?.image_source && props.assetUrl ? props.assetUrl(block.image_source) : ''
    const captions = Array.isArray(block?.captions)
      ? block.captions.map((c) => renderInline(c.content)).join(' ')
      : ''
    return `<figure>${src ? `<img src="${src}" loading="lazy" alt="">` : ''}${captions ? `<figcaption>${captions}</figcaption>` : ''}</figure>`
  }
  if (type === 'doc_title') return `<h1>${renderInline(content)}</h1>`
  if (type === 'paragraph_title') return `<h2>${renderInline(content)}</h2>`
  if (type === 'page_number' || type === 'header' || type === 'footer') {
    return `<div class="muted">${renderInline(content)}</div>`
  }
  if (type === 'equation' || type === 'interline_equation') {
    return `<div class="equation">${renderInline(content)}</div>`
  }
  return md.render(content)
}

function onBlockClick(block, pageNumber, idx) {
  activeKey.value = `${pageNumber}:${idx}`
  emit('block-click', block, pageNumber, idx)
}

function onScroll() {
  if (rafId) return
  rafId = requestAnimationFrame(() => {
    rafId = 0
    updatePageFromScroll()
  })
}

function updatePageFromScroll() {
  if (!root.value || Date.now() < suppressUntil) return
  const blocks = root.value.querySelectorAll('.md-block[data-page]')
  if (!blocks.length) return
  const top = root.value.getBoundingClientRect().top
  let best = currentPage
  let bestDistance = Infinity
  for (const el of blocks) {
    const distance = Math.abs(el.getBoundingClientRect().top - top - 12)
    if (distance < bestDistance) {
      bestDistance = distance
      best = Number(el.dataset.page)
    }
  }
  if (best !== currentPage) {
    currentPage = best
    emit('page-change', best)
  }
}

function scrollToPage(pageNumber) {
  if (!root.value) return
  suppressUntil = Date.now() + 700
  currentPage = Number(pageNumber)
  const el = root.value.querySelector(`.md-block[data-page="${pageNumber}"]`)
  if (el) el.scrollIntoView({ block: 'start', behavior: 'smooth' })
}

function setActive(pageNumber, idx) {
  activeKey.value = `${pageNumber}:${idx}`
}

onBeforeUnmount(() => {
  if (rafId) cancelAnimationFrame(rafId)
})

defineExpose({ scrollToPage, setActive })
</script>

<style scoped>
.linked-md {
  height: 100%;
  overflow: auto;
  padding: 18px 20px;
  box-sizing: border-box;
  background: #fff;
}
.md-page {
  margin-bottom: 8px;
}
.md-block {
  position: relative;
  padding: 6px 8px;
  border-radius: 8px;
  cursor: pointer;
  transition: background 0.15s ease;
  overflow-wrap: break-word;
}
.md-block:hover {
  background: #f4f8ff;
}
.md-block.active {
  background: rgba(33, 116, 253, 0.1);
  box-shadow: inset 3px 0 0 #2174fd;
}
.md-block :deep(h1) {
  font-size: 22px;
  margin: 14px 0 10px;
  color: #1c2536;
}
.md-block :deep(h2) {
  font-size: 17px;
  margin: 12px 0 8px;
  color: #1c2536;
}
.md-block :deep(p) {
  margin: 6px 0;
  line-height: 1.75;
  color: #303133;
}
.md-block :deep(table) {
  border-collapse: collapse;
  margin: 8px 0;
  width: 100%;
  font-size: 13px;
}
.md-block :deep(th),
.md-block :deep(td) {
  border: 1px solid #e6e9f0;
  padding: 6px 8px;
}
.md-block :deep(figure) {
  margin: 10px 0;
  text-align: center;
}
.md-block :deep(img) {
  max-width: 100%;
  border-radius: 6px;
}
.md-block :deep(figcaption) {
  font-size: 12px;
  color: #66707f;
  margin-top: 4px;
}
.md-block :deep(.muted) {
  color: #98a2b3;
  font-size: 12px;
}
.md-block :deep(.equation) {
  text-align: center;
  font-family: "Cambria Math", serif;
}
</style>
