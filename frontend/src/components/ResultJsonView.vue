<template>
  <div class="result-json-view">
    <div v-if="display.mode === 'empty' || display.mode === 'page-empty'" class="result-json-empty">
      {{ emptyText }}
    </div>
    <template v-else>
      <div class="result-json-meta">
        <span v-if="display.mode === 'page' && display.pageNumber">
          第 {{ display.pageNumber }} 页 JSON
        </span>
        <span v-else>完整 JSON（无分页数据）</span>
        <a v-if="taskId" class="result-json-download" :href="downloadUrl"
          target="_blank" rel="noopener">下载 JSON</a>
      </div>
      <pre class="result-json-pre">{{ display.text }}</pre>
      <div v-if="display.truncated" class="result-json-warning">
        内容超过 {{ limitText }} 字符，仅显示前 {{ limitText }} 字符。
        <a v-if="taskId" :href="downloadUrl" target="_blank" rel="noopener">下载完整 JSON</a>
      </div>
    </template>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import {
  createLegacyJsonCache,
  formatPageJson,
  LEGACY_JSON_LIMIT,
} from '../utils/resultView.js'

const props = defineProps({
  raw: { type: [String, Object, Array], default: null },
  pages: { type: Array, default: () => [] },
  currentPage: { type: Number, default: 1 },
  taskId: { type: Number, default: null },
})

// legacy 无分页数据时整篇 stringify 只做一次；翻页不重新计算。
// 有分页数据时只格式化当前页 raw，同样不随翻页重算整篇。
const legacyCache = createLegacyJsonCache(LEGACY_JSON_LIMIT)
const display = computed(() => {
  if (props.pages.length > 0) {
    return formatPageJson(props.pages, props.currentPage, LEGACY_JSON_LIMIT)
  }
  return legacyCache.format(props.raw)
})

const limitText = computed(() => LEGACY_JSON_LIMIT.toLocaleString('en-US'))

const emptyText = computed(() => {
  if (props.pages.length > 0 && display.value.mode === 'page-empty') {
    return '当前页没有可用的 JSON 结果'
  }
  return '该任务没有可用的 JSON 结果'
})

const downloadUrl = computed(() => (
  props.taskId ? `/api/v1/files/${props.taskId}/download?format=json` : ''
))

// 复制按钮沿用当前页签的展示文本；legacy 截断时同样复制可见部分
function getCopyText() {
  return display.value.mode === 'empty' || display.value.mode === 'page-empty'
    ? ''
    : display.value.text
}

defineExpose({ getCopyText })
</script>

<style scoped>
.result-json-view {
  display: flex;
  flex-direction: column;
  min-height: 100%;
  background: var(--ocr-panel);
}

.result-json-meta {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  margin-bottom: 8px;
  color: var(--ocr-muted);
  font-size: 12px;
}

.result-json-download {
  color: var(--ocr-accent);
  text-decoration: none;
  white-space: nowrap;
}

.result-json-download:hover {
  text-decoration: underline;
}

.result-json-pre {
  margin: 0;
  padding: 12px;
  border-radius: 4px;
  background: var(--ocr-code-bg);
  color: var(--ocr-code-text);
  white-space: pre-wrap;
  word-break: break-word;
  overflow-wrap: anywhere;
  font-size: 13px;
  line-height: 1.55;
}

.result-json-empty {
  padding: 40px 16px;
  color: var(--ocr-muted-weak);
  font-size: 13px;
  text-align: center;
}

.result-json-warning {
  margin-top: 10px;
  padding: 8px 10px;
  border: 1px solid var(--ocr-warning);
  border-radius: 6px;
  background: var(--ocr-warning-bg);
  color: var(--ocr-warning-text);
  font-size: 12px;
  line-height: 1.6;
}

.result-json-warning a {
  color: var(--ocr-accent);
}
</style>
