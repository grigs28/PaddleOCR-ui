import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { JSDOM } from 'jsdom'

import {
  DEFAULT_THEME,
  THEME_STORAGE_KEY,
  applyTheme,
  normalizeTheme,
  readStoredTheme,
  toggleTheme,
  writeStoredTheme,
} from '../src/utils/uiTheme.js'

const readSource = (relativePath) => readFileSync(
  fileURLToPath(new URL(relativePath, import.meta.url)),
  'utf8',
)

const createMemoryStorage = (initial = {}) => {
  const data = new Map(Object.entries(initial))
  return {
    getItem(key) {
      return data.has(key) ? data.get(key) : null
    },
    setItem(key, value) {
      data.set(key, String(value))
    },
  }
}

const createRoot = () => new JSDOM('<!doctype html><html></html>').window.document.documentElement

test('normalizeTheme 只接受 light/dark，其余回退深色', () => {
  assert.equal(DEFAULT_THEME, 'dark')
  assert.equal(THEME_STORAGE_KEY, 'paddleocr.uiTheme')
  assert.equal(normalizeTheme('light'), 'light')
  assert.equal(normalizeTheme('DARK'), 'dark')
  assert.equal(normalizeTheme('dark'), 'dark')
  assert.equal(normalizeTheme('system'), 'dark')
  assert.equal(normalizeTheme(null), 'dark')
  assert.equal(normalizeTheme(undefined), 'dark')
})

test('存储读取异常或非法值回退深色', () => {
  const throwing = {
    getItem() { throw new Error('denied') },
    setItem() { throw new Error('denied') },
  }
  assert.equal(readStoredTheme(throwing), 'dark')
  assert.equal(readStoredTheme(createMemoryStorage()), 'dark')
  assert.equal(readStoredTheme(createMemoryStorage({ [THEME_STORAGE_KEY]: 'light' })), 'light')
  assert.equal(readStoredTheme(createMemoryStorage({ [THEME_STORAGE_KEY]: 'system' })), 'dark')
})

test('存储写入异常返回 false，成功写入归一化值', () => {
  const throwing = {
    getItem() { throw new Error('denied') },
    setItem() { throw new Error('denied') },
  }
  assert.equal(writeStoredTheme('light', throwing), false)

  const storage = createMemoryStorage()
  assert.equal(writeStoredTheme('LIGHT', storage), true)
  assert.equal(storage.getItem(THEME_STORAGE_KEY), 'light')
})

test('全局 localStorage getter 抛异常时（未传 storage）安全回退', () => {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'localStorage')
  Object.defineProperty(globalThis, 'localStorage', {
    configurable: true,
    get() { throw new Error('denied') },
  })
  try {
    assert.equal(readStoredTheme(), 'dark')
    assert.equal(writeStoredTheme('light'), false)
  } finally {
    if (original) {
      Object.defineProperty(globalThis, 'localStorage', original)
    } else {
      delete globalThis.localStorage
    }
  }
})

test('applyTheme 同步 data-theme、html.dark 与 color-scheme', () => {
  const root = createRoot()
  assert.equal(applyTheme('light', root), 'light')
  assert.equal(root.dataset.theme, 'light')
  assert.equal(root.classList.contains('dark'), false)
  assert.equal(root.style.colorScheme, 'light')

  assert.equal(applyTheme('dark', root), 'dark')
  assert.equal(root.dataset.theme, 'dark')
  assert.equal(root.classList.contains('dark'), true)
  assert.equal(root.style.colorScheme, 'dark')

  assert.equal(applyTheme('system', root), 'dark')
  assert.equal(root.dataset.theme, 'dark')
})

test('toggleTheme 在深浅之间切换', () => {
  assert.equal(toggleTheme('dark'), 'light')
  assert.equal(toggleTheme('light'), 'dark')
  assert.equal(toggleTheme('system'), 'light')
})

