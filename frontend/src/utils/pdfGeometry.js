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
