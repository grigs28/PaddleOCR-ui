import assert from 'node:assert/strict'
import test from 'node:test'

import { JSDOM } from 'jsdom'

import { normalizeOcrResult } from '../src/utils/ocrResult.js'
import { isChunkedMarkdownResult } from '../src/utils/markdownChunks.js'
import {
  clampPageNumber,
  createLegacyJsonCache,
  findPageByNumber,
  formatResultJson,
  pageCountOf,
  prefixBlockKeys,
  projectJsonForDisplay,
  selectPageRaw,
} from '../src/utils/resultView.js'
import { sanitizeHtml } from '../src/utils/sanitizeHtml.js'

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

test('MinerU：部分块缺 page_idx 时整篇 legacy，不静默丢块且保留 raw', () => {
  const mixed = [
    { type: 'text', text: '有页码', page_idx: 0, bbox: [0, 0, 500, 100] },
    { type: 'text', text: '缺页码', bbox: [0, 100, 500, 200] },
    { type: 'text', text: '非法页码', page_idx: '1', bbox: [0, 200, 500, 300] },
  ]

  const result = normalizeOcrResult({ engine: 'mineru', resultJson: mixed })

  assert.equal(result.mode, 'legacy')
  assert.equal(result.error, null)
  assert.deepEqual(result.pages, [])
  assert.equal(result.raw, mixed)

  // 数组中的非对象项同样不能让其他块进入 blocks，否则会静默丢块
  const withNull = [...mixed, null]
  const nullResult = normalizeOcrResult({ engine: 'mineru', resultJson: withNull })
  assert.equal(nullResult.mode, 'legacy')
  assert.deepEqual(nullResult.pages, [])
  assert.equal(nullResult.raw, withNull)

  // 空数组也保持 legacy，而非生成 0 页 blocks
  const emptyResult = normalizeOcrResult({ engine: 'mineru', resultJson: [] })
  assert.equal(emptyResult.mode, 'legacy')
  assert.deepEqual(emptyResult.pages, [])
})

test('MinerU：每页标记 mineru-1000 坐标空间，跳页/空页仍保留', () => {
  const result = normalizeOcrResult({
    engine: 'mineru',
    resultJson: [
      { type: 'text', text: '第一页', page_idx: 0, bbox: [0, 0, 1000, 1000] },
      { type: 'page_number', text: '3', page_idx: 2, bbox: [900, 990, 1000, 1000] },
    ],
  })

  assert.equal(result.mode, 'blocks')
  assert.deepEqual(result.pages.map((page) => page.pageNumber), [1, 2, 3])
  for (const page of result.pages) {
    assert.equal(page.coordinateSpace, 'mineru-1000')
    assert.equal(page.width, null)
    assert.equal(page.height, null)
  }
  assert.equal(result.pages[1].blocks.length, 0)
  assert.equal(result.pages[2].blocks[0].label, 'page_number')
  assert.deepEqual(result.pages[2].blocks[0].bbox, [900, 990, 1000, 1000])
})

