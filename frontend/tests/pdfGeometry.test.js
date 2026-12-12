import assert from 'node:assert/strict'
import test from 'node:test'

import {
  activeOverlayKey,
  bboxToPercentRect,
  canvasRenderScale,
  clampZoomScale,
  isRenderablePageSize,
  MAX_CANVAS_PIXELS,
  MAX_PAGE_DIMENSION,
  pageOverlayBlocks,
  quadToBbox,
  scaledPageSize,
} from '../src/utils/pdfGeometry.js'

test('bboxToPercentRect 按 200×400 页转换为百分比', () => {
  assert.deepEqual(bboxToPercentRect([20, 40, 60, 140], 200, 400), {
    left: 10,
    top: 10,
    width: 20,
    height: 25,
  })
})

test('bboxToPercentRect 对零尺寸、越界、非有限值和空 bbox 返回 null', () => {
  assert.equal(bboxToPercentRect([20, 40, 60, 140], 0, 400), null)
  assert.equal(bboxToPercentRect([20, 40, 60, 140], 200, 0), null)
  assert.equal(bboxToPercentRect([20, 40, 20, 140], 200, 400), null)
  assert.equal(bboxToPercentRect([20, 40, 60, 40], 200, 400), null)
  assert.equal(bboxToPercentRect([20, 40, NaN, 140], 200, 400), null)
  assert.equal(bboxToPercentRect([20, 40, Infinity, 140], 200, 400), null)
  assert.equal(bboxToPercentRect([20, 40, 260, 140], 200, 400), null)
  assert.equal(bboxToPercentRect([-1, 40, 60, 140], 200, 400), null)
  assert.equal(bboxToPercentRect([], 200, 400), null)
  assert.equal(bboxToPercentRect(null, 200, 400), null)
  assert.equal(bboxToPercentRect([20, 40, 60, 140], '200', 400), null)
})

test('quadToBbox 计算四点外接矩形', () => {
  assert.deepEqual(quadToBbox([[20, 40], [60, 40], [60, 140], [20, 140]]), [20, 40, 60, 140])
  assert.deepEqual(quadToBbox([[60, 140], [20, 40], [20, 140], [60, 40]]), [20, 40, 60, 140])
})

test('quadToBbox 对非法点返回 null', () => {
  assert.equal(quadToBbox(null), null)
  assert.equal(quadToBbox([]), null)
  assert.equal(quadToBbox([[0, 0], [NaN, 10], [10, 10]]), null)
  assert.equal(quadToBbox([[0, 0], [10, 'x'], [10, 10]]), null)
  assert.equal(quadToBbox([[0, 0], [10]]), null)
  assert.equal(quadToBbox([[0, 0], [0, 0], [0, 0]]), null)
})

const pageWithBlocks = {
  pageNumber: 1,
  width: 200,
  height: 400,
  blocks: [
    { key: '1:0:0', label: 'text', content: '有坐标', bbox: [20, 40, 60, 140] },
    { key: '1:1:0', label: 'text', content: '无坐标', bbox: null },
    { key: '1:2:0', label: 'text', content: '越界', bbox: [20, 40, 260, 140] },
  ],
}

test('缩放只改变页面显示尺寸，百分比矩形不变', () => {
  assert.deepEqual(scaledPageSize(200, 400, 1), { width: 200, height: 400 })
  assert.deepEqual(scaledPageSize(200, 400, 2.5), { width: 500, height: 1000 })

  const rect = pageOverlayBlocks(pageWithBlocks)[0].rect
  assert.deepEqual(rect, { left: 10, top: 10, width: 20, height: 25 })
  // 百分比矩形只由页内坐标决定，与显示 scale 无关
  assert.deepEqual(pageOverlayBlocks(pageWithBlocks)[0].rect, rect)
})

test('pageOverlayBlocks 只为有效 bbox 创建热点，并支持页尺寸回退', () => {
  const blocks = pageOverlayBlocks(pageWithBlocks)
  assert.deepEqual(blocks.map((block) => block.key), ['1:0:0'])

  // PP-OCRv6 页宽高可能为 null，使用 PDF 实际视口尺寸回退
  const fallback = pageOverlayBlocks({ ...pageWithBlocks, width: null, height: null }, 200, 400)
  assert.deepEqual(fallback[0].rect, { left: 10, top: 10, width: 20, height: 25 })

  // 无回退尺寸时不猜坐标
  assert.deepEqual(pageOverlayBlocks({ ...pageWithBlocks, width: null, height: null }), [])
})

