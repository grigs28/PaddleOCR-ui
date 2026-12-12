export const PREVIEW_VIEW_MODES = ['blocks', 'visual', 'md', 'text', 'json']

export function defaultPreviewViewMode({ showVisual = false, showBlocks = false } = {}) {
  if (showVisual) return 'visual'
  if (showBlocks) return 'blocks'
  return 'md'
}

export function createPreviewViewState(mode = 'md') {
  return { mode, userSelected: false }
}

/**
 * 结果面板页签状态机。
 *
 * - selectedMode：用户主动点击页签，始终保留，直到任务/引擎切换。
 * - identityChanged：taskId/engine 变化，重置用户选择并回到默认页签。
 * - displayChanged：结果晚到或页面数据形态变化；只有用户没主动选过时才
 *   重新选择默认页签，绝不清掉用户已选页签。
 */
export function reducePreviewViewState(state, change = {}) {
  const current = state || createPreviewViewState()
  const {
    selectedMode = null,
    identityChanged = false,
    displayChanged = false,
    showVisual = false,
    showBlocks = false,
  } = change || {}

  if (selectedMode != null) {
    if (!PREVIEW_VIEW_MODES.includes(selectedMode)) return current
    return { mode: selectedMode, userSelected: true }
  }

  const fallback = defaultPreviewViewMode({ showVisual, showBlocks })
  if (identityChanged) return { mode: fallback, userSelected: false }
  if (displayChanged && !current.userSelected) {
    return { mode: fallback, userSelected: false }
  }
  return current
}
