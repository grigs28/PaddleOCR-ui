import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import { createPinia, setActivePinia } from 'pinia'
import axios from 'axios'

import { useUploadStore } from '../src/stores/upload.js'

const readSource = (relativePath) => readFileSync(
  fileURLToPath(new URL(relativePath, import.meta.url)),
  'utf8',
)

const workspaceSource = readSource('../src/views/TaskWorkspace.vue')
const queuePaneSource = readSource('../src/components/QueuePane.vue')
const mainViewSource = readSource('../src/views/MainView.vue')
const workspaceTemplate = workspaceSource.slice(0, workspaceSource.indexOf('<script'))
const queuePaneTemplate = queuePaneSource.slice(0, queuePaneSource.indexOf('<script'))
const mainViewTemplate = mainViewSource.slice(0, mainViewSource.indexOf('<script'))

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

test('能力已加载后再次打开解析页不重复请求，也不重置引擎', async (t) => {
  setActivePinia(createPinia())
  const store = useUploadStore()
  const get = t.mock.method(axios, 'get', async () => ({
    data: { ppocrv6_enabled: true },
  }))

  await store.fetchEngineCapabilities()
  assert.equal(get.mock.callCount(), 1)
  assert.equal(store.ppocrv6Loaded, true)

  store.engine = 'ppocrv6'
  await store.fetchEngineCapabilities()

  assert.equal(get.mock.callCount(), 1, '已加载后不得重复请求能力接口')
  assert.equal(store.ppocrv6Enabled, true)
  assert.equal(store.engine, 'ppocrv6', '不得静默把已选引擎重置为 mineru')
})

test('能力请求失败不改写开关或引擎，且下次打开会重试', async (t) => {
  setActivePinia(createPinia())
  const store = useUploadStore()
  store.engine = 'ppocrv6'
  let mode = 'fail'
  const get = t.mock.method(axios, 'get', async () => {
    if (mode === 'fail') throw new Error('network down')
    return { data: { ppocrv6_enabled: true } }
  })

  await store.fetchEngineCapabilities()

  assert.equal(store.ppocrv6Loaded, false, '失败不得标记已加载，否则后续无法重试')
  assert.equal(store.ppocrv6Enabled, false)
  assert.equal(store.engine, 'ppocrv6', '弱网失败不得静默重置已选引擎')

  mode = 'ok'
  await store.fetchEngineCapabilities()

  assert.equal(get.mock.callCount(), 2, '首次失败后再次打开应重试')
  assert.equal(store.ppocrv6Loaded, true)
  assert.equal(store.ppocrv6Enabled, true)
  assert.equal(store.engine, 'ppocrv6')
})

test('左栏只保留任务队列，不再挂载上传区', () => {
  const leftPane = between(
    queuePaneTemplate,
    'class="ocr-pane ocr-queue-pane"',
    '</aside>',
  )

  assert.equal(leftPane.includes('UploadArea'), false, '左栏不得再挂载 UploadArea')
  assert.equal(leftPane.includes('ocr-upload-block'), false, '左栏不得保留上传块容器')
  assert.match(leftPane, /<TaskQueue \/>/, '左栏必须保留任务队列')
  assert.match(leftPane, /class="ocr-pane-title">任务队列</)
  assert.match(leftPane, /class="ocr-queue-rail-label">任务队列</)
  assert.match(leftPane, /aria-label="展开任务队列栏"/)
  assert.match(leftPane, /aria-label="收起任务队列栏"/)
  assert.equal(workspaceTemplate.includes('ocr-queue-pane'), false, 'TaskWorkspace 不再内置左栏')
  assert.equal(workspaceTemplate.includes('<TaskQueue'), false, 'TaskQueue 只挂载在 QueuePane')
})

test('parseOpen 为真时右侧内容区渲染 UploadArea，否则渲染原文件/识别结果两栏', () => {
  assert.match(
    workspaceTemplate,
    /<UploadArea v-if="uploadStore\.parseOpen" @close="uploadStore\.closeParse\(\)" @submitted="onParseSubmitted" \/>/,
    '解析页分支必须接 @close 与 @submitted',
  )
  assert.match(workspaceTemplate, /<div v-else class="ocr-workspace-panes"/, '工作区必须走 v-else 分支')
  assert.ok(
    workspaceTemplate.indexOf('<UploadArea') < workspaceTemplate.indexOf('ocr-workspace-panes'),
    '解析页分支必须位于工作区之前',
  )
  assert.equal(
    (workspaceTemplate.match(/<UploadArea/g) || []).length,
    1,
    '模板只允许一个 UploadArea',
  )
  assert.match(workspaceSource, /async function onParseSubmitted\(result\)/, 'Task 4 接入提交结果处理器')
})

test('文件管理/API说明/管理后台/新建解析均保留常驻左栏', () => {
  const main = between(mainViewTemplate, '<el-main class="app-main">', '</el-main>')
  assert.match(main, /<div class="ocr-app-shell"[\s\S]*?>\s*<QueuePane/s, '左栏必须在 shell 内常驻渲染')
  assert.match(main, /<QueuePane[^>]*@open-files="activeTab = 'files'"/)
  assert.equal((main.match(/<QueuePane/g) || []).length, 1)
  assert.equal(/<QueuePane[^>]*v-if=/.test(main), false, 'QueuePane 不得按页签条件隐藏')
  const content = between(main, '<div class="ocr-app-content">', '</div>\n      </div>')
  for (const view of ['<TaskWorkspace v-if="activeTab === \'workspace\'"', '<FileManagement v-if="activeTab === \'files\'"', '<ApiGuide v-if="activeTab === \'api\'"', '<AdminPanel v-if="activeTab === \'admin\'"']) {
    assert.ok(content.includes(view.replace(/\\'/g, "'")), `内容区缺少 ${view}`)
  }
  assert.match(queuePaneSource, /useWebSocket\(\)/, '左栏常驻挂载 WebSocket，切换页签不断连')
  assert.match(workspaceTemplate, /<UploadArea v-if="uploadStore\.parseOpen"/, '新建解析只替换右侧内容，左栏保留')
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
