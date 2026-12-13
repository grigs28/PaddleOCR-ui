import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const readComponent = (name) => readFileSync(
  fileURLToPath(new URL(`../src/components/${name}`, import.meta.url)),
  'utf8',
)

const LEFT_PANE_COMPONENTS = ['UploadArea.vue', 'TaskQueue.vue', 'FilePreview.vue']

// 这些是 Task 1 之前的浅色硬编码；深色下会残留白/浅底或不可读文字。
const LEGACY_COLORS = ['#fbfcfd', '#f6f0df', '#fbecec', '#e3e9ef', '#b9c7c8', '#b7d8d6', '#9aa7b4']

test('左栏组件不再硬编码旧浅色值', () => {
  for (const file of LEFT_PANE_COMPONENTS) {
    const source = readComponent(file).toLowerCase()
    for (const color of LEGACY_COLORS) {
      assert.equal(
        source.includes(color),
        false,
        `${file} 仍包含硬编码浅色 ${color}，应改用 --ocr-* 语义 token`,
      )
    }
  }
})

test('UploadArea 拖拽区、文件项与状态 chip 使用语义 token', () => {
  const source = readComponent('UploadArea.vue')

  for (const token of [
    '--ocr-border-strong',
    '--ocr-panel-sub',
    '--ocr-muted-weak',
    '--ocr-success-bg',
    '--ocr-danger-bg',
    '--ocr-warning-bg',
    '--ocr-success',
    '--ocr-danger',
    '--ocr-warning-text',
  ]) {
    assert.ok(source.includes(`var(${token})`), `UploadArea.vue 缺少 var(${token})`)
  }

  // hover 底色与 chip 底色必须是 token，不能残留浅色字面量
  for (const legacy of ['#e8f3f2', '#fbf3df', '#e7f4ef']) {
    assert.equal(source.includes(legacy), false, `UploadArea.vue 仍包含 ${legacy}`)
  }

  // 状态 chip 必须前景/背景成对使用，避免只换背景导致深色不可读
  assert.match(source, /\.ocr-file-state\.is-uploading\s*\{[^}]*color:\s*var\(--ocr-warning-text\)[^}]*background:\s*var\(--ocr-warning-bg\)/)
  assert.match(source, /\.ocr-file-state\.is-done\s*\{[^}]*color:\s*var\(--ocr-success\)[^}]*background:\s*var\(--ocr-success-bg\)/)
  assert.match(source, /\.ocr-file-state\.is-error\s*\{[^}]*color:\s*var\(--ocr-danger\)[^}]*background:\s*var\(--ocr-danger-bg\)/)
})

test('TaskQueue 悬停/选中边框、进度槽与删除按钮使用语义 token', () => {
  const source = readComponent('TaskQueue.vue')

  for (const token of [
    '--ocr-border-strong',
    '--ocr-progress-track',
    '--ocr-muted-weak',
    '--ocr-danger-bg',
  ]) {
    assert.ok(source.includes(`var(${token})`), `TaskQueue.vue 缺少 var(${token})`)
  }

  assert.match(
    source,
    /\.ocr-task-progress\s*:deep\(\.el-progress-bar__outer\)\s*\{\s*background:\s*var\(--ocr-progress-track\)/,
    '进度槽背景必须使用 var(--ocr-progress-track)',
  )
  assert.match(
    source,
    /\.ocr-task-item\.is-selected\s*\{[^}]*border-color:\s*var\(--ocr-accent\)/,
    '选中任务边框必须使用 accent token',
  )
  assert.match(
    source,
    /\.ocr-task-remove:hover\s*\{[^}]*background:\s*var\(--ocr-danger-bg\)/,
    '删除按钮悬停背景必须使用 danger 背景 token',
  )
})

test('FilePreview 异步 loading/error 使用 class 而非 JS 内联颜色', () => {
  const source = readComponent('FilePreview.vue')

  assert.ok(source.includes('ocr-preview-loading'), '缺少 ocr-preview-loading class')
  assert.ok(source.includes('ocr-preview-error'), '缺少 ocr-preview-error class')
  assert.equal(source.includes('centeredStyle'), false, '不应再使用内联 centeredStyle')
  assert.equal(/style:.*color:/s.test(source), false, 'loading/error 不应再用 JS 内联 color')

  for (const token of ['--ocr-muted', '--ocr-muted-weak', '--ocr-text', '--ocr-danger', '--ocr-accent']) {
    assert.ok(source.includes(`var(${token})`), `FilePreview.vue 缺少 var(${token})`)
  }
  for (const legacy of ['#c0c4cc', '#909399', '#606266', '#409eff', '#8a97a6', '#b4544f']) {
    assert.equal(source.includes(legacy), false, `FilePreview.vue 仍包含 ${legacy}`)
  }
})
