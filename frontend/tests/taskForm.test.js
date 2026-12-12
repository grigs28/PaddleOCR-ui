import assert from 'node:assert/strict'
import test from 'node:test'

import { appendTaskOptions } from '../src/utils/taskForm.js'

const legacyOptions = {
  outputFormats: ['markdown', 'json'],
  mergePdf: true,
  highPrecision: false,
  engine: 'vl16',
}

test('forceOcr=true 时 force_ocr 提交 true', () => {
  const formData = new FormData()

  appendTaskOptions(formData, { ...legacyOptions, forceOcr: true })

  assert.equal(formData.get('force_ocr'), 'true')
})

test('forceOcr=false 时 force_ocr 提交 false，旧字段保持原样', () => {
  const formData = new FormData()

  appendTaskOptions(formData, { ...legacyOptions, forceOcr: false })

  assert.equal(formData.get('force_ocr'), 'false')
  assert.equal(formData.get('output_formats'), JSON.stringify(['markdown', 'json']))
  assert.equal(formData.get('merge_pdf'), 'true')
  assert.equal(formData.get('high_precision'), 'false')
  assert.equal(formData.get('engine'), 'vl16')
})

test('未传 forceOcr 时默认提交 false', () => {
  const formData = new FormData()

  appendTaskOptions(formData, legacyOptions)

  assert.equal(formData.get('force_ocr'), 'false')
})
