import assert from 'node:assert/strict'
import test from 'node:test'

import { JSDOM } from 'jsdom'
import MarkdownIt from 'markdown-it'

import {
  MARKDOWN_CHUNK_SIZE,
  MARKDOWN_CHUNK_THRESHOLD,
  buildMarkdownChunkPlan,
  createChunkRenderScheduler,
  isChunkedMarkdownResult,
  renderMarkdownChunk,
  splitMarkdownSource,
} from '../src/utils/markdownChunks.js'

const md = new MarkdownIt({ html: true, linkify: true, breaks: true }).enable('table')

// 每块约 15k 字符，保证多个顶层块可以被 50k 的目标块大小合并/切分。
function paragraph(index, size = 15000) {
  return `## P${index}\n\n${String(index).repeat(4)}${'x'.repeat(size - 4)}`
}

function fillerParagraphs(count, size = 15000) {
  return Array.from({ length: count }, (_, index) => paragraph(index + 1, size)).join('\n\n')
}

test('空结果返回空数组，小结果原样返回且不整篇解析', () => {
  assert.deepEqual(splitMarkdownSource(md, ''), [])
  assert.deepEqual(splitMarkdownSource(md, '## 小结果\n\n内容'), ['## 小结果\n\n内容'])
  // 恰好等于阈值仍走原路径；只有严格大于阈值才分块
  const exactThreshold = 'a'.repeat(MARKDOWN_CHUNK_THRESHOLD)
  assert.deepEqual(splitMarkdownSource(md, exactThreshold), [exactThreshold])
})

test('超过阈值按顶层块边界分块，内容无丢失无重复', () => {
  const source = fillerParagraphs(20)
  assert.ok(source.length > MARKDOWN_CHUNK_THRESHOLD)
  const chunks = splitMarkdownSource(md, source)

  assert.ok(chunks.length > 1)
  // 行区间连续切片：用换行拼回必须与原始 Markdown 完全一致
  assert.equal(chunks.join('\n'), source)
  let offset = 0
  for (const [index, chunk] of chunks.entries()) {
    assert.ok(chunk.length <= MARKDOWN_CHUNK_SIZE, `chunk 超过目标大小：${chunk.length}`)
    assert.ok(source.startsWith(chunk, offset), '分段内容与原始 Markdown 错位')
    if (index > 0) {
      // 分段必须从顶层块起始行开始：前一行是空行，不能从长段落中间切开
      assert.ok(source.slice(0, offset).endsWith('\n\n'), '分块未从顶层块边界开始')
    }
    offset += chunk.length + (index < chunks.length - 1 ? 1 : 0)
  }
})

