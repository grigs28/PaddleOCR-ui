export const DEFAULT_PDFJS_ASSET_BASE = '/pdfjs/'

function normalizeAssetBase(assetBase) {
  const base = typeof assetBase === 'string' && assetBase.trim()
    ? assetBase.trim()
    : DEFAULT_PDFJS_ASSET_BASE
  return base.endsWith('/') ? base : `${base}/`
}

/**
 * 构造 PDF.js getDocument 参数。
 *
 * 保留 cMap/standard fonts/wasm 资源；同时开启按需加载：
 * - disableAutoFetch: 不预取整份 PDF
 * - disableStream: 不流式读取全文
 * 注意：不能为了按需加载而删除字体/CMap 参数，否则中文或 JPX 页面渲染会退化。
 */
export function createPdfDocumentOptions({ url = '', assetBase = DEFAULT_PDFJS_ASSET_BASE } = {}) {
  const base = normalizeAssetBase(assetBase)
  return {
    url,
    cMapUrl: `${base}cmaps/`,
    cMapPacked: true,
    standardFontDataUrl: `${base}standard_fonts/`,
    wasmUrl: `${base}wasm/`,
    disableAutoFetch: true,
    disableStream: true,
  }
}
