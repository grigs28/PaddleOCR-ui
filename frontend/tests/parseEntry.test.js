import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { createPinia, setActivePinia } from 'pinia'

import { useUploadStore } from '../src/stores/upload.js'

const readSource = (relativePath) => readFileSync(
  fileURLToPath(new URL(relativePath, import.meta.url)),
  'utf8',
)

const workspaceSource = readSource('../src/views/TaskWorkspace.vue')
const mainViewSource = readSource('../src/views/MainView.vue')
const workspaceTemplate = workspaceSource.slice(0, workspaceSource.indexOf('<script'))

const between = (source, start, end) => {
  const from = source.indexOf(start)
  assert.ok(from > -1, `源码缺少 ${start}`)
  const to = source.indexOf(end, from + start.length)
  assert.ok(to > -1, `源码缺少 ${end}`)
  return source.slice(from, to)
}

test('upload store 的 parseOpen 默认关闭，openParse/closeParse 切换状态', () => {
  setActivePinia(createPinia())
  const store = useUploadStore()

  assert.equal(store.parseOpen, false)
  store.openParse()
  assert.equal(store.parseOpen, true)
  store.closeParse()
  assert.equal(store.parseOpen, false)
})

test('左栏只保留任务队列，不再挂载上传区', () => {
  const leftPane = between(
    workspaceTemplate,
    'class="ocr-pane ocr-queue-pane"',
    '<!-- 中栏',
  )

  assert.equal(leftPane.includes('UploadArea'), false, '左栏不得再挂载 UploadArea')
  assert.equal(leftPane.includes('ocr-upload-block'), false, '左栏不得保留上传块容器')
  assert.match(leftPane, /<TaskQueue \/>/, '左栏必须保留任务队列')
  assert.match(leftPane, /class="ocr-pane-title">任务队列</)
  assert.match(leftPane, /class="ocr-queue-rail-label">任务队列</)
  assert.match(leftPane, /aria-label="展开任务队列栏"/)
  assert.match(leftPane, /aria-label="收起任务队列栏"/)
})

test('parseOpen 为真时整页渲染 UploadArea，否则渲染三栏工作台', () => {
  assert.match(
    workspaceTemplate,
    /<UploadArea v-if="uploadStore\.parseOpen" @close="uploadStore\.closeParse\(\)" \/>/,
    '解析页整页分支必须只接 @close',
  )
  assert.match(workspaceTemplate, /<div v-else class="ocr-workbench"/, '工作台必须走 v-else 分支')
  assert.ok(
    workspaceTemplate.indexOf('<UploadArea') < workspaceTemplate.indexOf('ocr-workbench'),
    '解析页分支必须位于工作台之前',
  )
  assert.equal(
    (workspaceTemplate.match(/<UploadArea/g) || []).length,
    1,
    '模板只允许一个整页 UploadArea',
  )
  assert.doesNotMatch(workspaceSource, /submitted|onParseSubmitted/, 'Task 3 不接入 submitted 事件')
})

test('TaskWorkspace 从 upload store 读取 parseOpen', () => {
  assert.match(workspaceSource, /import \{ useUploadStore \} from '\.\.\/stores\/upload'/)
  assert.match(workspaceSource, /const uploadStore = useUploadStore\(\)/)
})

test('顶栏“＋ 新建解析”在主题按钮左侧，点击先切工作区再打开解析页', () => {
  const buttonSource = between(mainViewSource, '<el-button', '</el-button>')

  assert.match(buttonSource, /＋ 新建解析/)
  assert.match(buttonSource, /@click="openParsePage"/)
  assert.equal(buttonSource.includes('v-if'), false, '入口对所有登录用户可见，不按管理员分支')

  const buttonIndex = mainViewSource.indexOf('＋ 新建解析')
  const themeIndex = mainViewSource.indexOf('class="theme-toggle"')
  assert.ok(buttonIndex > -1, '顶栏缺少“＋ 新建解析”')
  assert.ok(themeIndex > buttonIndex, '“＋ 新建解析”必须位于主题按钮左侧')

  const handler = /const openParsePage = \(\) => \{([\s\S]*?)\n\}/.exec(mainViewSource)
  assert.ok(handler, '缺少 openParsePage 处理器')
  const switchTab = handler[1].indexOf("activeTab.value = 'workspace'")
  const openParse = handler[1].indexOf('uploadStore.openParse()')
  assert.ok(switchTab > -1, '处理器必须切到 workspace')
  assert.ok(openParse > -1, '处理器必须调用 openParse()')
  assert.ok(switchTab < openParse, '必须先切工作区再打开解析页')
})

test('MainView 引入并使用 upload store', () => {
  assert.match(mainViewSource, /import \{ useUploadStore \} from '\.\.\/stores\/upload'/)
  assert.match(mainViewSource, /const uploadStore = useUploadStore\(\)/)
})

test('窄屏收紧顶栏，避免新建解析按钮挤换行', () => {
  const mediaIndex = mainViewSource.indexOf('@media (max-width: 900px)')
  assert.ok(mediaIndex > -1, '缺少窄屏顶栏适配')
  const media = mainViewSource.slice(mediaIndex)

  assert.match(media, /\.app-header-start\s*\{[^}]*gap:\s*8px/)
  assert.match(media, /\.app-user\s*\{[^}]*white-space:\s*nowrap/)
  assert.match(
    media,
    /\.app-nav :deep\(\.el-tabs__item\)\s*\{[^}]*white-space:\s*nowrap/,
    '窄屏页签不得换行',
  )
})
