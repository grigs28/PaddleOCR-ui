import createDOMPurify from 'dompurify'

/**
 * 只允许 http/https/mailto、锚点、绝对路径（非 //）和相对路径。
 * 显式排除 javascript:、data:、vbscript:、协议相对 //host 和含反斜杠的值。
 */
export const ALLOWED_URI_REGEXP = /^(?!.*\\)(?:https?:\/\/|mailto:|[#?]|\/(?!\/)|\.{1,2}\/|[^:/?#]+(?:[/?#]|$))/i

export const SANITIZE_CONFIG = {
  USE_PROFILES: { html: true },
  ALLOWED_URI_REGEXP,
  ADD_ATTR: ['data-page', 'data-block-key', 'target'],
}

const purifierCache = new WeakMap()
const URI_ATTRIBUTES = ['href', 'src', 'xlink:href', 'action', 'formaction', 'poster']

function enforceUriAllowlist(element) {
  const tagName = String(element.tagName || '').toUpperCase()
  for (const attribute of URI_ATTRIBUTES) {
    if (!element.hasAttribute(attribute)) continue
    const value = (element.getAttribute(attribute) || '').trim()
    if (!value) continue
    // 反斜杠可能被浏览器规范化为协议相对 URL，直接拒绝
    if (value.includes('\\')) {
      element.removeAttribute(attribute)
      continue
    }
    // 仅允许 img[src] 使用 data:image/*（后端 office_markdown 会内联图片）
    if (attribute === 'src' && tagName === 'IMG' && /^data:image\//i.test(value)) continue
    if (!ALLOWED_URI_REGEXP.test(value)) element.removeAttribute(attribute)
  }
}

function getPurifier(windowRef) {
  if (!windowRef || typeof windowRef !== 'object') return null
  let purifier = purifierCache.get(windowRef)
  if (purifier) return purifier
  // 浏览器里默认导出已绑定 window；Node/jsdom 下需要用 window 创建实例。
  purifier = createDOMPurify(windowRef)
  // DOMPurify 默认允许 img 使用 data: URI；这里按受限协议白名单再次兜底。
  purifier.addHook('afterSanitizeAttributes', enforceUriAllowlist)
  purifierCache.set(windowRef, purifier)
  return purifier
}

/**
 * 消毒所有交给 v-html 的 Markdown/块 HTML。
 * 无法获得 DOM 时返回空串，绝不回退到未消毒的原字符串。
 */
export function sanitizeHtml(html, windowRef = typeof window !== 'undefined' ? window : null) {
  if (typeof html !== 'string' || html.length === 0) return ''
  const purifier = getPurifier(windowRef)
  if (!purifier || purifier.isSupported === false) return ''
  return purifier.sanitize(html, SANITIZE_CONFIG)
}
