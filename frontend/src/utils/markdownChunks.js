import { sanitizeHtml } from './sanitizeHtml.js'

/**
 * legacy Markdown 分块渲染的阈值与目标块大小。
 * 只有严格超过 threshold 的结果才进入分块路径；单个超过 chunkSize 的块保持完整。
 */
export const MARKDOWN_CHUNK_THRESHOLD = 200_000
export const MARKDOWN_CHUNK_SIZE = 50_000

/**
 * 只允许 md + legacy + 大结果进入分块路径。
 * VL 的 blocks / PP-OCRv6 的 lines 即使结果很大也只渲染当前页块/文字层。
 */
export function isChunkedMarkdownResult(source, { viewMode, mode, threshold = MARKDOWN_CHUNK_THRESHOLD } = {}) {
  return (
    viewMode === 'md'
    && mode === 'legacy'
    && typeof source === 'string'
    && source.length > threshold
  )
}

/**
 * 从 markdown-it 顶层 token 的 map 收集原始行区间。
 * 只看 level 0；嵌套容器内的 token 由外层顶层块覆盖。
 * 区间游标单调向前，重叠只扩展尾部，避免 list/blockquote 的容错重复。
 */
function collectBlockRanges(tokens) {
  const ranges = []
  if (!Array.isArray(tokens)) return ranges
  for (const token of tokens) {
    if (!token || token.level !== 0) continue
    const map = token.map
    if (!Array.isArray(map) || map.length !== 2) continue
    const start = Number(map[0])
    const end = Number(map[1])
    if (!Number.isInteger(start) || !Number.isInteger(end)) continue
    if (start < 0 || end <= start) continue
    const last = ranges[ranges.length - 1]
    if (last && start <= last.end) {
      if (end > last.end) last.end = end
      continue
    }
    ranges.push({ start, end })
  }
  return ranges
}

/**
 * 按原始行区间切片：每个分段从上一个顶层块起点到下一個顶层块起点，
 * 因此块间空行、列表/引用内部的换行都原样保留；
 * 只有「加入下一个块会超过 chunkSize」时才在下个块起点切开。
 */
function buildChunks(lines, ranges, chunkSize) {
  if (!ranges.length) return [lines.join('\n')]
  // token.map 是行号；这里换算为原始字符偏移，按字符预算分组。
  const lineStarts = new Array(lines.length + 1)
  lineStarts[0] = 0
  for (let index = 0; index < lines.length; index += 1) {
    lineStarts[index + 1] = lineStarts[index]
      + lines[index].length
      + (index < lines.length - 1 ? 1 : 0)
  }

  const chunks = []
  let chunkStart = 0
  for (let index = 1; index < ranges.length; index += 1) {
    const next = ranges[index]
    if (lineStarts[next.end] - lineStarts[chunkStart] > chunkSize) {
      chunks.push(lines.slice(chunkStart, next.start).join('\n'))
      chunkStart = next.start
    }
  }
  chunks.push(lines.slice(chunkStart).join('\n'))
  return chunks
}

/**
 * 整篇解析一次，得到顶层块行区间和 env.references。
 * 后续每段渲染共用 references，跨段 [text][id] 仍可解析。
 */
export function buildMarkdownChunkPlan(md, source, options = {}) {
  const {
    threshold = MARKDOWN_CHUNK_THRESHOLD,
    chunkSize = MARKDOWN_CHUNK_SIZE,
  } = options
  const text = typeof source === 'string' ? source : ''
  if (!text) return { chunks: [], references: {} }
  if (text.length <= threshold) return { chunks: [text], references: {} }

  const env = {}
  const tokens = md.parse(text, env)
  const chunks = buildChunks(text.split('\n'), collectBlockRanges(tokens), chunkSize)
  return { chunks, references: { ...(env.references || {}) } }
}

/**
 * 兼容接口：小结果返回 [source]，空结果返回 []。
 */
export function splitMarkdownSource(md, source, options = {}) {
  return buildMarkdownChunkPlan(md, source, options).chunks
}

/**
 * 单段渲染并立即消毒；references 必须来自整篇解析，不能只保留当前段。
 */
export function renderMarkdownChunk(md, source, { references = {}, windowRef } = {}) {
  const html = md.render(source, { references: { ...references } })
  return sanitizeHtml(html, windowRef)
}

/**
 * 逐段挂载调度器：同步挂载第一段，后续每帧挂载一段。
 * cancel() 使代次失效并撤销待执行帧；start() 前会先取消旧调度。
 * shouldContinue 由调用方传入（组件里包含 taskId + viewMode + result 版本）。
 */
export function createChunkRenderScheduler({
  requestFrame = typeof globalThis.requestAnimationFrame === 'function'
    ? globalThis.requestAnimationFrame.bind(globalThis)
    : null,
  cancelFrame = typeof globalThis.cancelAnimationFrame === 'function'
    ? globalThis.cancelAnimationFrame.bind(globalThis)
    : null,
  setTimer = (callback) => setTimeout(callback, 0),
  clearTimer = (id) => clearTimeout(id),
} = {}) {
  let generation = 0
  let handle = null
  let usingFrame = false

  function clearPending() {
    if (handle == null) return
    if (usingFrame && cancelFrame) cancelFrame(handle)
    else clearTimer(handle)
    handle = null
    usingFrame = false
  }

  function cancel() {
    generation += 1
    clearPending()
  }

  function start({ chunks, render, onUpdate, shouldContinue = () => true }) {
    cancel()
    const runGeneration = generation
    const list = Array.isArray(chunks) ? chunks : []
    if (list.length === 0) {
      onUpdate([])
      return runGeneration
    }

    const mounted = [render(0)]
    onUpdate(mounted.slice())
    let index = 1

    const step = () => {
      handle = null
      usingFrame = false
      if (runGeneration !== generation) return
      if (!shouldContinue()) return
      if (index >= list.length) return
      mounted.push(render(index))
      index += 1
      onUpdate(mounted.slice())
      scheduleNext()
    }

    function scheduleNext() {
      if (index >= list.length) return
      if (requestFrame) {
        usingFrame = true
        handle = requestFrame(step)
      } else {
        usingFrame = false
        handle = setTimer(step)
      }
    }

    scheduleNext()
    return runGeneration
  }

  return { start, cancel }
}
