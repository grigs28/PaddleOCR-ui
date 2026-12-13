export const THEME_STORAGE_KEY = 'paddleocr.uiTheme'
export const DEFAULT_THEME = 'dark'

const normalizeTheme = (value) => {
  if (typeof value === 'string') {
    const normalized = value.trim().toLowerCase()
    if (normalized === 'light' || normalized === 'dark') {
      return normalized
    }
  }
  return DEFAULT_THEME
}

const resolveStorage = (storage) => {
  if (storage !== undefined) {
    return storage
  }
  try {
    return globalThis.localStorage
  } catch {
    return null
  }
}

const readStoredTheme = (storage) => {
  try {
    return normalizeTheme(resolveStorage(storage)?.getItem(THEME_STORAGE_KEY))
  } catch {
    return DEFAULT_THEME
  }
}

const applyTheme = (mode, root = typeof document !== 'undefined' ? document.documentElement : null) => {
  const theme = normalizeTheme(mode)
  if (root) {
    root.dataset.theme = theme
    root.classList.toggle('dark', theme === 'dark')
    root.style.colorScheme = theme
  }
  return theme
}

const writeStoredTheme = (mode, storage) => {
  const theme = normalizeTheme(mode)
  try {
    resolveStorage(storage).setItem(THEME_STORAGE_KEY, theme)
    return true
  } catch {
    return false
  }
}

const toggleTheme = (mode) => (normalizeTheme(mode) === 'dark' ? 'light' : 'dark')

export {
  applyTheme,
  normalizeTheme,
  readStoredTheme,
  toggleTheme,
  writeStoredTheme,
}
