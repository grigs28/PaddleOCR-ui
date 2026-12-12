import { MINERU_COORDINATE_SPACE, quadToBbox } from './pdfGeometry.js'

const VL_ENGINES = new Set(['vl16', 'vl18'])

function defaultMode(engine) {
  if (engine === 'ppocrv6') return 'lines'
  if (engine === 'mineru') return 'legacy'
  return 'blocks'
}

function parseInput(input) {
  if (input == null) return { value: null, error: '缺少 OCR 结果' }
  if (typeof input === 'string') {
    try {
      return { value: JSON.parse(input), error: null }
    } catch {
      return { value: null, error: 'OCR 结果不是合法 JSON' }
    }
  }
  if (typeof input === 'object') return { value: input, error: null }
  return { value: null, error: 'OCR 结果类型不支持' }
}

function toPositiveNumber(value) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null
}

function toContent(value) {
  if (typeof value === 'string') return value
  if (value == null) return ''
  return String(value)
}

function normalizeBbox(value) {
  if (!Array.isArray(value) || value.length < 4) return null
  const bbox = value.slice(0, 4)
  if (!bbox.every((item) => typeof item === 'number' && Number.isFinite(item))) return null
  const [xmin, ymin, xmax, ymax] = bbox
  if (xmax <= xmin || ymax <= ymin) return null
  return bbox
}

function normalizeQuad(value) {
  return quadToBbox(value) ? value : null
}

function extractLayoutResults(parsed) {
  if (Array.isArray(parsed)) return parsed
  if (parsed && typeof parsed === 'object') {
    if (Array.isArray(parsed.layoutParsingResults)) return parsed.layoutParsingResults
    if (parsed.result && Array.isArray(parsed.result.layoutParsingResults)) {
      return parsed.result.layoutParsingResults
    }
  }
  return null
}

function normalizeVl(input) {
  const mode = 'blocks'
  const parsed = parseInput(input)
  if (parsed.error) return { pages: [], mode, raw: null, error: parsed.error }

  const layoutResults = extractLayoutResults(parsed.value)
  if (!layoutResults) {
    return { pages: [], mode, raw: parsed.value, error: '缺少 layoutParsingResults' }
  }

  const pages = layoutResults.map((layoutPage, pageIndex) => {
    const pageSource = layoutPage && typeof layoutPage === 'object' ? layoutPage : {}
    const pruned =
      pageSource.prunedResult && typeof pageSource.prunedResult === 'object'
        ? pageSource.prunedResult
        : {}
    const items = Array.isArray(pruned.parsing_res_list) ? pruned.parsing_res_list : []

    const blocks = items.map((item, blockIndex) => {
      const blockSource = item && typeof item === 'object' ? item : {}
      const blockId =
        blockSource.block_id ?? blockSource.global_block_id ?? blockIndex

      return {
        key: `${pageIndex + 1}:${blockId}:${blockIndex}`,
        label: toContent(blockSource.block_label) || 'text',
        content: toContent(blockSource.block_content),
        bbox: normalizeBbox(blockSource.block_bbox),
        quad: normalizeQuad(blockSource.block_polygon_points),
        order:
          typeof blockSource.block_order === 'number' && Number.isFinite(blockSource.block_order)
            ? blockSource.block_order
            : null,
        raw: blockSource,
      }
    })

    return {
      pageNumber: pageIndex + 1,
      width: toPositiveNumber(pruned.width ?? pageSource.width),
      height: toPositiveNumber(pruned.height ?? pageSource.height),
      blocks,
      raw: pruned,
    }
  })

  return { pages, mode, raw: parsed.value, error: null }
}

function normalizeLines(input) {
  const mode = 'lines'
  const parsed = parseInput(input)
  if (parsed.error) return { pages: [], mode, raw: null, error: parsed.error }
  if (!Array.isArray(parsed.value)) {
    return { pages: [], mode, raw: parsed.value, error: 'PP-OCRv6 结果不是数组' }
  }

  const pages = parsed.value.map((page, pageIndex) => {
    const pageSource = page && typeof page === 'object' ? page : {}
    const texts = Array.isArray(pageSource.rec_texts) ? pageSource.rec_texts : []
    const polygons = Array.isArray(pageSource.dt_polys)
      ? pageSource.dt_polys
      : Array.isArray(pageSource.rec_polys)
        ? pageSource.rec_polys
        : []
    const scores = Array.isArray(pageSource.rec_scores) ? pageSource.rec_scores : []
    const blocks = []

    for (let lineIndex = 0; lineIndex < Math.min(texts.length, polygons.length); lineIndex += 1) {
      const polygon = polygons[lineIndex]
      const quad = normalizeQuad(polygon)

      blocks.push({
        key: `${pageIndex + 1}:${lineIndex}:${blocks.length}`,
        label: 'text',
        content: toContent(texts[lineIndex]),
        bbox: quad ? quadToBbox(quad) : null,
        quad,
        order: lineIndex,
        raw: {
          text: texts[lineIndex],
          poly: polygon,
          score: scores[lineIndex] ?? null,
        },
      })
    }

    return {
      pageNumber: pageIndex + 1,
      width: toPositiveNumber(pageSource.width),
      height: toPositiveNumber(pageSource.height),
      blocks,
      raw: pageSource,
    }
  })

  return { pages, mode, raw: parsed.value, error: null }
}

