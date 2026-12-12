/**
 * 结果面板共享的纯函数：页码钳制、当前页 raw 选择、块 key 作用域和 JSON 格式化。
 * 这里不做 DOM 操作，便于 Node 单元测试复用。
 */

export const LEGACY_JSON_LIMIT = 200_000
export const JSON_TRUNCATE_LIMIT = LEGACY_JSON_LIMIT

/**
 * 把页码钳制到 [1, pageCount]。页码非法时回落到 1；无有效页数时只保证 >= 1。
 */
export function clampPageNumber(value, pageCount = null) {
  const parsed = Number.isFinite(value) ? Math.trunc(value) : 1
  const min = Math.max(1, parsed)
  const max = Number.isInteger(pageCount) && pageCount > 0 ? pageCount : null
  return max ? Math.min(max, min) : min
}

/**
 * 只按页下标读取当前页 raw，绝不把整份 pages 字符串化。
 */
export function selectPageRaw(pages, currentPage) {
  if (!Array.isArray(pages) || pages.length === 0) return null
  const index = clampPageNumber(currentPage, pages.length) - 1
  const page = pages[index]
  return page && typeof page === 'object' ? page : null
}

/**
 * 给块 key 加任务前缀，保证切换任务后残留 key 不可能与另一任务的块相同。
 * 返回新 pages，不修改入参。
 */
export function prefixBlockKeys(pages, taskId) {
  if (!Array.isArray(pages)) return []
  const prefix = taskId == null ? '' : `${taskId}:`
  return pages.map((page) => {
    if (!page || typeof page !== 'object') return page
    const blocks = Array.isArray(page.blocks)
      ? page.blocks.map((block) => (
        block && typeof block === 'object'
          ? { ...block, key: `${prefix}${block.key}` }
          : block
      ))
      : []
    return { ...page, blocks }
  })
}

function parseJsonSource(raw) {
  if (typeof raw === 'string') {
    const trimmed = raw.trim()
    if (!trimmed) return { valid: false, text: '' }
    try {
      return { valid: true, value: JSON.parse(trimmed) }
    } catch {
      return { valid: false, text: raw }
    }
  }
  if (raw == null) return { valid: false, text: '' }
  return { valid: true, value: raw }
}

function truncateText(text, limit) {
  if (text.length <= limit) return { text, truncated: false }
  return { text: text.slice(0, limit), truncated: true }
}

function formatValue(raw, limit) {
  const parsed = parseJsonSource(raw)
  if (!parsed.valid && !parsed.text) return null
  const text = parsed.valid ? JSON.stringify(parsed.value, null, 2) : parsed.text
  return truncateText(text, limit)
}

/**
 * 当前页 JSON：pages 存在时只格式化该页 raw；页内无 raw 时返回 page-empty。
 */
export function formatPageJson(pages, currentPage, limit = JSON_TRUNCATE_LIMIT) {
  const page = selectPageRaw(pages, currentPage)
  if (!page) return { text: '', truncated: false, mode: 'empty', pageNumber: null }
  const formatted = formatValue(page.raw, limit)
  if (!formatted) {
    return {
      text: '',
      truncated: false,
      mode: 'page-empty',
      pageNumber: page.pageNumber ?? null,
    }
  }
  return {
    ...formatted,
    mode: 'page',
    pageNumber: page.pageNumber ?? null,
  }
}

/**
 * 无页数据时的兼容展示：整份 raw 最多保留 limit 个字符。
 */
export function formatLegacyJson(raw, limit = JSON_TRUNCATE_LIMIT) {
  const formatted = formatValue(raw, limit)
  if (!formatted) return { text: '', truncated: false, mode: 'empty', pageNumber: null }
  return { ...formatted, mode: 'legacy', pageNumber: null }
}

/**
 * ResultJsonView 的统一入口：有分页数据时只看当前页，否则退回整份 raw。
 */
export function formatResultJson({ raw, pages, currentPage, limit = JSON_TRUNCATE_LIMIT } = {}) {
  if (Array.isArray(pages) && pages.length > 0) {
    return formatPageJson(pages, currentPage, limit)
  }
  return formatLegacyJson(raw, limit)
}
