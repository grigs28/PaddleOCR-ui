import assert from 'node:assert/strict'
import test from 'node:test'

import {
  createPreviewViewState,
  defaultPreviewViewMode,
  reducePreviewViewState,
} from '../src/utils/previewTabs.js'

test('默认页签按可用视图选择：可视化 > 块视图 > Markdown', () => {
  assert.equal(defaultPreviewViewMode({ showVisual: true, showBlocks: true }), 'visual')
  assert.equal(defaultPreviewViewMode({ showVisual: false, showBlocks: true }), 'blocks')
  assert.equal(defaultPreviewViewMode({ showVisual: false, showBlocks: false }), 'md')
})

test('数据晚到且用户未选页签时进入默认块视图', () => {
  let state = createPreviewViewState()
  state = reducePreviewViewState(state, { displayChanged: true })
  assert.deepEqual(state, { mode: 'md', userSelected: false })

  // 结果到达：pages 出现，块视图可用
  state = reducePreviewViewState(state, {
    displayChanged: true,
    showBlocks: true,
    showVisual: false,
  })
  assert.deepEqual(state, { mode: 'blocks', userSelected: false })
})

test('用户主动选择页签后，结果晚到不得重置页签', () => {
  let state = createPreviewViewState()
  state = reducePreviewViewState(state, { selectedMode: 'text', showBlocks: false })
  assert.deepEqual(state, { mode: 'text', userSelected: true })

  // 结果晚到导致 mode/pages 变化，但用户已选择，保持原页签
  state = reducePreviewViewState(state, {
    displayChanged: true,
    showBlocks: true,
    showVisual: false,
  })
  assert.deepEqual(state, { mode: 'text', userSelected: true })

  state = reducePreviewViewState(state, {
    displayChanged: true,
    showBlocks: false,
    showVisual: true,
  })
  assert.deepEqual(state, { mode: 'text', userSelected: true })
})

test('只有 taskId/engine 变化才重置用户页签并恢复默认', () => {
  let state = createPreviewViewState()
  state = reducePreviewViewState(state, { selectedMode: 'json', showBlocks: true })

  // 同任务数据形态变化不重置
  state = reducePreviewViewState(state, {
    displayChanged: true,
    showBlocks: true,
  })
  assert.equal(state.mode, 'json')
  assert.equal(state.userSelected, true)

  // 切换任务/引擎：重置用户选择，回到默认页签
  state = reducePreviewViewState(state, {
    identityChanged: true,
    showBlocks: true,
    showVisual: false,
  })
  assert.deepEqual(state, { mode: 'blocks', userSelected: false })
})

test('非法页签目标被忽略', () => {
  const state = createPreviewViewState()
  assert.deepEqual(
    reducePreviewViewState(state, { selectedMode: 'unknown', showBlocks: true }),
    state,
  )
})