test('MinerU：内容适配保留 table_body/list_items，图片图表用内容或 caption 且不伪造路径', () => {
  const tableBody = '<table><tr><td>单元格</td></tr></table>'
  const result = normalizeOcrResult({
    engine: 'mineru',
    resultJson: [
      { type: 'text', text: '正文', page_idx: 0, bbox: [0, 0, 500, 100] },
      { type: 'header', text: '页眉', page_idx: 0, bbox: [0, 0, 200, 20] },
      { type: 'footer', text: '页脚', page_idx: 0, bbox: [100, 900, 900, 940] },
      { type: 'page_number', text: '12', page_idx: 0, bbox: [900, 950, 1000, 1000] },
      {
        type: 'list',
        sub_type: 'text',
        list_items: ['第一项', '第二项'],
        page_idx: 0,
        bbox: [10, 100, 500, 300],
      },
      {
        type: 'table',
        table_body: tableBody,
        table_caption: ['表 1'],
        table_footnote: ['注：表注'],
        img_path: 'images/table.jpg',
        page_idx: 0,
        bbox: [10, 300, 500, 500],
      },
      {
        type: 'equation',
        text: '$$x = 1$$',
        text_format: 'latex',
        page_idx: 0,
        bbox: [10, 500, 500, 540],
      },
      {
        type: 'image',
        img_path: 'images/described.jpg',
        content: '图片描述',
        image_caption: ['图 2'],
        page_idx: 0,
        bbox: [10, 540, 500, 700],
      },
      {
        type: 'image',
        img_path: 'images/captioned.jpg',
        content: '',
        image_caption: ['仅有图注'],
        page_idx: 0,
        bbox: [10, 700, 500, 800],
      },
      {
        type: 'chart',
        img_path: 'images/chart.jpg',
        content: '| 阶段 | 数值 |\n| --- | --- |\n| 改造后 | 低 |',
        chart_caption: ['图 1 节能方法'],
        page_idx: 0,
        bbox: [10, 800, 500, 1000],
      },
    ],
  })

  const blocks = result.pages[0].blocks
  const byLabel = (label) => blocks.filter((block) => block.label === label)
  assert.equal(byLabel('text')[0].content, '正文')
  assert.equal(byLabel('header')[0].content, '页眉')
  assert.equal(byLabel('footer')[0].content, '页脚')
  assert.equal(byLabel('page_number')[0].content, '12')
  assert.equal(byLabel('list')[0].content, '第一项\n\n第二项')
  assert.equal(blocks.find((block) => block.label === 'table').raw.img_path, 'images/table.jpg')
  assert.equal(byLabel('equation')[0].content, '$$x = 1$$')

  // 表格：caption 在前、table_body 居中、footnote 在后，三者都不丢失
  const tableContent = byLabel('table')[0].content
  assert.equal(tableContent.includes(tableBody), true)
  assert.equal(tableContent.startsWith('表 1'), true)
  assert.ok(tableContent.indexOf('表 1') < tableContent.indexOf('<table>'))
  assert.ok(tableContent.indexOf('<table>') < tableContent.indexOf('注：表注'))

  // 图片/图表：content 存在时也不丢 caption
  const [described, captioned] = byLabel('image')
  assert.equal(described.content, '图 2\n\n图片描述')
  assert.equal(captioned.content, '仅有图注')
  assert.equal(byLabel('chart')[0].content.startsWith('图 1 节能方法'), true)
  assert.equal(byLabel('chart')[0].content.includes('| 改造后 | 低 |'), true)

  // 内容适配不把 img_path 伪造成图片 URL
  for (const block of blocks) {
    assert.equal(String(block.content).includes('images/'), false)
    assert.equal(String(block.content).includes('img_path'), false)
  }
})

test('MinerU：无 bbox 的块保留内容但不生成坐标；大结果仍为 blocks，不进入 legacy 分块', () => {
  const largeItems = Array.from({ length: 5000 }, (_, index) => ({
    type: 'text',
    text: `第 ${index} 块内容`,
    page_idx: index % 3,
    bbox: index % 10 === 0 ? null : [0, 0, 1000, 1000],
  }))
  largeItems.push({ type: 'text', text: '缺少坐标', page_idx: 0 })

  const result = normalizeOcrResult({ engine: 'mineru', resultJson: largeItems })

  assert.equal(result.mode, 'blocks')
  assert.ok(JSON.stringify(largeItems).length > 200_000)
  assert.equal(result.pages[0].blocks.some((block) => block.bbox === null), true)
  assert.equal(
    isChunkedMarkdownResult(JSON.stringify(largeItems), {
      viewMode: 'md',
      mode: result.mode,
    }),
    false,
  )
})