test('useTheme 初始化、切换与写入失败降级', async () => {
  const dom = new JSDOM('<!doctype html><html data-theme="dark" class="dark"><body></body></html>')
  const storage = createMemoryStorage({ [THEME_STORAGE_KEY]: 'light' })
  globalThis.document = dom.window.document
  globalThis.localStorage = storage

  try {
    const { initTheme, useTheme } = await import('../src/composables/useTheme.js?theme-sync')
    assert.equal(initTheme(), 'light')
    assert.equal(dom.window.document.documentElement.dataset.theme, 'light')
    assert.equal(dom.window.document.documentElement.classList.contains('dark'), false)
    assert.equal(dom.window.document.documentElement.style.colorScheme, 'light')

    const themeApi = useTheme()
    assert.equal(themeApi.theme.value, 'light')
    assert.equal(themeApi.isDark.value, false)

    themeApi.toggleTheme()
    assert.equal(themeApi.theme.value, 'dark')
    assert.equal(themeApi.isDark.value, true)
    assert.equal(dom.window.document.documentElement.dataset.theme, 'dark')
    assert.equal(storage.getItem(THEME_STORAGE_KEY), 'dark')

    themeApi.setTheme('light')
    assert.equal(themeApi.theme.value, 'light')
    assert.equal(storage.getItem(THEME_STORAGE_KEY), 'light')

    // 幂等：再次初始化不覆盖当前会话状态
    assert.equal(initTheme(), 'light')
  } finally {
    delete globalThis.document
    delete globalThis.localStorage
  }
})

test('localStorage 写入失败时仍完成本次视觉切换', async () => {
  const dom = new JSDOM('<!doctype html><html data-theme="dark" class="dark"><body></body></html>')
  globalThis.document = dom.window.document
  globalThis.localStorage = {
    getItem() { throw new Error('denied') },
    setItem() { throw new Error('denied') },
  }

  try {
    const { useTheme } = await import('../src/composables/useTheme.js?theme-write-fail')
    const themeApi = useTheme()
    assert.equal(themeApi.theme.value, 'dark')
    themeApi.setTheme('light')
    assert.equal(themeApi.theme.value, 'light')
    assert.equal(dom.window.document.documentElement.dataset.theme, 'light')
  } finally {
    delete globalThis.document
    delete globalThis.localStorage
  }
})

test('index.html 首帧默认深色并内联主题引导', () => {
  const html = readSource('../index.html')
  assert.match(html, /<html[^>]*data-theme="dark"/)
  assert.match(html, /<html[^>]*class="dark"/)
  assert.match(html, /<script>/)
  assert.ok(html.includes(THEME_STORAGE_KEY))
  assert.match(html, /localStorage\.getItem/)
  assert.ok(
    html.includes("String(window.localStorage.getItem('paddleocr.uiTheme')).trim().toLowerCase()"),
    '首屏脚本必须先 trim + 小写归一化存储值',
  )
  assert.match(html, /colorScheme/)
})

test('main.js 按顺序接入 Element Plus 深色并在挂载前初始化主题', () => {
  const source = readSource('../src/main.js')
  const elementPlusIndex = source.indexOf('element-plus/dist/index.css')
  const darkVarsIndex = source.indexOf('element-plus/theme-chalk/dark/css-vars.css')
  const styleIndex = source.indexOf('./style.css')

  assert.ok(elementPlusIndex >= 0, '缺少 Element Plus 主样式')
  assert.ok(darkVarsIndex > elementPlusIndex, '深色变量必须在主样式之后')
  assert.ok(styleIndex > darkVarsIndex, '项目样式必须在深色变量之后')

  const initIndex = source.indexOf('initTheme()')
  const mountIndex = source.indexOf('app.mount')
  assert.ok(initIndex >= 0, '缺少 initTheme() 调用')
  assert.ok(mountIndex > initIndex, 'initTheme() 必须在挂载前调用')
})

test('style.css 提供双主题 token 与 Element Plus 根映射', () => {
  const css = readSource('../src/style.css')
  assert.ok(css.includes("html[data-theme='dark']"))
  for (const token of ['--ocr-pdf-overlay', '--ocr-font-display', '--ocr-code-bg', '--ocr-scrollbar']) {
    assert.ok(css.includes(token), `缺少 token ${token}`)
  }

  const rootBlock = css.slice(css.indexOf(':root'), css.indexOf('}', css.indexOf(':root')))
  assert.ok(rootBlock.includes('--el-color-primary: var(--ocr-accent)'), 'Element Plus 主色应提升到 :root')

  const darkStart = css.indexOf("html[data-theme='dark']")
  const darkBlock = css.slice(darkStart, css.indexOf('}', darkStart))
  assert.ok(darkBlock.includes('--ocr-page: #0b1220'))
  assert.ok(!darkBlock.includes('--ocr-pdf-overlay'), 'PDF 热点色不应被深色块覆盖')
})

