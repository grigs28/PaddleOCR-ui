import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const readComponent = (name) => readFileSync(
  fileURLToPath(new URL(`../src/components/${name}`, import.meta.url)),
  'utf8',
)

// v-html 注入的子元素不带 Vue scopeId；缺少 :deep() 时这些规则在浏览器中不命中。
const DEEP_SELECTORS = [
  'h1',
  'h2',
  'table',
  'table th',
  'table td',
  'pre',
  'code',
  'blockquote',
]

// Task 4 之前的浅色硬编码；深色下会残留白/浅底或不可读文字。
const MARKDOWN_LEGACY = [
  '#f5f7fa',
  '#fafafa',
  '#e96900',
  '#e4e7ed',
  '#dcdfe6',
  '#ffffff',
  '#ebeef5',
  '#f5f9f9',
  '#606266',
  '#303133',
  '#b7c2cd',
  '#c0c4cc',
  '#0d7377',
  '#33475f',
  '#5d6b7e',
  '#d7dee7',
  'rgba(13, 115, 119',
]
const JSON_LEGACY = ['#5d6b7e', '#0d7377', '#8a97a6', '#f0d9a8', '#fdf6e8', '#8a641c']

test('MarkdownPreview v-html 动态子元素规则使用 :deep()', () => {
  const source = readComponent('MarkdownPreview.vue')

  for (const selector of DEEP_SELECTORS) {
    const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    assert.match(
      source,
      new RegExp(`\\.markdown-body\\s+:deep\\(${escaped}\\)`),
      `.markdown-body 的 ${selector} 规则必须使用 :deep()，否则 v-html 子元素不命中`,
    )
  }
})

test('MarkdownPreview 清除旧硬编码颜色', () => {
  const source = readComponent('MarkdownPreview.vue').toLowerCase()

  for (const legacy of MARKDOWN_LEGACY) {
    assert.equal(
      source.includes(legacy),
      false,
      `MarkdownPreview.vue 仍包含旧硬编码颜色 ${legacy}，应改用 --ocr-* 语义 token`,
    )
  }
})

test('MarkdownPreview 结果区、翻页器与块选中使用语义 token', () => {
  const source = readComponent('MarkdownPreview.vue')

  assert.match(
    source,
    /\.markdown-body-area\s*\{[^}]*background:\s*var\(--ocr-panel\)/,
    '.markdown-body-area 背景必须使用 var(--ocr-panel)',
  )
  assert.match(
    source,
    /\.markdown-pager\s*\{[^}]*color:\s*var\(--ocr-muted\)/,
    '翻页器文字必须使用 var(--ocr-muted)',
  )
  assert.match(
    source,
    /\.markdown-pager-btn\s*\{[^}]*border:\s*1px solid var\(--ocr-border\)/,
    '翻页按钮边框必须使用 var(--ocr-border)',
  )
  assert.match(
    source,
    /\.markdown-block:hover\s*\{[^}]*background:\s*var\(--ocr-accent-soft\)/,
    '块 hover 背景必须使用 var(--ocr-accent-soft)',
  )
  assert.match(
    source,
    /\.markdown-block\.is-active\s*\{[^}]*background:\s*var\(--ocr-accent-soft\)/,
    '块选中背景必须使用 var(--ocr-accent-soft)',
  )
  assert.match(
    source,
    /\.markdown-block\.is-active\s*\{[^}]*border-color:\s*var\(--ocr-pdf-overlay-border\)/,
    '块选中边框必须使用 var(--ocr-pdf-overlay-border)',
  )
  assert.match(
    source,
    /\.markdown-block\.is-active\s*\{[^}]*box-shadow:[^}]*var\(--ocr-pdf-overlay\)/,
    '块选中内阴影必须使用 var(--ocr-pdf-overlay)',
  )
})