function extractContentList(parsed) {
  if (Array.isArray(parsed)) return parsed
  if (parsed && typeof parsed === 'object') {
    if (Array.isArray(parsed.content_list)) return parsed.content_list
    if (Array.isArray(parsed.contentList)) return parsed.contentList
    if (Array.isArray(parsed.items)) return parsed.items
  }
  return null
}

function isValidPageIndex(value) {
  return Number.isInteger(value) && value >= 0
}

function joinTextParts(...groups) {
  const values = []
  for (const group of groups) {
    if (Array.isArray(group)) values.push(...group)
    else if (group != null) values.push(group)
  }
  return values
    .map((value) => toContent(value))
    .filter((value) => value !== '')
    .join('\n\n')
}

/**
 * MinerU 块内容适配，尽量保留原始内容：
 * - table：caption 在前、table_body 居中、footnote 在后；
 * - list：list_items；
 * - image/chart：caption、content、footnote 都保留。
 * 绝不把 img_path 拼成伪造图片 URL。
 */
function mineruBlockContent(item) {
  if (!item || typeof item !== 'object') return ''
  const type = toContent(item.type).toLowerCase()

  if (type === 'table') {
    const body = toContent(item.table_body) || toContent(item.text)
    return joinTextParts(item.table_caption, body, item.table_footnote)
  }

  if (type === 'list') {
    return joinTextParts(item.list_items) || toContent(item.text)
  }

  if (type === 'image' || type === 'chart') {
    const captions = type === 'image' ? item.image_caption : item.chart_caption
    const footnotes = type === 'image' ? item.image_footnote : item.chart_footnote
    return joinTextParts(captions, item.content, footnotes) || toContent(item.text)
  }

  return toContent(item.text)
}

function normalizeMineru(input) {
  const parsed = parseInput(input)
  if (parsed.error) return { pages: [], mode: 'legacy', raw: null, error: parsed.error }

  const items = extractContentList(parsed.value)
  if (!items) {
    return { pages: [], mode: 'legacy', raw: parsed.value, error: '缺少 content_list' }
  }

  // 只有所有条目都有合法 page_idx 才进入块视图；混合缺失时整篇 legacy，
  // 避免按页分组时把缺页码的块静默丢弃。
  const hasAllPageIdx = items.length > 0 && items.every(
    (item) => item && typeof item === 'object' && isValidPageIndex(item.page_idx),
  )
  if (!hasAllPageIdx) {
    return { pages: [], mode: 'legacy', raw: parsed.value, error: null }
  }

  const groups = new Map()
  items.forEach((item, itemIndex) => {
    if (!item || typeof item !== 'object' || !isValidPageIndex(item.page_idx)) return
    if (!groups.has(item.page_idx)) groups.set(item.page_idx, [])
    groups.get(item.page_idx).push({ item, itemIndex })
  })

  const maxPageIndex = Math.max(...groups.keys())
  const pages = []
  for (let pageIndex = 0; pageIndex <= maxPageIndex; pageIndex += 1) {
    const group = groups.get(pageIndex) || []
    const blocks = group.map(({ item, itemIndex }, blockIndex) => ({
      key: `${pageIndex + 1}:${itemIndex}:${blockIndex}`,
      label: toContent(item.type) || 'text',
      content: mineruBlockContent(item),
      bbox: normalizeBbox(item.bbox),
      quad: null,
      order:
        typeof item.order === 'number' && Number.isFinite(item.order) ? item.order : blockIndex,
      raw: item,
    }))

    pages.push({
      pageNumber: pageIndex + 1,
      coordinateSpace: MINERU_COORDINATE_SPACE,
      width: null,
      height: null,
      blocks,
      raw: {
        page_idx: pageIndex,
        items: group.map(({ item }) => item),
      },
    })
  }

  return { pages, mode: 'blocks', raw: parsed.value, error: null }
}

/**
 * 把三引擎结果统一成 { pages, mode, raw, error }。
 * pages 使用 1 基 pageNumber；任何异常输入都返回 pages=[] 与 error，不抛异常。
 */
export function normalizeOcrResult(options = {}) {
  const { engine, resultJson, ppocrData } = options || {}
  const engineKey = typeof engine === 'string' ? engine.trim().toLowerCase() : ''

  if (engineKey === 'ppocrv6') return normalizeLines(ppocrData)
  if (engineKey === 'mineru') return normalizeMineru(resultJson)
  if (VL_ENGINES.has(engineKey)) return normalizeVl(resultJson)
  if (ppocrData != null) return normalizeLines(ppocrData)

  const parsed = parseInput(resultJson)
  return {
    pages: [],
    mode: defaultMode(engineKey),
    raw: parsed.value,
    error: parsed.error || `不支持的引擎: ${engine || '未指定'}`,
  }
}
