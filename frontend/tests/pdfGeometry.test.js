import assert from 'node:assert/strict'
import test from 'node:test'

import { bboxToPercentRect, quadToBbox } from '../src/utils/pdfGeometry.js'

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
