import { computed, readonly, ref } from 'vue'

import {
  DEFAULT_THEME,
  applyTheme,
  normalizeTheme,
  readStoredTheme,
  toggleTheme as nextTheme,
  writeStoredTheme,
} from '../utils/uiTheme.js'

const theme = ref(DEFAULT_THEME)
let initialized = false

const setTheme = (mode) => {
  const next = normalizeTheme(mode)
  applyTheme(next)
  writeStoredTheme(next)
  theme.value = next
  return next
}

const toggleTheme = () => setTheme(nextTheme(theme.value))

const initTheme = () => {
  if (initialized) {
    return theme.value
  }
  const next = applyTheme(readStoredTheme())
  theme.value = next
  initialized = true
  return next
}

const useTheme = () => ({
  theme: readonly(theme),
  isDark: computed(() => theme.value === 'dark'),
  setTheme,
  toggleTheme,
})

export { initTheme, useTheme }
