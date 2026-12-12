/**
 * 向任务提交表单追加选项字段。
 *
 * 集中维护 `POST /api/v1/tasks` 的选项序列化，保证旧字段
 * （output_formats/merge_pdf/high_precision/engine）格式不变，
 * 并新增默认关闭的 force_ocr。
 */
export function appendTaskOptions(formData, options) {
  formData.append('output_formats', JSON.stringify(options.outputFormats))
  formData.append('merge_pdf', options.mergePdf ? 'true' : 'false')
  formData.append('high_precision', options.highPrecision ? 'true' : 'false')
  formData.append('engine', options.engine)
  formData.append('force_ocr', options.forceOcr ? 'true' : 'false')
}