test('表格、代码围栏和 HTML 块不跨块切断，块间空行保留', () => {
  const parts = []
  for (let index = 0; index < 10; index += 1) {
    parts.push(`## S${index}`)
    parts.push([
      '| 列A | 列B |',
      '| --- | --- |',
      ...Array.from({ length: 60 }, (_, row) => `| 行${index}-${row} | ${'表'.repeat(300)} |`),
    ].join('\n'))
    parts.push(['```text', `fence-${index}`, 'y'.repeat(12000), '```'].join('\n'))
    parts.push(['<div class="box">', `html-${index}`, 'z'.repeat(8000), '</div>'].join('\n'))
  }
  const source = parts.join('\n\n')
  assert.ok(source.length > MARKDOWN_CHUNK_THRESHOLD)
  const chunks = splitMarkdownSource(md, source)

  assert.ok(chunks.length > 1)
  assert.equal(chunks.join('\n'), source)
  for (const chunk of chunks) {
    assert.equal((chunk.match(/```/g) || []).length % 2, 0, '围栏被切断')
    assert.equal(
      (chunk.match(/<div class="box">/g) || []).length,
      (chunk.match(/<\/div>/g) || []).length,
      'HTML 块被切断',
    )
    if (chunk.includes('| 列A |')) {
      assert.ok(chunk.includes('| --- | --- |'), '表格头与分隔行被拆开')
      assert.ok(chunk.includes('| 行'), '表格行被拆开')
    }
  }
})

test('单个超过目标大小的顶层块保持完整', () => {
  const huge = `## 超大块\n\n${'q'.repeat(70000)}`
  const source = `${huge}\n\n${fillerParagraphs(10)}`
  assert.ok(source.length > MARKDOWN_CHUNK_THRESHOLD)
  const chunks = splitMarkdownSource(md, source)

  const hugeChunk = chunks.find((chunk) => chunk.includes('q'.repeat(1000)))
  assert.ok(hugeChunk, '未找到超大块所在分段')
  assert.ok(hugeChunk.length > MARKDOWN_CHUNK_SIZE)
  assert.equal((hugeChunk.match(/q/g) || []).length, 70000)
  assert.equal(hugeChunk.trim(), 'q'.repeat(70000), '超大段落不得被拆到多个分段')
  assert.equal(chunks.join('\n'), source)
})

test('跨段引用链接复用整篇 references', () => {
  const windows = new JSDOM('<!doctype html><html><body></body></html>').window
  const source = [
    '前文使用 [跨段链接][shared]。',
    '',
    fillerParagraphs(18),
    '',
    '[shared]: https://example.com/跨段',
  ].join('\n')
  assert.ok(source.length > MARKDOWN_CHUNK_THRESHOLD)

  const plan = buildMarkdownChunkPlan(md, source)
  assert.deepEqual(Object.keys(plan.references), ['SHARED'])
  assert.ok(plan.chunks.length > 1)

  const usageChunk = plan.chunks.find((chunk) => chunk.includes('[跨段链接][shared]'))
  assert.ok(usageChunk, '跨段引用使用处未落在任何分段')
  assert.equal(usageChunk.includes('[shared]:'), false, '引用定义应与使用处不同段以验证复用')

  const withReferences = renderMarkdownChunk(md, usageChunk, {
    references: plan.references,
    windowRef: windows,
  })
  assert.match(withReferences, /href="https:\/\/example\.com\/[^"]*"/)

  const withoutReferences = renderMarkdownChunk(md, usageChunk, { windowRef: windows })
  assert.equal(withoutReferences.includes('example.com'), false)
})

test('每段独立消毒：保留 data:image，移除 XSS 与危险协议', () => {
  const windows = new JSDOM('<!doctype html><html><body></body></html>').window
  const html = renderMarkdownChunk(md, [
    '![图](data:image/png;base64,AAAA)',
    '',
    '<script>alert(1)</script>',
    '',
    '<img src="x" onerror="alert(1)">',
    '',
    '[危险](javascript:alert(1))',
  ].join('\n'), { windowRef: windows })

  assert.match(html, /<img[^>]+src="data:image\/png;base64,AAAA"/)
  assert.equal(/<script/i.test(html), false)
  assert.equal(/onerror/i.test(html), false)
  assert.equal(/href="javascript:/i.test(html), false)
})

test('调度器首帧只挂第一段，后续逐帧追加且取消后不再更新', () => {
  const frames = []
  const cancelled = []
  const updates = []
  const scheduler = createChunkRenderScheduler({
    requestFrame: (callback) => {
      frames.push(callback)
      return frames.length - 1
    },
    cancelFrame: (id) => cancelled.push(id),
    setTimer: () => {
      throw new Error('不应使用 timeout')
    },
    clearTimer: () => {},
  })

  scheduler.start({
    chunks: ['a', 'b', 'c'],
    render: (index) => `chunk-${index}`,
    onUpdate: (mounted) => updates.push(mounted),
    shouldContinue: () => true,
  })

  assert.deepEqual(updates.at(-1), ['chunk-0'], '首帧不得渲染全部段')
  frames.shift()()
  assert.deepEqual(updates.at(-1), ['chunk-0', 'chunk-1'])
  frames.shift()()
  assert.deepEqual(updates.at(-1), ['chunk-0', 'chunk-1', 'chunk-2'])
  assert.equal(frames.length, 0, '全部挂载后不应继续调度')

  scheduler.start({
    chunks: ['x', 'y', 'z'],
    render: (index) => `next-${index}`,
    onUpdate: (mounted) => updates.push(mounted),
    shouldContinue: () => true,
  })
  assert.deepEqual(updates.at(-1), ['next-0'])
  scheduler.cancel()
  assert.ok(cancelled.length > 0, '取消必须撤销待执行的帧')
  const stale = frames.shift()
  if (stale) stale()
  assert.deepEqual(updates.at(-1), ['next-0'], '取消后的旧帧不得追加内容')
})

test('调度器逐帧校验取消键，条件失效立即停止', () => {
  const frames = []
  const updates = []
  let current = true
  const scheduler = createChunkRenderScheduler({
    requestFrame: (callback) => {
      frames.push(callback)
      return frames.length - 1
    },
    cancelFrame: () => {},
    setTimer: () => {
      throw new Error('不应使用 timeout')
    },
    clearTimer: () => {},
  })

  scheduler.start({
    chunks: ['a', 'b', 'c', 'd'],
    render: (index) => `chunk-${index}`,
    onUpdate: (mounted) => updates.push(mounted),
    shouldContinue: () => current,
  })

  frames.shift()()
  assert.deepEqual(updates.at(-1), ['chunk-0', 'chunk-1'])
  current = false
  frames.shift()()
  assert.deepEqual(updates.at(-1), ['chunk-0', 'chunk-1'])
  assert.equal(frames.length, 0, '取消键失效后不得继续调度')
})

test('无 requestAnimationFrame 时回退到 timeout', () => {
  const timers = []
  const updates = []
  const scheduler = createChunkRenderScheduler({
    requestFrame: null,
    cancelFrame: null,
    setTimer: (callback) => {
      timers.push(callback)
      return timers.length - 1
    },
    clearTimer: () => {},
  })

  scheduler.start({
    chunks: ['a', 'b'],
    render: (index) => `chunk-${index}`,
    onUpdate: (mounted) => updates.push(mounted),
  })
  assert.deepEqual(updates.at(-1), ['chunk-0'])
  assert.equal(timers.length, 1)
  timers.shift()()
  assert.deepEqual(updates.at(-1), ['chunk-0', 'chunk-1'])
})

test('仅 md + legacy + 严格超过阈值才启用分块，VL/PP 大结果不分块', () => {
  const large = 'x'.repeat(MARKDOWN_CHUNK_THRESHOLD + 1)
  assert.equal(isChunkedMarkdownResult(large, { viewMode: 'md', mode: 'legacy' }), true)
  assert.equal(isChunkedMarkdownResult(large, { viewMode: 'md', mode: 'blocks' }), false)
  assert.equal(isChunkedMarkdownResult(large, { viewMode: 'md', mode: 'lines' }), false)
  assert.equal(isChunkedMarkdownResult(large, { viewMode: 'blocks', mode: 'legacy' }), false)
  assert.equal(isChunkedMarkdownResult(large, { viewMode: 'visual', mode: 'legacy' }), false)
  assert.equal(
    isChunkedMarkdownResult('x'.repeat(MARKDOWN_CHUNK_THRESHOLD), { viewMode: 'md', mode: 'legacy' }),
    false,
  )
})