test('MinerU：任务前缀保留 coordinateSpace，跨任务块 key 不串', () => {
  const result = normalizeOcrResult({
    engine: 'mineru',
    resultJson: [{ type: 'text', text: '块', page_idx: 0, bbox: [0, 0, 1000, 1000] }],
  })
  const first = prefixBlockKeys(result.pages, 11)
  const second = prefixBlockKeys(result.pages, 22)

  assert.equal(first[0].coordinateSpace, 'mineru-1000')
  assert.equal(second[0].coordinateSpace, 'mineru-1000')
  assert.equal(first[0].blocks[0].key, '11:1:0:0')
  assert.equal(second[0].blocks[0].key, '22:1:0:0')
  assert.notEqual(first[0].blocks[0].key, second[0].blocks[0].key)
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

test('VL/PP/MinerU 当前页 raw 与页码一致，legacy 不伪造页 raw', () => {
  const vl = normalizeOcrResult({ engine: 'vl16', resultJson: vlSample })
  const vlPage2 = selectPageRaw(vl.pages, 2)
  assert.equal(vlPage2.pageNumber, 2)
  assert.equal(vlPage2.raw, vlSample.result.layoutParsingResults[1].prunedResult)
  const vlJson = formatResultJson({ raw: vl.raw, pages: vl.pages, currentPage: 2 })
  assert.equal(vlJson.mode, 'page')
  assert.equal(vlJson.pageNumber, 2)
  assert.match(vlJson.text, /"parsing_res_list": \[\]/)
  assert.doesNotMatch(vlJson.text, /第一段/)

  const pp = normalizeOcrResult({ engine: 'ppocrv6', ppocrData: ppSample })
  const ppPage1 = selectPageRaw(pp.pages, 1)
  const ppPage2 = selectPageRaw(pp.pages, 2)
  assert.equal(ppPage1.raw, ppSample[0])
  assert.equal(ppPage2.raw, ppSample[1])
  assert.equal(formatResultJson({ pages: pp.pages, currentPage: 1 }).text.includes('甲方'), true)
  assert.equal(formatResultJson({ pages: pp.pages, currentPage: 2 }).text.includes('甲方'), false)

  const mineruRaw = [
    { type: 'text', text: '第一页内容', page_idx: 0, bbox: [10, 20, 110, 40] },
    { type: 'title', text: '第三页标题', page_idx: 2, bbox: [5, 5, 60, 25] },
  ]
  const mineru = normalizeOcrResult({ engine: 'mineru', resultJson: mineruRaw })
  const mineruPage3 = selectPageRaw(mineru.pages, 3)
  assert.equal(mineruPage3.raw.page_idx, 2)
  assert.match(formatResultJson({ pages: mineru.pages, currentPage: 3 }).text, /第三页标题/)
  assert.doesNotMatch(formatResultJson({ pages: mineru.pages, currentPage: 1 }).text, /第三页标题/)

  const legacy = normalizeOcrResult({
    engine: 'mineru',
    resultJson: [{ type: 'text', text: '没有页码' }],
  })
  assert.equal(legacy.mode, 'legacy')
  assert.deepEqual(legacy.pages, [])
  assert.equal(selectPageRaw(legacy.pages, 1), null)
  const legacyJson = formatResultJson({
    raw: [{ type: 'text', text: '没有页码' }],
    pages: legacy.pages,
    currentPage: 1,
  })
  assert.equal(legacyJson.mode, 'legacy')
  assert.match(legacyJson.text, /没有页码/)
})

test('300 页样本只按页下标格式化当前页，不整篇字符串化', () => {
  const pages = Array.from({ length: 300 }, (_, index) => ({
    pageNumber: index + 1,
    width: 100,
    height: 100,
    blocks: [],
    raw: {
      pageNumber: index + 1,
      marker: `MARKER_${String(index + 1).padStart(4, '0')}`,
    },
  }))

  const current = formatResultJson({ raw: { pages }, pages, currentPage: 150 })
  assert.equal(current.mode, 'page')
  assert.equal(current.pageNumber, 150)
  assert.match(current.text, /MARKER_0150/)
  assert.doesNotMatch(current.text, /MARKER_0001/)
  assert.doesNotMatch(current.text, /MARKER_0300/)
  // 整篇 300 页缩进字符串化会远大于单页输出
  assert.ok(current.text.length < 1000, `输出应只包含当前页，实际 ${current.text.length} 字符`)

  const clampedLow = formatResultJson({ pages, currentPage: 0 })
  const clampedHigh = formatResultJson({ pages, currentPage: 999 })
  assert.equal(clampedLow.pageNumber, 1)
  assert.equal(clampedHigh.pageNumber, 300)

  const legacy = formatResultJson({
    raw: 'x'.repeat(200_050),
    pages: [],
    currentPage: 1,
  })
  assert.equal(legacy.mode, 'legacy')
  assert.equal(legacy.truncated, true)
  assert.equal(legacy.text.length, 200_000)
})

test('clampPageNumber 安全钳制非法和越界页码', () => {
  assert.equal(clampPageNumber(0, 5), 1)
  assert.equal(clampPageNumber(3, 5), 3)
  assert.equal(clampPageNumber(9, 5), 5)
  assert.equal(clampPageNumber(2.9, 5), 2)
  assert.equal(clampPageNumber('3', 5), 1)
  assert.equal(clampPageNumber(NaN, 5), 1)
  assert.equal(clampPageNumber(4, 0), 4)
  assert.equal(clampPageNumber(4, null), 4)
})

test('prefixBlockKeys 让不同任务的同名块 key 唯一且不修改入参', () => {
  const pages = [
    {
      pageNumber: 1,
      width: 100,
      height: 100,
      raw: {},
      blocks: [{ key: '1:0:0', content: '块' }],
    },
  ]
  const snapshot = JSON.stringify(pages)
  const first = prefixBlockKeys(pages, 11)
  const second = prefixBlockKeys(pages, 22)

  assert.equal(first[0].blocks[0].key, '11:1:0:0')
  assert.equal(second[0].blocks[0].key, '22:1:0:0')
  assert.notEqual(first[0].blocks[0].key, second[0].blocks[0].key)
  assert.equal(JSON.stringify(pages), snapshot)
})

test('sanitizeHtml 移除脚本/事件/javascript URI，保留表格与 data 属性', () => {
  const { window } = new JSDOM('<!doctype html><html><body></body></html>')
  const dirty = [
    '<script>alert(1)</script>',
    '<img src="x" onerror="alert(2)">',
    '<a id="js" href="javascript:alert(3)" onclick="alert(4)">js</a>',
    '<a id="proto" href="//evil.example/x">proto</a>',
    '<img id="data" src="data:text/html;base64,AAAA">',
    '<img id="png" src="data:image/png;base64,AAAA">',
    '<a id="datalink" href="data:image/png;base64,AAAA">data link</a>',
    '<a id="backslash" href="\\backslash.example/x">反斜杠</a>',
    '<a id="backslash2" href="\\/\\/backslash2.example/x">反斜杠2</a>',
    '<a id="relative" href="/api/v1/files/1/download">相对</a>',
    '<a id="external" href="https://example.com/doc">外链</a>',
    '<a id="mail" href="mailto:a@example.com">邮件</a>',
    '<table data-page="2" data-block-key="2:7:0"><tbody><tr><td>单元格</td></tr></tbody></table>',
  ].join('')

  const clean = sanitizeHtml(dirty, window)

  assert.doesNotMatch(clean, /<script/i)
  assert.doesNotMatch(clean, /onerror|onclick/i)
  assert.doesNotMatch(clean, /javascript:/i)
  assert.doesNotMatch(clean, /data:text\/html/i)
  assert.doesNotMatch(clean, /href="\/\/evil\.example/i)
  assert.doesNotMatch(clean, /href="data:image/i)
  assert.doesNotMatch(clean, /href="[^"]*backslash/i)
  assert.match(clean, /<img[^>]*src="data:image\/png;base64,AAAA"/)
  assert.match(clean, /<table[^>]*data-page="2"[^>]*data-block-key="2:7:0"/)
  assert.match(clean, /<td>单元格<\/td>/)
  assert.match(clean, /href="\/api\/v1\/files\/1\/download"/)
  assert.match(clean, /href="https:\/\/example\.com\/doc"/)
  assert.match(clean, /href="mailto:a@example\.com"/)
  window.close()
})

test('sanitizeHtml 在无 DOM 时返回空串而不是未消毒内容', () => {
  assert.equal(sanitizeHtml('<script>alert(1)</script>', null), '')
})

test('legacy JSON 缓存只格式化一次，currentPage 变化不重复 stringify', () => {
  let markerReads = 0
  const raw = [{
    type: 'text',
    text: '缓存内容',
    get marker() {
      markerReads += 1
      return 'MARKER'
    },
  }]
  const cache = createLegacyJsonCache(1_000_000)

  const first = cache.format(raw)
  const second = cache.format(raw)

  assert.equal(markerReads, 1)
  assert.equal(first, second)
  assert.match(first.text, /缓存内容/)
  assert.match(first.text, /MARKER/)

  const fresh = cache.format([{ type: 'text', text: '新内容' }])
  assert.notEqual(fresh, first)
  assert.match(fresh.text, /新内容/)
})

test('JSON 投影省略超长图片/base64 字段，保留文本坐标与结构', () => {
  const longA = 'A'.repeat(12_001)
  const longB = 'B'.repeat(12_001)
  const longC = 'C'.repeat(12_001)
  const longD = 'D'.repeat(12_001)
  const raw = {
    pageNumber: 1,
    text: '正常文本',
    bbox: [1, 2, 3, 4],
    image: longA,
    nested: { base64: longB, label: '嵌套文本' },
    records: [{ png: longC, text: '行文本' }],
    textLong: longD,
    dataUri: `data:image/png;base64,${'E'.repeat(12_001)}`,
  }
  const pages = [{ pageNumber: 1, blocks: [], raw }]

  const result = formatResultJson({ pages, currentPage: 1 })

  assert.equal(result.mode, 'page')
  assert.match(result.text, /正常文本/)
  assert.match(result.text, /1,2,3,4|\[\n\s+1,/)
  assert.match(result.text, /嵌套文本/)
  assert.match(result.text, /行文本/)
  assert.match(result.text, /已省略超长图片\/Base64字段/)
  assert.match(result.text, /12001 字符/)
  assert.doesNotMatch(result.text, /AAAAAAA/)
  assert.doesNotMatch(result.text, /BBBBBBB/)
  assert.doesNotMatch(result.text, /CCCCCCC/)
  // 非图片字段的大文本不投影
  assert.match(result.text, /DDDDDDD/)
  // 投影不修改原始数据，下载仍可拿到完整 JSON
  assert.equal(raw.image.length, 12_001)
  assert.equal(raw.nested.base64.length, 12_001)

  const projected = projectJsonForDisplay(raw)
  assert.equal(projected.image.includes('已省略'), true)
  assert.equal(projected.text, '正常文本')
  assert.deepEqual(projected.bbox, [1, 2, 3, 4])
})

test('按 pageNumber 找页而不是数组下标，跳页/缺页不串页', () => {
  const pages = [
    { pageNumber: 1, blocks: [], raw: { marker: 'P1' } },
    { pageNumber: 3, blocks: [], raw: { marker: 'P3' } },
    { pageNumber: 5, blocks: [], raw: { marker: 'P5' } },
  ]

  assert.equal(pageCountOf(pages), 5)
  assert.equal(findPageByNumber(pages, 1).pageNumber, 1)
  assert.equal(findPageByNumber(pages, 3).pageNumber, 3)
  assert.equal(findPageByNumber(pages, 5).pageNumber, 5)
  assert.equal(findPageByNumber(pages, 2), null)
  assert.equal(findPageByNumber(pages, 4), null)

  const page3 = formatResultJson({ pages, currentPage: 3 })
  assert.equal(page3.pageNumber, 3)
  assert.match(page3.text, /P3/)
  assert.doesNotMatch(page3.text, /P5/)

  // 缺页时不得回退到相邻数组元素（旧下标逻辑会取到第 5 页）
  const gap = formatResultJson({ pages, currentPage: 4 })
  assert.equal(gap.mode, 'empty')
  assert.equal(gap.text, '')
})