test('深色 Tooltip 不反相：深色面板 + 浅色文字', () => {
  const css = readSource('../src/style.css')
  // 深色块内必须提供语义 token 的实际取值。
  const darkStart = css.indexOf("html[data-theme='dark']")
  const darkBlock = css.slice(darkStart, css.indexOf('}', darkStart))
  assert.match(darkBlock, /--ocr-panel-sub:\s*#1b2638/, '深色 panel-sub 必须为 #1b2638')
  assert.match(darkBlock, /--ocr-border:\s*rgba\(148, 163, 184, 0\.22\)/, '深色边框必须为 rgba(148,163,184,.22)')

  const rule = css.match(/html\[data-theme='dark'\] \.el-popper\.is-dark\s*\{([^}]*)\}/)
  assert.ok(rule, '缺少深色 Tooltip 覆盖规则')
  assert.match(rule[1], /background:\s*var\(--ocr-panel-sub\)/, '深色 Tooltip 背景必须使用 var(--ocr-panel-sub)')
  assert.match(rule[1], /color:\s*var\(--ocr-text\)/, '深色 Tooltip 文字必须为 var(--ocr-text)')
  assert.match(
    rule[1],
    /border:\s*1px solid var\(--ocr-border\)/,
    '深色 Tooltip 边框必须使用 var(--ocr-border)',
  )

  const arrow = css.match(
    /html\[data-theme='dark'\] \.el-popper\.is-dark\s*>\s*\.el-popper__arrow::before\s*\{([^}]*)\}/,
  )
  assert.ok(arrow, '缺少深色 Tooltip 箭头覆盖规则')
  assert.match(arrow[1], /background:\s*var\(--ocr-panel-sub\)/, '箭头背景必须跟随 Tooltip 面板 token')
  assert.match(arrow[1], /border-color:\s*var\(--ocr-border\)/, '箭头边框必须跟随 Tooltip 边框 token')

  // 浅色主题不覆盖默认浅色 Tooltip。
  assert.equal(
    /html\[data-theme='light'\][^{]*\.el-popper\.is-dark/.test(css),
    false,
    '浅色主题不应覆盖 Tooltip 默认样式',
  )
})

test('深色 plain 主按钮只在 hover/active 切 on-accent，:focus 保留主色文字', () => {
  const css = readSource('../src/style.css')
  const rule = css.match(
    /html\[data-theme='dark'\] \.el-button--primary\.is-plain:hover,\s*html\[data-theme='dark'\] \.el-button--primary\.is-plain:active\s*\{([^}]*)\}/,
  )
  assert.ok(rule, '缺少深色 plain 主按钮 hover/active 规则')
  assert.match(rule[1], /color:\s*var\(--ocr-on-accent\)/, 'hover/active 文字必须为 var(--ocr-on-accent)')

  // :focus 不改变背景（primary-light-9），若也切 on-accent 会形成约 1.8:1 的低对比度。
  assert.equal(
    /html\[data-theme='dark'\] \.el-button--primary\.is-plain:focus\b/.test(css),
    false,
    ':focus 不得加入 on-accent 规则',
  )

  // 默认态仍由 Element Plus 的 --el-button-text-color: var(--el-color-primary) 提供；
  // 任务级覆盖不得写死默认态颜色。
  assert.equal(
    /html\[data-theme='dark'\] \.el-button--primary\.is-plain\s*\{/.test(css),
    false,
    '不应覆盖 plain 主按钮默认态',
  )
})

