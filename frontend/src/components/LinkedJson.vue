<template>
  <div ref="root" class="linked-json" @scroll.passive="onScroll">
    <div v-for="page in pages" :key="page.page_idx" class="json-page">
      <div class="json-page-head" :data-page="page.page_idx + 1">
        第 {{ page.page_idx + 1 }} 页 · {{ (page.blocks || []).length }} 块
      </div>
      <pre
        v-for="(block, idx) in page.blocks"
        :key="idx"
        class="json-block"
        :class="{ active: activeKey === `${page.page_idx + 1}:${idx}` }"
        :data-page="page.page_idx + 1"
        @click="onBlockClick(block, page.page_idx + 1, idx)"
      >{{ JSON.stringify(block, null, 1) }}</pre>
    </div>
  </div>
</template>

<script setup>
import { ref } from 'vue'

const props = defineProps({
  pages: { type: Array, default: () => [] },
})
const emit = defineEmits(['page-change', 'block-click'])

const root = ref(null)
const activeKey = ref('')
let rafId = 0
let currentPage = 1
let suppressUntil = 0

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
  const nodes = root.value.querySelectorAll('[data-page]')
  if (!nodes.length) return
  const top = root.value.getBoundingClientRect().top
  let best = currentPage
  let bestDistance = Infinity
  for (const el of nodes) {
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
  const el = root.value.querySelector(`.json-page-head[data-page="${pageNumber}"]`)
  if (el) el.scrollIntoView({ block: 'start', behavior: 'smooth' })
}

function setActive(pageNumber, idx) {
  activeKey.value = `${pageNumber}:${idx}`
}

defineExpose({ scrollToPage, setActive })
</script>

<style scoped>
.linked-json {
  height: 100%;
  overflow: auto;
  padding: 12px 16px;
  box-sizing: border-box;
  background: #fff;
}
.json-page {
  margin-bottom: 12px;
}
.json-page-head {
  position: sticky;
  top: 0;
  background: #f4f8ff;
  color: #155bd7;
  font-size: 13px;
  font-weight: 600;
  padding: 6px 10px;
  border-radius: 6px;
  cursor: pointer;
  z-index: 1;
}
.json-block {
  margin: 6px 0 0;
  padding: 8px 10px;
  background: #fafcff;
  border: 1px solid #eef2f9;
  border-radius: 8px;
  font-size: 12px;
  line-height: 1.55;
  white-space: pre-wrap;
  word-break: break-word;
  cursor: pointer;
}
.json-block.active {
  border-color: #2174fd;
  background: rgba(33, 116, 253, 0.08);
}
</style>
