import assert from 'node:assert/strict'
import { readFileSync, readdirSync, statSync } from 'node:fs'
import { join } from 'node:path'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const SRC_DIR = fileURLToPath(new URL('../src/', import.meta.url))
const readView = (name) => readFileSync(join(SRC_DIR, 'views', name), 'utf8')

const walk = (dir) => readdirSync(dir).flatMap((name) => {
  const path = join(dir, name)
  return statSync(path).isDirectory() ? walk(path) : [path]
})

const PAGES = ['FileManagement.vue', 'ApiGuide.vue', 'AdminPanel.vue']

// Task 5 之前的浅色硬编码；深色下会残留白/浅底或不可读文字。
const LEGACY_COLORS = ['#409eff', '#ecf5ff', '#303133', '#606266', '#909399', '#c0c4cc']

// style.css 是 token 定义源，控制器明确要求本任务不得修改；这里只忽略自定义属性定义行。
const stripStyleCssTokens = (source) => source.replace(/--[\w-]+:\s*#[0-9a-f]{3,8};/gi, '')

test('frontend/src 不再出现旧浅色字面量（白纸文字与控制台配色例外）', () => {
  const violations = []

  for (const path of walk(SRC_DIR)) {
    if (!/\.(vue|js|css)$/.test(path)) continue
    const relative = path.slice(SRC_DIR.length)
    let source = readFileSync(path, 'utf8')

    if (relative === 'style.css') source = stripStyleCssTokens(source)
    // PP-OCR 白纸在两种主题下都为白色，文字固定深色是 Task 3 的有意设计。
    if (relative === 'components/PPOCRPreview.vue') source = source.replace(/color:\s*#303133;?/gi, '')
    // ApiGuide 代码块头部属于深色控制台语义，保留原配色。
    if (relative === 'views/ApiGuide.vue') source = source.replace(/color:\s*#c0c4cc;?/gi, '')

    const lower = source.toLowerCase()
    for (const legacy of LEGACY_COLORS) {
      if (lower.includes(legacy)) violations.push(`${relative}: ${legacy}`)
    }
  }

  assert.deepEqual(violations, [], `以下文件仍包含旧浅色字面量：\n${violations.join('\n')}`)
})

test('文件管理、API 文档、管理后台无内联颜色或背景', () => {
  for (const name of PAGES) {
    const source = readView(name)
    const staticInline = source.match(/\bstyle="[^"]*(?:color|background)\s*:[^"]*"/gi) || []
    const dynamicInline = source.match(/\b:style="[^"]*(?:color|background)\s*:[^"]*"/gi) || []
    assert.deepEqual(
      [...staticInline, ...dynamicInline],
      [],
      `${name} 仍存在内联颜色/背景样式，应改用 class 与 --ocr-* token`,
    )
  }
})

test('FileManagement 用时列使用 muted token', () => {
  const source = readView('FileManagement.vue')

  assert.match(source, /class="file-duration"/, '用时必须有 file-duration class')
  assert.match(source, /\.file-duration\s*\{[^}]*color:\s*var\(--ocr-muted\)/, '用时文字必须使用 var(--ocr-muted)')
  assert.match(source, /\.file-duration\.is-empty\s*\{[^}]*color:\s*var\(--ocr-muted-weak\)/, '空用时必须使用 var(--ocr-muted-weak)')
})

test('ApiGuide 文字、边框与行内代码使用语义 token，控制台代码块保留深色', () => {
  const source = readView('ApiGuide.vue')
  const lower = source.toLowerCase()

  assert.match(source, /\.guide-head h2\s*\{[^}]*color:\s*var\(--ocr-text\)/, '标题必须使用 var(--ocr-text)')
  assert.match(source, /\.sub\s*\{[^}]*color:\s*var\(--ocr-muted\)/, '副标题必须使用 var(--ocr-muted)')
  assert.match(source, /\.section\s*\{[^}]*border:\s*1px solid var\(--ocr-border\)/, '卡片边框必须使用 var(--ocr-border)')
  assert.match(source, /\.section h3\s*\{[^}]*color:\s*var\(--ocr-text\)/, '卡片标题必须使用 var(--ocr-text)')
  assert.match(source, /\.desc\s*\{[^}]*color:\s*var\(--ocr-muted\)/, '说明文字必须使用 var(--ocr-muted)')
  assert.match(source, /\.footer\s*\{[^}]*color:\s*var\(--ocr-muted-weak\)/, '页脚必须使用 var(--ocr-muted-weak)')

  // 行内代码换 token；代码块内部不得继承浅色行内代码底。
  assert.match(source, /\ncode\s*\{[^}]*background:\s*var\(--ocr-inline-code-bg\)/, '行内代码背景必须使用 var(--ocr-inline-code-bg)')
  assert.match(source, /\ncode\s*\{[^}]*color:\s*var\(--ocr-inline-code-text\)/, '行内代码文字必须使用 var(--ocr-inline-code-text)')
  assert.equal(lower.includes('#f4f4f5'), false, 'ApiGuide 仍含行内代码浅色 #f4f4f5')
  assert.equal(lower.includes('#c7254e'), false, 'ApiGuide 仍含行内代码浅色 #c7254e')

  // 深色控制台语义保留在 class 规则中。
  assert.match(source, /\.code-block\s*\{[^}]*background:\s*#1e1e1e/, '代码块背景保留 #1e1e1e')
  assert.match(source, /\.code-head\s*\{[^}]*background:\s*#2d2d2d/, '代码块头部保留 #2d2d2d')
  assert.match(source, /\.code-block code\s*\{[^}]*background:\s*transparent/, '代码块内 code 不得继承行内代码底色')
  assert.match(source, /\.code-block code\s*\{[^}]*color:\s*#d4d4d4/, '代码块文字保留 #d4d4d4')
})

test('AdminPanel 日志控制台收敛为 class 且级别着色行为不变', () => {
  const source = readView('AdminPanel.vue')

  assert.match(source, /\.admin-log-console\s*\{[^}]*background:\s*#1e1e1e/, '日志控制台背景必须由 class 提供')
  assert.match(source, /\.admin-log-console\s*\{[^}]*color:\s*#d4d4d4/, '日志控制台默认文字必须由 class 提供')
  assert.match(source, /\.admin-log-line\.is-error\s*\{\s*color:\s*#f56c6c/, 'ERROR 行必须保持 #f56c6c')
  assert.match(source, /\.admin-log-line\.is-warning\s*\{\s*color:\s*#e6a23c/, 'WARNING 行必须保持 #e6a23c')
  assert.match(source, /\.admin-log-line\.is-info\s*\{\s*color:\s*#67c23a/, 'INFO 行必须保持 #67c23a')
  assert.match(source, /\.admin-log-empty\s*\{\s*color:\s*#666/, '空日志提示必须保持 #666')
  assert.match(source, /class="admin-log-console"/, '日志容器必须使用 admin-log-console class')
  assert.match(
    source,
    /v-for="\(line, i\) in filteredLogData"[\s\S]*?:class="\['admin-log-line', logClass\(line\)\]"/,
    '日志行必须按 logClass 返回的 class 着色',
  )
  assert.match(
    source,
    /const logClass = \(line\) => \{[\s\S]*?return 'is-error'[\s\S]*?return 'is-warning'[\s\S]*?return 'is-info'[\s\S]*?return ''/,
    'logClass 必须返回日志级别 class 名',
  )
  assert.equal(/return '#/.test(source), false, 'AdminPanel 不得再从 JS 返回 hex 颜色')
})

test('AdminPanel 其余提示与测试结果使用语义 token', () => {
  const source = readView('AdminPanel.vue')

  assert.match(source, /\.admin-setting-hint\s*\{[^}]*color:\s*var\(--ocr-muted\)/, '设置项范围提示必须使用 var(--ocr-muted)')
  assert.match(source, /\.admin-key-muted\s*\{[^}]*color:\s*var\(--ocr-muted-weak\)/, '空占位必须使用 var(--ocr-muted-weak)')
  assert.match(source, /\.admin-log-lines-label\s*\{[^}]*color:\s*var\(--ocr-muted\)/, '显示行数标签必须使用 var(--ocr-muted)')
  assert.match(source, /\.admin-test-result\.is-ok\s*\{\s*color:\s*var\(--ocr-success\)/, '连接测试成功必须使用 var(--ocr-success)')
  assert.match(source, /\.admin-test-result\.is-error\s*\{\s*color:\s*var\(--ocr-danger\)/, '连接测试失败必须使用 var(--ocr-danger)')
  assert.match(source, /:class="testResult\.ok \? 'is-ok' : 'is-error'"/, '连接测试结果必须按 class 着色')
})

test('MainView 更新日志加载失败改用 token class', () => {
  const source = readView('MainView.vue')

  assert.equal(source.includes('#f56c6c'), false, 'MainView 不得再内联 #f56c6c')
  assert.match(source, /<p class="changelog-error">加载失败<\/p>/, '加载失败必须使用 changelog-error class')
  // v-html 注入内容不带 scopeId，必须通过 :deep() 命中。
  assert.match(source, /\.changelog-body\s+:deep\(\.changelog-error\)\s*\{\s*color:\s*var\(--ocr-danger\)/, 'changelog-error 必须经 :deep() 使用 var(--ocr-danger)')
})