test('style.css 尊重 prefers-reduced-motion', () => {
  const css = readSource('../src/style.css')
  assert.match(
    css,
    /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[\s\S]*?transition-duration:\s*0\.01ms\s*!important/,
    '减弱动效下必须收敛 transition-duration',
  )
  assert.match(
    css,
    /@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{[\s\S]*?animation-duration:\s*0\.01ms\s*!important/,
    '减弱动效下必须收敛 animation-duration',
  )
})

test('深色 EP 选中态文字/图标与表面使用语义 token', () => {
  const css = readSource('../src/style.css')
  const darkStart = css.indexOf("html[data-theme='dark']")
  const darkBlock = css.slice(darkStart, css.indexOf('}', darkStart))

  // 选中单选/多选框底为亮青绿，白色文字或勾选图标对比度约 1.86:1。
  assert.match(
    darkBlock,
    /--el-radio-button-checked-text-color:\s*var\(--ocr-on-accent\);/,
    '深色 radio-button 选中文字必须为 on-accent',
  )
  assert.match(
    darkBlock,
    /--el-checkbox-checked-icon-color:\s*var\(--ocr-on-accent\);/,
    '深色 checkbox 勾选图标必须为 on-accent',
  )
  // 表格/输入框默认 #141414，应收回墨蓝面板。
  assert.match(
    darkBlock,
    /--el-fill-color-blank:\s*var\(--ocr-panel\);/,
    '深色 fill-color-blank 必须映射 --ocr-panel',
  )

  // EP 在组件自身重新声明变量，根变量会被组件级声明覆盖，必须有作用域规则。
  assert.match(
    css,
    /html\[data-theme='dark'\]\s+\.el-radio-button\s*\{[^}]*--el-radio-button-checked-text-color:\s*var\(--ocr-on-accent\)/,
    '深色 .el-radio-button 作用域必须覆盖选中文字色',
  )
  assert.match(
    css,
    /html\[data-theme='dark'\]\s+\.el-checkbox\s*\{[^}]*--el-checkbox-checked-icon-color:\s*var\(--ocr-on-accent\)/,
    '深色 .el-checkbox 作用域必须覆盖勾选图标色',
  )
})

test('深色主题文字提亮为主白/次浅灰蓝，状态色不被刷白，浅色不变', () => {
  const css = readSource('../src/style.css')
  const rootBlock = css.slice(css.indexOf(':root'), css.indexOf('}', css.indexOf(':root')))
  assert.match(rootBlock, /--ocr-text:\s*#16283f;/, '浅色主文字必须保持 #16283f')
  assert.match(rootBlock, /--ocr-muted:\s*#5d6b7e;/, '浅色次文字必须保持 #5d6b7e')
  assert.match(rootBlock, /--ocr-muted-weak:\s*#9aa7b4;/, '浅色弱文字必须保持 #9aa7b4')

  const darkStart = css.indexOf("html[data-theme='dark']")
  const darkBlock = css.slice(darkStart, css.indexOf('}', darkStart))
  assert.match(darkBlock, /--ocr-text:\s*#ffffff;/, '深色主文字必须为纯白 #ffffff')
  assert.match(darkBlock, /--ocr-muted:\s*#cfd9e8;/, '深色次文字必须为 #cfd9e8')
  assert.match(darkBlock, /--ocr-muted-weak:\s*#b6c4d8;/, '深色弱文字必须为 #b6c4d8')

  // 状态色保持原有语义，不得被提亮成白色。
  assert.match(darkBlock, /--ocr-success:\s*#6ee7b7;/, '深色成功色必须保持 #6ee7b7')
  assert.match(darkBlock, /--ocr-danger:\s*#ff7b72;/, '深色危险色必须保持 #ff7b72')
  assert.match(darkBlock, /--ocr-warning:\s*#f3c97e;/, '深色警告色必须保持 #f3c97e')
  assert.match(darkBlock, /--ocr-warning-text:\s*#f3c97e;/, '深色警告文字必须保持 #f3c97e')
  assert.equal(
    /--ocr-(?:success|danger|warning|warning-text|success-bg|danger-bg|warning-bg):\s*#ffffff\b/i.test(darkBlock),
    false,
    '状态色 token 不得改为白色',
  )
})

test('style.css 不再保留无引用的 --primary-color/--bg-color 死 token', () => {
  const css = readSource('../src/style.css')
  assert.equal(css.includes('--primary-color:'), false, '--primary-color 已无引用，应删除')
  assert.equal(css.includes('--bg-color:'), false, '--bg-color 已无引用，应删除')
})

test('深色主按钮文字规则只作用于实心按钮变体', () => {
  const css = readSource('../src/style.css')
  assert.ok(
    css.includes(
      "html[data-theme='dark'] .el-button--primary:not(.is-text):not(.is-plain):not(.is-link)",
    ),
    '必须排除 text/plain/link 变体，避免透明底按钮被深色文字覆盖',
  )
  assert.ok(
    !/(^|\n)html\[data-theme='dark'\] \.el-button--primary\s*\{/.test(css),
    '不应存在未限定变体的深色主按钮规则',
  )
})
