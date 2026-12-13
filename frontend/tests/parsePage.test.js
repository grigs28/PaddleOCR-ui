import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

const source = readFileSync(
  fileURLToPath(new URL('../src/components/UploadArea.vue', import.meta.url)),
  'utf8',
)

const TEMPLATE = source.slice(0, source.indexOf('<script'))
const STYLE = source.slice(source.lastIndexOf('<style'))

const between = (start, end) => {
  const from = TEMPLATE.indexOf(start)
  assert.ok(from > -1, `模板缺少 ${start}`)
  const to = TEMPLATE.indexOf(end, from + start.length)
  assert.ok(to > -1, `模板缺少 ${end}`)
  return TEMPLATE.slice(from, to)
}

const MAIN = between('class="ocr-parse-main"', 'class="ocr-parse-settings"')
const SETTINGS = between('class="ocr-parse-settings"', '</aside>')

test('解析页根布局与两栏类名齐全', () => {
  assert.match(TEMPLATE, /<div class="ocr-parse-page">/)
  assert.match(TEMPLATE, /class="ocr-parse-main"/)
  assert.match(TEMPLATE, /class="ocr-parse-settings"/)
  assert.ok(
    TEMPLATE.indexOf('ocr-parse-main') < TEMPLATE.indexOf('ocr-parse-settings'),
    '主列必须位于设置列之前',
  )
})

test('顶部返回按钮与标题，只声明 close 事件', () => {
  assert.match(TEMPLATE, /返回任务队列/)
  assert.match(TEMPLATE, /@click="emit\('close'\)"/)
  assert.match(source, /defineEmits\(\['close'\]\)/)
  assert.doesNotMatch(source, /'submitted'|"submitted"/, 'Task 2 只产出 close，不得引入 submitted 占位')
})

test('左列包含介绍、拖拽区、混合格式错误与文件列表', () => {
  assert.match(MAIN, /让文档为你所用/)
  assert.match(MAIN, /<el-upload[\s\S]*?\bdrag\b[\s\S]*?<\/el-upload>/)
  assert.match(MAIN, /class="ocr-dropzone"/)
  assert.match(MAIN, /uploadStore\.hasMixedCadPdf/)
  assert.match(MAIN, /class="ocr-file-list"/)
  assert.match(MAIN, /uploadStore\.removeFile\(f\.id\)/)
})

test('右列包含文件摘要、选择文件与全部解析参数', () => {
  for (const text of [
    '选择文件',
    '启用 PP-OCRv6',
    '引擎',
    '高精度',
    '强制 OCR',
    '合并 PDF',
    '单页 PDF',
    '导出格式',
    '开始解析',
  ]) {
    assert.ok(SETTINGS.includes(text), `右列缺少「${text}」`)
  }

  assert.match(SETTINGS, /uploadStore\.engine/)
  assert.match(SETTINGS, /uploadStore\.highPrecision/)
  assert.match(SETTINGS, /uploadStore\.forceOcr/)
  assert.match(SETTINGS, /uploadStore\.mergePdf/)
  assert.match(SETTINGS, /uploadStore\.singlePagePdf/)
  assert.match(SETTINGS, /uploadStore\.outputFormats/)
  assert.match(SETTINGS, /uploadStore\.toggleFormat/)
  assert.match(SETTINGS, /togglePpocrv6/)
  assert.match(SETTINGS, /@click="handleSubmit"/)
  assert.match(source, /const handleSubmit = \(\) => \{[\s\S]*?uploadStore\.startUpload\(\)/)
})

test('右侧选择文件复用 el-upload 的同一文件输入，不新增第二套输入或文件数组', () => {
  assert.match(source, /const uploadRef = ref\(null\)/)
  assert.match(
    source,
    /const chooseFiles = \(\) => \{[\s\S]*?uploadRef\.value[\s\S]*?querySelector\('input\[type="file"\]'\)[\s\S]*?\.click\(\)/,
    '选择文件必须触发 el-upload 现有的 file input',
  )
  assert.equal(TEMPLATE.includes('type="file"'), false, '模板不得再写第二个 file input')
  assert.match(source, /uploadStore\.addFiles\(\[uploadFile\.raw\]\)/)
  assert.equal(/files:\s*\[\]/.test(source), false, '组件不得维护自己的文件数组')
})

test('选择文件前复位 input.value，移除后可重选同一文件', () => {
  assert.match(
    source,
    /const chooseFiles = \(\) => \{[\s\S]*?input\.value = ''[\s\S]*?input\.click\(\)/,
    'chooseFiles 必须先复位 input.value 再 click，否则移除后重选同一文件不触发 change',
  )
})

test('不再保留旧的纵向吸底条与设置折叠结构', () => {
  for (const legacy of [
    'ocr-upload-footer',
    'ocr-settings-toggle',
    'ocr-settings-body',
    'ocr-recognition-settings',
    '开始转换',
  ]) {
    assert.equal(source.includes(legacy), false, `仍包含旧结构 ${legacy}`)
  }
})

test('桌面两栏网格、右列 sticky 提交、窄屏 1000px 单列', () => {
  assert.match(
    STYLE,
    /\.ocr-parse-grid\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)\s+360px/,
    '桌面必须为 minmax(0,1fr) 360px 两栏',
  )
  assert.match(STYLE, /\.ocr-parse-actions\s*\{[^}]*position:\s*sticky[^}]*bottom:\s*0/)
  assert.match(STYLE, /@media\s*\(max-width:\s*1000px\)/)

  const media = STYLE.slice(STYLE.indexOf('@media (max-width: 1000px)'))
  assert.match(
    media,
    /\.ocr-parse-grid\s*\{[^}]*grid-template-columns:\s*minmax\(0,\s*1fr\)/,
    '窄屏必须降为单列',
  )
  assert.match(STYLE, /\.ocr-parse-settings\s*\{[^}]*min-width:\s*0/)
  assert.match(STYLE, /\.ocr-parse-main\s*\{[^}]*min-width:\s*0/)
})

test('解析页沿用主题语义 token，不引入硬编码浅色', () => {
  assert.match(STYLE, /\.ocr-parse-page\s*\{[^}]*background:\s*var\(--ocr-page\)/)
  assert.match(STYLE, /\.ocr-parse-page\s*\{[^}]*color:\s*var\(--ocr-text\)/)
  for (const token of ['--ocr-panel', '--ocr-border', '--ocr-muted', '--ocr-accent', '--ocr-danger']) {
    assert.ok(STYLE.includes(`var(${token})`), `样式缺少 var(${token})`)
  }
})
