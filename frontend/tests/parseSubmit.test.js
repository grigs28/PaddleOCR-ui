import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import test from 'node:test'
import { fileURLToPath } from 'node:url'

import axios from 'axios'
import { ElMessage } from 'element-plus'
import { createPinia, setActivePinia } from 'pinia'

import { useTaskStore } from '../src/stores/task.js'
import { useUploadStore } from '../src/stores/upload.js'

const readSource = (relativePath) => readFileSync(
  fileURLToPath(new URL(relativePath, import.meta.url)),
  'utf8',
)

const uploadAreaSource = readSource('../src/components/UploadArea.vue')
const workspaceSource = readSource('../src/views/TaskWorkspace.vue')
const workspaceTemplate = workspaceSource.slice(0, workspaceSource.indexOf('<script'))

function setup(files) {
  setActivePinia(createPinia())
  const upload = useUploadStore()
  const task = useTaskStore()
  upload.addFiles(files.map(({ name, size = 1024 }) => ({ name, size })))
  return { upload, task }
}

const uploadFailure = (detail) => Object.assign(new Error(detail), {
  response: { data: { detail } },
})

test('部分失败：返回成功任务 ID 与失败文件 ID，成功文件移除、失败文件保留', async (t) => {
  const { upload, task } = setup([
    { name: 'a.pdf' },
    { name: 'b.pdf' },
    { name: 'c.pdf' },
  ])
  const ids = upload.files.map((file) => file.id)

  let call = 0
  t.mock.method(axios, 'post', async () => {
    const index = call++
    // Promise.all 按文件顺序同步发起请求，第 2 个文件失败
    if (index === 1) throw uploadFailure('上传失败: boom')
    return { data: { task_id: `task-${index}` } }
  })

  const result = await upload.startUpload()

  assert.deepEqual(result.submitted, ['task-0', 'task-2'])
  assert.deepEqual(result.failed, [ids[1]])
  assert.equal(upload.uploading, false)
  assert.equal(upload.files.length, 1, '只保留失败文件')
  assert.equal(upload.files[0].id, ids[1])
  assert.equal(upload.files[0].status, 'error')
  assert.equal(upload.files[0].errorMsg, '上传失败: boom')
  assert.deepEqual(task.activeTasks.map((item) => item.id), ['task-0', 'task-2'])
})

test('全部失败：submitted 为空，所有文件保留且不入任务队列', async (t) => {
  const { upload, task } = setup([
    { name: 'a.pdf' },
    { name: 'b.pdf' },
  ])
  const ids = upload.files.map((file) => file.id)

  t.mock.method(axios, 'post', async () => {
    throw uploadFailure('服务不可用')
  })

  const result = await upload.startUpload()

  assert.deepEqual(result, { submitted: [], failed: ids })
  assert.equal(upload.files.length, 2)
  assert.ok(upload.files.every((file) => file.status === 'error'))
  assert.equal(task.activeTasks.length, 0)
})

test('全部成功：submitted 按文件顺序返回，failed 为空，文件列表清空', async (t) => {
  const { upload } = setup([{ name: 'a.pdf' }, { name: 'b.pdf' }])

  let call = 0
  t.mock.method(axios, 'post', async () => ({
    data: { task_id: `task-${call++}` },
  }))

  const result = await upload.startUpload()

  assert.deepEqual(result, { submitted: ['task-0', 'task-1'], failed: [] })
  assert.equal(upload.files.length, 0)
})

test('混合 DWG/PDF：保持错误提示，返回空结果且不发请求', async (t) => {
  const { upload } = setup([
    { name: 'plan.dwg' },
    { name: 'scan.pdf' },
  ])
  const error = t.mock.method(ElMessage, 'error', () => {})
  const post = t.mock.method(axios, 'post', async () => ({ data: { task_id: 'nope' } }))

  const result = await upload.startUpload()

  assert.deepEqual(result, { submitted: [], failed: [] })
  assert.equal(post.mock.callCount(), 0)
  assert.equal(error.mock.callCount(), 1)
  assert.match(error.mock.calls[0].arguments[0], /不能同时上传 DWG 和 PDF/)
})

