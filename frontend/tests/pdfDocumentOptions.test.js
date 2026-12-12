import assert from 'node:assert/strict'
import test from 'node:test'

import {
  createPdfDocumentOptions,
  DEFAULT_PDFJS_ASSET_BASE,
} from '../src/utils/pdfDocumentOptions.js'

test('PDF 加载参数保留 cmap、字体、wasm 并开启按需加载', () => {
  const options = createPdfDocumentOptions({
    url: '/api/v1/files/7/preview',
    assetBase: '/pdfjs/',
  })

  assert.deepEqual(options, {
    url: '/api/v1/files/7/preview',
    cMapUrl: '/pdfjs/cmaps/',
    cMapPacked: true,
    standardFontDataUrl: '/pdfjs/standard_fonts/',
    wasmUrl: '/pdfjs/wasm/',
    disableAutoFetch: true,
    disableStream: true,
  })
})

test('assetBase 缺尾斜杠时自动补齐，不产生双斜杠', () => {
  const options = createPdfDocumentOptions({ url: '/preview', assetBase: '/pdfjs' })
  assert.equal(options.cMapUrl, '/pdfjs/cmaps/')
  assert.equal(options.standardFontDataUrl, '/pdfjs/standard_fonts/')
  assert.equal(options.wasmUrl, '/pdfjs/wasm/')
})

test('未提供 assetBase 时回退默认 PDF.js 资源目录', () => {
  const options = createPdfDocumentOptions({ url: '/preview' })
  assert.equal(options.cMapUrl, `${DEFAULT_PDFJS_ASSET_BASE}cmaps/`)
  assert.equal(options.standardFontDataUrl, `${DEFAULT_PDFJS_ASSET_BASE}standard_fonts/`)
  assert.equal(options.wasmUrl, `${DEFAULT_PDFJS_ASSET_BASE}wasm/`)
  assert.equal(options.cMapPacked, true)
  assert.equal(options.disableAutoFetch, true)
  assert.equal(options.disableStream, true)
})
