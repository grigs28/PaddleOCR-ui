function isFiniteNumber(value) {
  return typeof value === 'number' && Number.isFinite(value)
}

/**
 * 把 PDF 像素坐标 bbox 转成相对页面的百分比矩形。
 * bbox 为 [xmin, ymin, xmax, ymax]；无效输入返回 null。
 */
export function bboxToPercentRect(bbox, pageWidth, pageHeight) {
  if (!Array.isArray(bbox) || bbox.length < 4) return null
  if (!isFiniteNumber(pageWidth) || !isFiniteNumber(pageHeight)) return null
  if (pageWidth <= 0 || pageHeight <= 0) return null

  const [xmin, ymin, xmax, ymax] = bbox
  if (![xmin, ymin, xmax, ymax].every(isFiniteNumber)) return null
  if (xmax <= xmin || ymax <= ymin) return null
  if (xmin < 0 || ymin < 0 || xmax > pageWidth || ymax > pageHeight) return null

  return {
    left: (xmin / pageWidth) * 100,
    top: (ymin / pageHeight) * 100,
    width: ((xmax - xmin) / pageWidth) * 100,
    height: ((ymax - ymin) / pageHeight) * 100,
  }
}

/**
 * 把四点/多边形框转成外接 bbox [xmin, ymin, xmax, ymax]。
 * 点必须是有限的 [x, y]；无效点或零面积返回 null。
 */
export function quadToBbox(quad) {
  if (!Array.isArray(quad) || quad.length === 0) return null

  let xmin = Infinity
  let ymin = Infinity
  let xmax = -Infinity
  let ymax = -Infinity

  for (const point of quad) {
    if (!Array.isArray(point) || point.length < 2) return null
    const [x, y] = point
    if (!isFiniteNumber(x) || !isFiniteNumber(y)) return null
    if (x < xmin) xmin = x
    if (y < ymin) ymin = y
    if (x > xmax) xmax = x
    if (y > ymax) ymax = y
  }

  if (xmax <= xmin || ymax <= ymin) return null
  return [xmin, ymin, xmax, ymax]
}

/**
 * 页面在给定缩放下的显示尺寸（CSS 像素）。只影响 canvas 尺寸，不影响百分比矩形。
 */
export function scaledPageSize(width, height, scale) {
  if (!isFiniteNumber(width) || !isFiniteNumber(height) || width <= 0 || height <= 0) return null
  if (!isFiniteNumber(scale) || scale <= 0) return null
  return { width: width * scale, height: height * scale }
}

/**
 * 生成当前页的 overlay 热点。只保留 bbox 能可靠换算的块。
 * 页宽高缺失时（如 PP-OCRv6）使用 PDF 实际视口尺寸回退；仍无法定位则不创建热点。
 */
export function pageOverlayBlocks(page, fallbackWidth = null, fallbackHeight = null) {
  if (!page || !Array.isArray(page.blocks)) return []
  const width = isFiniteNumber(page.width) && page.width > 0 ? page.width : fallbackWidth
  const height = isFiniteNumber(page.height) && page.height > 0 ? page.height : fallbackHeight

  const hotspots = []
  for (const block of page.blocks) {
    if (!block || typeof block !== 'object') continue
    const rect = bboxToPercentRect(block.bbox, width, height)
    if (!rect) continue
    hotspots.push({
      key: block.key,
      label: block.label,
      content: block.content,
      rect,
    })
  }
  return hotspots
}

/**
 * 活动块 key 必须存在于当前页热点中；切换任务后残留的旧 key 不会高亮。
 */
export function activeOverlayKey(hotspots, activeBlockKey) {
  if (!activeBlockKey || !Array.isArray(hotspots)) return null
  return hotspots.some((block) => block && block.key === activeBlockKey) ? activeBlockKey : null
}
