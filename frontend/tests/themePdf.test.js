import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const readComponent = (name) => readFileSync(
  fileURLToPath(new URL(`../src/components/${name}`, import.meta.url)),
  'utf8',
)

test('PdfViewer 不使用反色/亮度滤镜深色化纸张', () => {
  const source = readComponent('PdfViewer.vue').toLowerCase()
  assert.equal(/filter\s*:\s*invert/.test(source), false, '不允许 filter: invert')
  assert.equal(/filter\s*:\s*brightness/.test(source), false, '不允许 filter: brightness')
})

test('PdfViewer 舞台、工具栏、白纸与阴影使用语义 token', () => {
  const source = readComponent('PdfViewer.vue')

  assert.match(
    source,
    /\.pdf-viewer\s*\{[^}]*background:\s*var\(--ocr-pdf-stage\)/,
    'PDF 舞台背景必须使用 var(--ocr-pdf-stage)',
  )
  assert.match(
    source,
    /\.pdf-stage\s*\{[^}]*background:\s*var\(--ocr-pdf-stage\)/,
    'PDF 滚动舞台背景必须使用 var(--ocr-pdf-stage)',
  )
  assert.match(
    source,
    /\.pdf-toolbar\s*\{[^}]*border-bottom:\s*1px solid var\(--ocr-border\)/,
    'PDF 工具栏分隔线必须使用 var(--ocr-border)',
  )
  assert.match(
    source,
    /\.pdf-toolbar\s*\{[^}]*background:\s*var\(--ocr-pdf-toolbar\)/,
    'PDF 工具栏背景必须使用 var(--ocr-pdf-toolbar)',
  )
  assert.match(
    source,
    /\.pdf-page\s*\{[^}]*background:\s*var\(--ocr-pdf-page\)/,
    'PDF 白纸背景必须使用 var(--ocr-pdf-page)',
  )
  assert.match(
    source,
    /\.pdf-page\s*\{[^}]*box-shadow:\s*var\(--ocr-shadow-page\)/,
    'PDF 白纸阴影必须使用 var(--ocr-shadow-page)',
  )

  for (const legacy of ['#eef2f5', '#ffffff', '#d7dee7', '#33475f', '#5d6b7e', '#b7c2cd', '#8a97a6', '#b4544f', '#0d7377', '#e6f2f1']) {
    assert.equal(source.toLowerCase().includes(legacy), false, `PdfViewer.vue 仍包含旧硬编码颜色 ${legacy}`)
  }
})

test('PdfViewer OCR 热点普通/hover/选中使用固定 overlay token', () => {
  const source = readComponent('PdfViewer.vue')

  assert.match(
    source,
    /\.pdf-hotspot\s*\{[^}]*border:\s*1px solid var\(--ocr-pdf-overlay-border\)/,
    '热点边框必须使用 var(--ocr-pdf-overlay-border)',
  )
  assert.match(
    source,
    /\.pdf-hotspot\s*\{[^}]*background:\s*var\(--ocr-pdf-overlay\)/,
    '热点普通态必须使用 var(--ocr-pdf-overlay)',
  )
  assert.match(
    source,
    /\.pdf-hotspot:hover\s*\{[^}]*background:\s*var\(--ocr-pdf-overlay-hover\)/,
    '热点 hover 必须使用 var(--ocr-pdf-overlay-hover)',
  )
  assert.match(
    source,
    /\.pdf-hotspot\.is-active\s*\{[^}]*background:\s*var\(--ocr-pdf-overlay-active\)/,
    '热点选中态必须使用 var(--ocr-pdf-overlay-active)',
  )
  assert.equal(
    source.includes('rgba(13, 115, 119'),
    false,
    '热点不应再使用写死的 rgba(13, 115, 119) 系列',
  )
})