test('切换任务后旧活动块 key 不产生高亮', () => {
  const current = pageOverlayBlocks(pageWithBlocks)
  assert.equal(activeOverlayKey(current, '1:0:0'), '1:0:0')
  // 新任务的 key 集合里没有旧 key，即使 key 字符串格式相同也不匹配
  const nextTask = pageOverlayBlocks({
    pageNumber: 1,
    width: 200,
    height: 400,
    blocks: [{ key: '1:9:0', label: 'text', content: '新任务', bbox: [20, 40, 60, 140] }],
  })
  assert.equal(activeOverlayKey(nextTask, '1:0:0'), null)
  assert.equal(activeOverlayKey(nextTask, null), null)
})

test('clampZoomScale 将 0/负数钳到最小缩放，非法值回落到 1', () => {
  assert.equal(clampZoomScale(0), 0.25)
  assert.equal(clampZoomScale(-2), 0.25)
  assert.equal(clampZoomScale(0.1), 0.25)
  assert.equal(clampZoomScale(10), 4)
  assert.equal(clampZoomScale(1.234), 1.23)
  assert.equal(clampZoomScale(NaN), 1)
  assert.equal(clampZoomScale('2'), 1)
})

test('canvasRenderScale 限制 canvas 总像素并拒绝异常页尺寸', () => {
  assert.equal(canvasRenderScale(595.3, 841.9, 1, 1), 1)

  const maxPixels = 16777216
  const scale = canvasRenderScale(5000, 5000, 1, 4)
  assert.ok(scale < 4)
  assert.ok((5000 * scale) * (5000 * scale) <= maxPixels)

  assert.equal(canvasRenderScale(30000, 100, 1, 1), null)
  assert.equal(canvasRenderScale(100, 30000, 1, 1), null)
  assert.equal(canvasRenderScale(0, 100, 1, 1), null)
  assert.equal(canvasRenderScale(100, 100, 0, 1), null)
  assert.equal(canvasRenderScale(100, 100, 1, 0), null)
  assert.equal(canvasRenderScale(100, 100, NaN, 1), null)
})

test('isRenderablePageSize 在写入 baseSize 前拒绝超大/非法页尺寸', () => {
  assert.equal(isRenderablePageSize(595.3, 841.9), true)
  assert.equal(isRenderablePageSize(MAX_PAGE_DIMENSION, MAX_PAGE_DIMENSION), true)
  assert.equal(isRenderablePageSize(MAX_PAGE_DIMENSION + 1, 100), false)
  assert.equal(isRenderablePageSize(100, MAX_PAGE_DIMENSION + 1), false)
  assert.equal(isRenderablePageSize(0, 100), false)
  assert.equal(isRenderablePageSize(NaN, 100), false)
  assert.equal(isRenderablePageSize(Infinity, 100), false)
})

test('最终显示尺寸与 canvas 边长均不超过 MAX_PAGE_DIMENSION', () => {
  const display = scaledPageSize(20000, 10000, 4)
  assert.ok(display.width <= MAX_PAGE_DIMENSION)
  assert.ok(display.height <= MAX_PAGE_DIMENSION)
  assert.equal(display.width, MAX_PAGE_DIMENSION)
  assert.equal(display.height, 10000)

  const renderScale = canvasRenderScale(20000, 10000, 4, 2)
  assert.ok(20000 * renderScale <= MAX_PAGE_DIMENSION)
  assert.ok(10000 * renderScale <= MAX_PAGE_DIMENSION)

  // 正常尺寸不受新上限影响
  assert.deepEqual(scaledPageSize(595.3, 841.9, 1), { width: 595.3, height: 841.9 })
  assert.equal(canvasRenderScale(595.3, 841.9, 1, 1), 1)
  assert.equal(MAX_CANVAS_PIXELS, 16777216)
})
