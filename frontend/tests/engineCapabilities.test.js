import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import {
  buildPpocrv6TogglePayload,
  canEditPpocrv6,
  isPpocrv6Enabled,
  resolveEngineSelection,
} from '../src/utils/engineCapabilities.js'

const readSource = (relativePath) => readFileSync(
  fileURLToPath(new URL(relativePath, import.meta.url)),
  'utf8',
)

const uploadAreaSource = readSource('../src/components/UploadArea.vue')
const uploadStoreSource = readSource('../src/stores/upload.js')
const adminPanelSource = readSource('../src/views/AdminPanel.vue')

test('capabilities 只接受布尔 true', () => {
  assert.equal(isPpocrv6Enabled({ ppocrv6_enabled: true }), true)
  assert.equal(isPpocrv6Enabled({ ppocrv6_enabled: false }), false)
  assert.equal(isPpocrv6Enabled({ ppocrv6_enabled: 'true' }), false)
  assert.equal(isPpocrv6Enabled({}), false)
  assert.equal(isPpocrv6Enabled(null), false)
})

test('关闭 PP-OCRv6 时已选引擎复位为 MinerU', () => {
  assert.equal(resolveEngineSelection('ppocrv6', false), 'mineru')
  assert.equal(resolveEngineSelection('ppocrv6', true), 'ppocrv6')
  assert.equal(resolveEngineSelection('vl16', false), 'vl16')
  assert.equal(resolveEngineSelection('mineru', true), 'mineru')
})

test('管理员开关提交布尔值而不是字符串', () => {
  assert.deepEqual(buildPpocrv6TogglePayload(true), { ppocrv6_enabled: true })
  assert.deepEqual(buildPpocrv6TogglePayload(false), { ppocrv6_enabled: false })
})

test('只有管理员可以修改全局启用状态', () => {
  assert.equal(canEditPpocrv6(true), true)
  assert.equal(canEditPpocrv6(false), false)
  assert.equal(canEditPpocrv6(undefined), false)
})

test('上传区在引擎选择前显示启用勾选，普通用户只读且 v6 选项可禁用', () => {
  const enableIndex = uploadAreaSource.indexOf('启用 PP-OCRv6')
  const engineIndex = uploadAreaSource.indexOf('>引擎</span>')
  assert.ok(enableIndex > -1, '未找到启用 PP-OCRv6 勾选')
  assert.ok(engineIndex > enableIndex, '启用勾选必须位于引擎选择之前')
  assert.match(uploadAreaSource, /:disabled="!canEditPpocrv6 \|\| uploadStore\.ppocrv6Saving"/)
  assert.match(uploadAreaSource, /value="ppocrv6"[^>]*:disabled="!uploadStore\.ppocrv6Enabled"/)
  assert.match(uploadAreaSource, /uploadStore\.fetchEngineCapabilities\(\)/)
  assert.doesNotMatch(uploadAreaSource, /axios\.[a-z]+\([^)]*\/(ensure|load)/)
})

test('上传 store 读取 capabilities 并通过管理员设置写回，不触发引擎加载', () => {
  assert.match(uploadStoreSource, /axios\.get\('\/api\/v1\/engines\/capabilities'\)/)
  assert.match(uploadStoreSource, /axios\.put\('\/api\/v1\/admin\/settings'/)
  assert.match(uploadStoreSource, /resolveEngineSelection\(this\.engine, this\.ppocrv6Enabled\)/)
  assert.doesNotMatch(uploadStoreSource, /axios\.[a-z]+\([^)]*\/(ensure|load)/)
})

test('管理后台把 ppocrv6_enabled 渲染为布尔开关', () => {
  assert.match(adminPanelSource, /boolSettings/)
  assert.match(adminPanelSource, /v\.type === 'bool'/)
  assert.match(adminPanelSource, /<el-switch[^>]*v-model="settingsData\[key\]\.value"/)
  assert.match(adminPanelSource, /v-for="\(meta, key\) in boolSettings"/)
})