test('UploadArea 等待提交结果后 emit submitted，异常时提示并只声明 close/submitted 两个事件', () => {
  assert.match(uploadAreaSource, /defineEmits\(\['close', 'submitted'\]\)/)
  const handler = /const handleSubmit = async \(\) => \{([\s\S]*?)\n\}/.exec(uploadAreaSource)
  assert.ok(handler, '提交处理器必须为 async 并等待 startUpload')
  const body = handler[1]
  assert.match(body, /await uploadStore\.startUpload\(\)/)
  assert.ok(
    body.indexOf('await uploadStore.startUpload()') < body.indexOf("emit('submitted', result)"),
    '必须先等待提交结果再 emit',
  )
  assert.match(body, /try\s*\{/, '提交必须包在 try 中，异常不能冒泡成未捕获错误')
  assert.match(body, /catch\s*\(/, '提交必须捕获异常，避免按钮永久 loading')
  assert.match(body, /ElMessage\.error/, '提交异常必须提示用户')
  assert.match(workspaceTemplate, /<UploadArea[^>]*@submitted="onParseSubmitted"/)
})

test('响应缺少 task_id 按失败处理：保留文件并显示错误，不计入 submitted 与任务队列', async (t) => {
  const { upload, task } = setup([{ name: 'a.pdf' }])
  const ids = upload.files.map((file) => file.id)

  t.mock.method(axios, 'post', async () => ({ data: {} }))

  const result = await upload.startUpload()

  assert.deepEqual(result, { submitted: [], failed: ids })
  assert.equal(upload.uploading, false)
  assert.equal(upload.files.length, 1, '缺 task_id 的文件必须保留')
  assert.equal(upload.files[0].status, 'error')
  assert.match(upload.files[0].errorMsg, /任务 ID|task_id/)
  assert.equal(task.activeTasks.length, 0, '没有任务 ID 不得进入任务队列')
})

test('部分失败后再次提交只重试失败文件并成功返回', async (t) => {
  const { upload, task } = setup([{ name: 'a.pdf' }, { name: 'b.pdf' }])
  const ids = upload.files.map((file) => file.id)
  let call = 0

  const post = t.mock.method(axios, 'post', async () => {
    const index = call++
    // 第一次提交：第 2 个文件失败；第二次提交：只有失败文件被重试
    if (index === 1) throw uploadFailure('第一次失败')
    return { data: { task_id: `task-${index}` } }
  })

  const first = await upload.startUpload()
  assert.deepEqual(first.submitted, ['task-0'])
  assert.deepEqual(first.failed, [ids[1]])
  assert.deepEqual(upload.submittableFiles.map((file) => file.name), ['b.pdf'],
    '失败文件必须留在可提交集合中，按钮才可再次点击')

  const second = await upload.startUpload()

  assert.deepEqual(second, { submitted: ['task-2'], failed: [] }, '再次提交必须重试失败文件')
  assert.equal(post.mock.callCount(), 3, '失败文件应重新 POST，成功文件不重复提交')
  assert.equal(upload.files.length, 0)
  assert.deepEqual(task.activeTasks.map((item) => item.id).sort(), ['task-0', 'task-2'])
  assert.equal(upload.files.some((file) => file.status === 'error'), false, '重试成功后不得残留错误文件')
})

test('uploading 为真时并发调用直接返回，不重复 POST', async (t) => {
  const { upload } = setup([{ name: 'a.pdf' }])
  upload.uploading = true
  const post = t.mock.method(axios, 'post', async () => ({ data: { task_id: 'nope' } }))

  const result = await upload.startUpload()

  assert.deepEqual(result, { submitted: [], failed: [] })
  assert.equal(post.mock.callCount(), 0)
})

test('task_id 为数字 0 仍视为成功', async (t) => {
  const { upload, task } = setup([{ name: 'a.pdf' }])
  t.mock.method(axios, 'post', async () => ({ data: { task_id: 0 } }))

  const result = await upload.startUpload()

  assert.deepEqual(result, { submitted: [0], failed: [] })
  assert.equal(upload.files.length, 0)
  assert.deepEqual(task.activeTasks.map((item) => item.id), [0])
})

test('失败文件计入按钮计数与提交进度，错误文案允许换行', () => {
  assert.match(uploadAreaSource, /const submitDisabled = computed\(\(\) => \([\s\S]*?submittableFiles\.length === 0/)
  assert.match(uploadAreaSource, /开始解析（\$\{uploadStore\.submittableFiles\.length\}）/)
  assert.match(uploadAreaSource, /new Set\(uploadStore\.submittableFiles\.map\(f => f\.id\)\)/)
  assert.match(uploadAreaSource, /\.ocr-file-state\.is-error\s*\{[\s\S]*?white-space:\s*normal/)
})

test('入队阶段意外异常也会复位 uploading（try/finally 兜底）', async (t) => {
  const { upload, task } = setup([{ name: 'a.pdf' }])

  t.mock.method(axios, 'post', async () => ({ data: { task_id: 'task-x' } }))
  t.mock.method(task, 'addActiveTask', () => { throw new Error('queue boom') })

  await assert.rejects(upload.startUpload(), /queue boom/)
  assert.equal(upload.uploading, false, '异常后必须复位 uploading，避免按钮永久 loading')
})

test('onParseSubmitted 仅在全部成功时关闭解析页并选中首个任务', () => {
  const handler = /async function onParseSubmitted\(result\) \{([\s\S]*?)\n\}/.exec(workspaceSource)
  assert.ok(handler, '缺少 onParseSubmitted 处理器')
  const body = handler[1]

  assert.match(body, /submitted\.length === 0/, '全部失败必须留在解析页')
  assert.match(body, /failed\.length > 0/, '部分失败必须留在解析页并保留失败文件')
  const guardEnd = Math.max(body.indexOf('submitted.length === 0'), body.indexOf('failed.length > 0'))
  const closeIndex = body.indexOf('uploadStore.closeParse()')
  const selectIndex = body.indexOf('taskStore.selectTask(submitted[0])')
  assert.ok(closeIndex > guardEnd, '必须先通过全成功守卫再关闭解析页')
  assert.ok(selectIndex > closeIndex, '关闭解析页后再选中首个任务')
})