test('PdfViewer 渲染徽章使用面板 token，页错误遮罩使用 backdrop token', () => {
  const source = readComponent('PdfViewer.vue')

  // 浅色下 --ocr-backdrop 接近白纸，徽章几乎不可见；改用面板底色 + 边框。
  assert.match(
    source,
    /\.pdf-rendering\s*\{[^}]*background:\s*var\(--ocr-panel\)/,
    '渲染徽章背景必须使用 var(--ocr-panel)',
  )
  assert.match(
    source,
    /\.pdf-rendering\s*\{[^}]*color:\s*var\(--ocr-text\)/,
    '渲染徽章文字必须使用 var(--ocr-text)',
  )
  assert.match(
    source,
    /\.pdf-rendering\s*\{[^}]*border:\s*1px solid var\(--ocr-border\)/,
    '渲染徽章必须有 var(--ocr-border) 边框',
  )
  assert.match(
    source,
    /\.pdf-page-error\s*\{[^}]*background:\s*var\(--ocr-backdrop\)/,
    '页错误遮罩背景必须使用 var(--ocr-backdrop)',
  )
  assert.match(
    source,
    /\.pdf-page-error\s*\{[^}]*color:\s*var\(--ocr-danger\)/,
    '页错误遮罩文字必须使用 var(--ocr-danger)',
  )
})

test('PPOCRPreview 清除旧浅色字面量', () => {
  const source = readComponent('PPOCRPreview.vue').toLowerCase()

  for (const legacy of ['#fafafa', '#ffffff', '#d7dee7', '#5d6b7e', '#33475f', '#c0c4cc', '#b7c2cd', '#0d7377']) {
    assert.equal(
      source.includes(legacy),
      false,
      `PPOCRPreview.vue 仍包含旧硬编码颜色 ${legacy}，应改用 --ocr-* token`,
    )
  }
})

test('PPOCRPreview 工具栏、舞台、白纸面板与空态使用语义 token', () => {
  const source = readComponent('PPOCRPreview.vue')

  assert.match(
    source,
    /\.ppocr-toolbar\s*\{[^}]*border-bottom:\s*1px solid var\(--ocr-border\)/,
    'PP-OCR 工具栏分隔线必须使用 var(--ocr-border)',
  )
  assert.match(
    source,
    /\.ppocr-toolbar\s*\{[^}]*background:\s*var\(--ocr-pdf-toolbar\)/,
    'PP-OCR 工具栏背景必须使用 var(--ocr-pdf-toolbar)',
  )
  assert.match(
    source,
    /\.ppocr-stage\s*\{[^}]*background:\s*var\(--ocr-pdf-stage\)/,
    'PP-OCR 舞台背景必须使用 var(--ocr-pdf-stage)',
  )
  assert.match(
    source,
    /\.ppocr-panel\s*\{[^}]*background:\s*var\(--ocr-pdf-page\)/,
    'PP-OCR 白纸面板必须使用 var(--ocr-pdf-page)',
  )
  assert.match(
    source,
    /\.ppocr-panel\s*\{[^}]*box-shadow:\s*var\(--ocr-shadow-page\)/,
    'PP-OCR 白纸面板阴影必须使用 var(--ocr-shadow-page)',
  )
  assert.match(
    source,
    /\.ppocr-empty,\s*\.ppocr-empty-page\s*\{[^}]*color:\s*var\(--ocr-muted-weak\)/,
    'PP-OCR 空态文字必须使用 var(--ocr-muted-weak)',
  )
})

test('PPOCRPreview 文字行 hover/active 使用固定 overlay token', () => {
  const source = readComponent('PPOCRPreview.vue')

  assert.match(
    source,
    /\.ppocr-line:hover\s*\{[^}]*background:\s*var\(--ocr-pdf-overlay\)/,
    '文字行 hover 必须使用 var(--ocr-pdf-overlay)',
  )
  assert.match(
    source,
    /\.ppocr-line\.is-active\s*\{[^}]*background:\s*var\(--ocr-pdf-overlay-active\)/,
    '文字行选中态必须使用 var(--ocr-pdf-overlay-active)',
  )
  assert.match(
    source,
    /\.ppocr-line\.is-active\s*\{[^}]*box-shadow:\s*inset 0 0 0 1px var\(--ocr-pdf-overlay-border\)/,
    '文字行选中描边必须使用 var(--ocr-pdf-overlay-border)',
  )
  assert.equal(
    source.includes('rgba(13, 115, 119'),
    false,
    '文字行不应再使用写死的 rgba(13, 115, 119) 系列',
  )
})
