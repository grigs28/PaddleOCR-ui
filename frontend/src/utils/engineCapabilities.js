/**
 * PP-OCRv6 全局启用开关的前端纯逻辑。
 *
 * 后端 capabilities 只返回布尔值；关闭时上传区必须把已选 v6 复位到
 * MinerU，但不得触发任何 ensure/load 请求。
 */

export const PPOCRV6_ENGINE = 'ppocrv6'
export const FALLBACK_ENGINE = 'mineru'

export function isPpocrv6Enabled(capabilities) {
  return capabilities?.ppocrv6_enabled === true
}

export function resolveEngineSelection(engine, enabled) {
  return engine === PPOCRV6_ENGINE && !enabled ? FALLBACK_ENGINE : engine
}

export function buildPpocrv6TogglePayload(enabled) {
  return { ppocrv6_enabled: Boolean(enabled) }
}

export function canEditPpocrv6(isAdmin) {
  return isAdmin === true
}
