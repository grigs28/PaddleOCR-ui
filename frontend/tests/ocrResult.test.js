import assert from 'node:assert/strict'
import test from 'node:test'

import { normalizeOcrResult } from '../src/utils/ocrResult.js'

const vlSample = {
  result: {
    layoutParsingResults: [
      {
        prunedResult: {
          width: 1000,
          height: 800,
          parsing_res_list: [
            {
              block_id: 7,
              block_label: 'text',
              block_content: '第一段',
              block_bbox: [10, 20, 110, 60],
              block_order: 1,
            },
            {
              block_id: 8,
              block_label: 'table',
              block_content: '表格内容',
              block_bbox: [20, 100, 220, 200],
              block_order: 2,
              block_polygon_points: [[20, 100], [220, 100], [220, 200], [20, 200]],
            },
          ],
        },
      },
      {
        prunedResult: { width: 1000, height: 800, parsing_res_list: [] },
      },
    ],
  },
}

const ppSample = [
  {
    width: 200,
    height: 100,
    rec_texts: ['甲方', '乙方'],
    dt_polys: [
      [[10, 10], [50, 10], [50, 30], [10, 30]],
      [[20, 40], [80, 40], [80, 60], [20, 60]],
    ],
    rec_scores: [0.98, 0.91],
  },
  { width: 200, height: 100, rec_texts: [], dt_polys: [], rec_scores: [] },
]

test('VL：保留空页并映射 parsing_res_list 字段', () => {
  const result = normalizeOcrResult({ engine: 'vl16', resultJson: vlSample })

  assert.equal(result.mode, 'blocks')
  assert.equal(result.error, null)
  assert.equal(result.pages.length, 2)
  assert.equal(result.pages[0].pageNumber, 1)
  assert.equal(result.pages[1].pageNumber, 2)
  assert.equal(result.pages[1].blocks.length, 0)
  assert.equal(result.pages[0].width, 1000)
  assert.equal(result.pages[0].height, 800)

  const [first, second] = result.pages[0].blocks
  assert.equal(first.key, '1:7:0')
  assert.equal(first.label, 'text')
  assert.equal(first.content, '第一段')
  assert.deepEqual(first.bbox, [10, 20, 110, 60])
  assert.equal(first.order, 1)
  assert.equal(first.raw, vlSample.result.layoutParsingResults[0].prunedResult.parsing_res_list[0])

  assert.equal(second.key, '1:8:1')
  assert.equal(second.label, 'table')
  assert.equal(second.content, '表格内容')
  assert.deepEqual(second.quad, [[20, 100], [220, 100], [220, 200], [20, 200]])
})

test('VL：接受 JSON 字符串，且每页 raw 可供当前页 JSON 显示', () => {
  const result = normalizeOcrResult({ engine: 'vl18', resultJson: JSON.stringify(vlSample) })

  assert.equal(result.pages.length, 2)
  for (const page of result.pages) {
    assert.ok(page.raw)
    assert.doesNotThrow(() => JSON.stringify(page.raw))
  }
})

test('VL：缺页宽高不抛异常，无法可靠定位的块 bbox/quad 为 null', () => {
  const result = normalizeOcrResult({
    engine: 'vl16',
    resultJson: {
      layoutParsingResults: [
        {
          prunedResult: {
            parsing_res_list: [
              { block_id: 'a', block_label: 'text', block_content: '无坐标' },
              { block_id: 'b', block_label: 'text', block_content: '坏坐标', block_bbox: [0, 0, 'x', 10] },
            ],
          },
        },
      ],
    },
  })

  assert.equal(result.pages.length, 1)
  assert.equal(result.pages[0].width, null)
  assert.equal(result.pages[0].height, null)
  assert.equal(result.pages[0].blocks[0].bbox, null)
  assert.equal(result.pages[0].blocks[0].quad, null)
  assert.equal(result.pages[0].blocks[1].bbox, null)
})

test('PP-OCRv6：pageIndex + lineIndex 生成 key，四点框转 bbox，保留空页', () => {
  const result = normalizeOcrResult({ engine: 'ppocrv6', ppocrData: ppSample })

  assert.equal(result.mode, 'lines')
  assert.equal(result.error, null)
  assert.equal(result.pages.length, 2)
  assert.equal(result.pages[1].pageNumber, 2)
  assert.equal(result.pages[1].blocks.length, 0)

  const [first, second] = result.pages[0].blocks
  assert.equal(first.key, '1:0:0')
  assert.equal(second.key, '1:1:1')
  assert.equal(first.content, '甲方')
  assert.equal(first.label, 'text')
  assert.deepEqual(first.bbox, [10, 10, 50, 30])
  assert.deepEqual(first.quad, [[10, 10], [50, 10], [50, 30], [10, 30]])
  assert.equal(second.content, '乙方')
  assert.deepEqual(second.bbox, [20, 40, 80, 60])
  assert.doesNotThrow(() => JSON.stringify(result.pages[0].raw))
})

test('MinerU：按 page_idx 分组，覆盖跳页、空页、text 内容和 bbox', () => {
  const result = normalizeOcrResult({
    engine: 'mineru',
    resultJson: [
      { type: 'text', text: '第一页内容', page_idx: 0, bbox: [10, 20, 110, 40] },
      { type: 'title', text: '第三页标题', page_idx: 2, bbox: [5, 5, 60, 25] },
    ],
  })

  assert.equal(result.mode, 'blocks')
  assert.equal(result.error, null)
  assert.deepEqual(result.pages.map((page) => page.pageNumber), [1, 2, 3])
  assert.equal(result.pages[1].blocks.length, 0)
  assert.equal(result.pages[0].width, null)
  assert.equal(result.pages[0].height, null)

  const first = result.pages[0].blocks[0]
  assert.equal(first.key, '1:0:0')
  assert.equal(first.label, 'text')
  assert.equal(first.content, '第一页内容')
  assert.deepEqual(first.bbox, [10, 20, 110, 40])
  assert.equal(first.quad, null)

  const third = result.pages[2].blocks[0]
  assert.equal(third.label, 'title')
  assert.equal(third.content, '第三页标题')
  assert.deepEqual(third.bbox, [5, 5, 60, 25])
})

test('MinerU：缺少 page_idx 时返回 legacy 模式', () => {
  const result = normalizeOcrResult({
    engine: 'mineru',
    resultJson: [{ type: 'text', text: '没有页码' }],
  })

  assert.equal(result.mode, 'legacy')
  assert.equal(result.error, null)
  assert.deepEqual(result.pages, [])
})

test('非法 JSON、null 和其他非法输入不抛异常', () => {
  for (const input of [null, '', '{not json}', 42]) {
    const result = normalizeOcrResult({ engine: 'vl16', resultJson: input })
    assert.deepEqual(result.pages, [])
    assert.ok(result.error)
  }

  assert.doesNotThrow(() => normalizeOcrResult())
})

test('顶层参数为 null 时不抛异常并返回空结果', () => {
  let result
  assert.doesNotThrow(() => {
    result = normalizeOcrResult(null)
  })
  assert.deepEqual(result.pages, [])
  assert.ok(result.error)
  assert.equal(typeof result.mode, 'string')
})

test('规范化不修改原始对象', () => {
  const snapshot = JSON.stringify(vlSample)
  normalizeOcrResult({ engine: 'vl16', resultJson: vlSample })
  assert.equal(JSON.stringify(vlSample), snapshot)
})