test('MarkdownPreview 正文、标题、引用、代码与表格使用语义 token', () => {
  const source = readComponent('MarkdownPreview.vue')

  assert.match(
    source,
    /\.markdown-body\s*\{[^}]*color:\s*var\(--ocr-text\)/,
    'Markdown 正文颜色必须使用 var(--ocr-text)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(h1\)\s*\{[^}]*border-bottom:\s*1px solid var\(--ocr-border\)/,
    'h1 分隔线必须使用 var(--ocr-border)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(blockquote\)\s*\{[^}]*background:\s*var\(--ocr-panel-sub\)/,
    '引用块背景必须使用深色表面 token var(--ocr-panel-sub)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(blockquote\)\s*\{[^}]*color:\s*var\(--ocr-muted\)/,
    '引用块文字必须使用 var(--ocr-muted)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(code\)\s*\{[^}]*background:\s*var\(--ocr-inline-code-bg\)/,
    '行内代码背景必须使用 var(--ocr-inline-code-bg)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(code\)\s*\{[^}]*color:\s*var\(--ocr-inline-code-text\)/,
    '行内代码文字必须使用 var(--ocr-inline-code-text)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(pre\)\s*\{[^}]*background:\s*var\(--ocr-code-bg\)/,
    '代码块背景必须使用 var(--ocr-code-bg)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(pre\)\s*\{[^}]*color:\s*var\(--ocr-code-text\)/,
    '代码块文字必须使用 var(--ocr-code-text)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(table th\)\s*\{[^}]*background:\s*var\(--ocr-table-head-bg\)/,
    '表格表头背景必须使用 var(--ocr-table-head-bg)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(table th\),\s*\.markdown-body\s+:deep\(table td\)\s*\{[^}]*border:\s*1px solid var\(--ocr-border\)/,
    '表格单元格边框必须使用 var(--ocr-border)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(table tr:nth-child\(even\) td\)\s*\{[^}]*background:\s*var\(--ocr-zebra-bg\)/,
    '表格斑马纹必须使用 var(--ocr-zebra-bg)',
  )
  assert.match(
    source,
    /\.markdown-body\s+:deep\(hr\)\s*\{[^}]*border-top:\s*1px solid var\(--ocr-border\)/,
    '分隔线必须使用 var(--ocr-border)',
  )
})

test('Markdown 原始图片不反色', () => {
  const source = readComponent('MarkdownPreview.vue').toLowerCase()

  assert.equal(/filter\s*:\s*invert/.test(source), false, 'Markdown 图片不允许 filter: invert')
  assert.equal(/filter\s*:\s*brightness/.test(source), false, 'Markdown 图片不允许 filter: brightness')
})

test('ResultJsonView 清除旧硬编码颜色并使用语义 token', () => {
  const source = readComponent('ResultJsonView.vue')
  const lower = source.toLowerCase()

  for (const legacy of JSON_LEGACY) {
    assert.equal(
      lower.includes(legacy),
      false,
      `ResultJsonView.vue 仍包含旧硬编码颜色 ${legacy}，应改用 --ocr-* 语义 token`,
    )
  }

  assert.match(
    source,
    /\.result-json-view\s*\{[^}]*background:\s*var\(--ocr-panel\)/,
    'JSON 结果区背景必须使用 var(--ocr-panel)',
  )
  assert.match(
    source,
    /\.result-json-meta\s*\{[^}]*color:\s*var\(--ocr-muted\)/,
    'JSON 元信息文字必须使用 var(--ocr-muted)',
  )
  assert.match(
    source,
    /\.result-json-pre\s*\{[^}]*background:\s*var\(--ocr-code-bg\)/,
    'JSON pre 背景必须使用 var(--ocr-code-bg)',
  )
  assert.match(
    source,
    /\.result-json-pre\s*\{[^}]*color:\s*var\(--ocr-code-text\)/,
    'JSON pre 文字必须使用 var(--ocr-code-text)',
  )
  assert.match(
    source,
    /\.result-json-warning\s*\{[^}]*background:\s*var\(--ocr-warning-bg\)/,
    'JSON 截断警告背景必须使用 var(--ocr-warning-bg)',
  )
  assert.match(
    source,
    /\.result-json-warning\s*\{[^}]*border:\s*1px solid var\(--ocr-warning\)/,
    'JSON 截断警告边框必须使用 var(--ocr-warning)',
  )
  assert.match(
    source,
    /\.result-json-warning\s*\{[^}]*color:\s*var\(--ocr-warning-text\)/,
    'JSON 截断警告文字必须使用 var(--ocr-warning-text) 保证浅色可读性',
  )
})
