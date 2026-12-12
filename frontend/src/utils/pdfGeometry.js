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
 * 最终任一边不超过 maxDimension，避免超大页/缩放绕过内存限制。
 */
export function scaledPageSize(width, height, scale, maxDimension = MAX_PAGE_DIMENSION) {
  if (!isFiniteNumber(width) || !isFiniteNumber(height) || width <= 0 || height <= 0) return null
  if (!isFiniteNumber(scale) || scale <= 0) return null
  if (!isFiniteNumber(maxDimension) || maxDimension <= 0) return null
  const safeScale = Math.min(scale, maxDimension / Math.max(width, height))
  return { width: width * safeScale, height: height * safeScale }
}

export const MINERU_COORDINATE_SPACE = 'mineru-1000'
const MINERU_COORDINATE_SIZE = 1000

/**
 * 生成当前页的 overlay 热点。只保留 bbox 能可靠换算的块。
 * - MinerU content_list 使用 0–1000 归一化坐标，固定以 1000×1000 为分母，
 *   不使用页宽高或 PDF 视口回退。
 * - 其他引擎（VL 像素、PP 四点框）仍按页宽高换算；缺失时用 PDF 实际视口回退，
 *   仍无法定位则不创建热点。
 */
export function pageOverlayBlocks(page, fallbackWidth = null, fallbackHeight = null) {
  if (!page || !Array.isArray(page.blocks)) return []

  let width
  let height
  if (page.coordinateSpace === MINERU_COORDINATE_SPACE) {
    width = MINERU_COORDINATE_SIZE
    height = MINERU_COORDINATE_SIZE
  } else {
    width = isFiniteNumber(page.width) && page.width > 0 ? page.width : fallbackWidth
    height = isFiniteNumber(page.height) && page.height > 0 ? page.height : fallbackHeight
  }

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

const MIN_ZOOM_SCALE = 0.25
const MAX_ZOOM_SCALE = 4
export const MAX_CANVAS_PIXELS = 16_777_216
export const MAX_PAGE_DIMENSION = 20_000

/**
 * 缩放输入钳制：0/负数落到最小缩放，非数字回落到 1，避免输入 0 跳到 100%。
 */
export function clampZoomScale(value) {
  if (!isFiniteNumber(value)) return 1
  const clamped = Math.min(MAX_ZOOM_SCALE, Math.max(MIN_ZOOM_SCALE, value))
  return Math.round(clamped * 100) / 100
}

/**
 * 页面尺寸写入 baseSize/渲染前校验：必须是有限正数且不超过最大边长。
 */
export function isRenderablePageSize(width, height, maxDimension = MAX_PAGE_DIMENSION) {
  if (!isFiniteNumber(width) || !isFiniteNumber(height)) return false
  if (!isFiniteNumber(maxDimension) || maxDimension <= 0) return false
  if (width <= 0 || height <= 0) return false
  return width <= maxDimension && height <= maxDimension
}

/**
 * 计算 PDF 页面渲染到 canvas 的 backing scale。
 * 按页面积、DPR 和最大边长限制 canvas 尺寸；异常页尺寸返回 null，调用方不渲染。
 */
export function canvasRenderScale(pageWidth, pageHeight, displayScale, dpr = 1,
  maxPixels = MAX_CANVAS_PIXELS, maxDimension = MAX_PAGE_DIMENSION) {
  if (!isRenderablePageSize(pageWidth, pageHeight, maxDimension)) return null
  if (!isFiniteNumber(displayScale) || !isFiniteNumber(dpr)) return null
  if (displayScale <= 0 || dpr <= 0) return null
  if (!isFiniteNumber(maxPixels) || maxPixels <= 0) return null

  const wanted = displayScale * dpr
  const maxPixelsScale = Math.sqrt(maxPixels / (pageWidth * pageHeight))
  const maxDimensionScale = maxDimension / Math.max(pageWidth, pageHeight)
  return Math.min(wanted, maxPixelsScale, maxDimensionScale)
}
