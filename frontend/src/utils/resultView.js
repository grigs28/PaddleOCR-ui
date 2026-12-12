/**
 * 结果面板共享的纯函数：页码钳制、当前页 raw 选择、块 key 作用域和 JSON 格式化。
 * 这里不做 DOM 操作，便于 Node 单元测试复用。
 */

export const LEGACY_JSON_LIMIT = 200_000
export const JSON_TRUNCATE_LIMIT = LEGACY_JSON_LIMIT
export const JSON_IMAGE_VALUE_LIMIT = 10_000

const IMAGE_FIELD_PATTERN = /(?:image|base64|png|jpe?g)/i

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
 * 分页结果的最大页号。跳页/缺页时不能用数组长度冒充页号。
 */
export function pageCountOf(pages) {
  if (!Array.isArray(pages) || pages.length === 0) return 0
  let maxPage = 0
  for (const page of pages) {
    if (page && Number.isInteger(page.pageNumber) && page.pageNumber > maxPage) {
      maxPage = page.pageNumber
    }
  }
  return maxPage || pages.length
}

/**
 * 按 pageNumber 找页，绝不按数组下标兜底，避免缺页/跳页时串页。
 */
export function findPageByNumber(pages, currentPage) {
  if (!Array.isArray(pages) || pages.length === 0) return null
  const pageNumber = clampPageNumber(currentPage, pageCountOf(pages))
  return pages.find((page) => page && page.pageNumber === pageNumber) || null
}

/**
 * 只按页号读取当前页 raw，绝不把整份 pages 字符串化。
 */
export function selectPageRaw(pages, currentPage) {
  return findPageByNumber(pages, currentPage)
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

function shouldProjectImageValue(key, value, limit) {
  if (typeof value !== 'string' || value.length <= limit) return false
  return IMAGE_FIELD_PATTERN.test(key || '') || /^data:image\//i.test(value)
}

function projectValue(value, key, limit) {
  if (typeof value === 'string') {
    if (shouldProjectImageValue(key, value, limit)) {
      return `[已省略超长图片/Base64字段：${value.length} 字符，下载完整 JSON 查看]`
    }
    return value
  }
  if (Array.isArray(value)) {
    return value.map((item) => projectValue(item, key, limit))
  }
  if (value && typeof value === 'object') {
    const projected = {}
    for (const [childKey, childValue] of Object.entries(value)) {
      projected[childKey] = projectValue(childValue, childKey, limit)
    }
    return projected
  }
  return value
}

/**
 * 展示用投影：只省略超长的图片/Base64 字段，保留文本、坐标和结构。
 * 返回新对象，不修改原始数据，下载接口仍能拿到完整 JSON。
 */
export function projectJsonForDisplay(value, limit = JSON_IMAGE_VALUE_LIMIT) {
  return projectValue(value, '', limit)
}

function truncateText(text, limit) {
  if (text.length <= limit) return { text, truncated: false }
  return { text: text.slice(0, limit), truncated: true }
}

function formatValue(raw, limit) {
  const parsed = parseJsonSource(raw)
  if (!parsed.valid && !parsed.text) return null
  const text = parsed.valid
    ? JSON.stringify(projectJsonForDisplay(parsed.value), null, 2)
    : parsed.text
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

/**
 * legacy 无分页数据的格式化缓存：同一 raw 只整篇 stringify 一次。
 * 页码变化不参与缓存键，因此翻页不会重复格式化；换任务/换 raw 时自动重算。
 */
export function createLegacyJsonCache(limit = JSON_TRUNCATE_LIMIT) {
  let cachedSource
  let cachedResult = null
  return {
    format(raw) {
      if (cachedResult && Object.is(cachedSource, raw)) return cachedResult
      cachedSource = raw
      cachedResult = formatLegacyJson(raw, limit)
      return cachedResult
    },
    clear() {
      cachedSource = undefined
      cachedResult = null
    },
  }
}
