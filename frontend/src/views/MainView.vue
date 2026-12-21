<template>
  <el-container style="height: 100vh;">
    <el-header class="app-header">
      <div class="app-header-start">
        <h2 class="app-brand">PaddleOCR</h2>
        <el-button type="primary" @click="openParsePage">＋ 新建解析</el-button>
        <button
          type="button"
          class="theme-toggle"
          :aria-label="isDark ? '切换到浅色模式' : '切换到深色模式'"
          :title="isDark ? '切换到浅色模式' : '切换到深色模式'"
          @click="toggleTheme"
        >
          <svg
            v-if="isDark"
            viewBox="0 0 24 24"
            width="16"
            height="16"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
            focusable="false"
          >
            <circle cx="12" cy="12" r="4" />
            <path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41" />
          </svg>
          <svg
            v-else
            viewBox="0 0 24 24"
            width="16"
            height="16"
            fill="none"
            stroke="currentColor"
            stroke-width="1.8"
            stroke-linecap="round"
            stroke-linejoin="round"
            aria-hidden="true"
            focusable="false"
          >
            <path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79Z" />
          </svg>
        </button>
        <span v-if="versionInfo" class="version-link app-version" @click="showChangelog">
          v{{ versionInfo.ui_version }}<template v-if="versionInfo.engine_version !== '未知'"> · {{ versionInfo.engine_version }}</template>
        </span>
        <el-tabs v-model="activeTab" class="app-nav" style="margin-bottom: -1px;">
          <el-tab-pane label="上传任务" name="workspace" />
          <el-tab-pane label="文件管理" name="files" />
          <el-tab-pane label="API 说明" name="api" />
          <el-tab-pane v-if="userStore.isAdmin" label="管理后台" name="admin" />
        </el-tabs>
      </div>
      <div class="app-header-end">
        <span class="app-user">{{ userStore.displayName }}</span>
        <el-button text @click="handleLogout">退出</el-button>
      </div>
    </el-header>
    <el-main class="app-main">
      <div class="ocr-app-shell" :class="{ 'is-left-collapsed': leftCollapsed }">
        <QueuePane :collapsed="leftCollapsed" @toggle="toggleLeftRail"
          @open-files="activeTab = 'files'" />
        <div class="ocr-app-content">
          <TaskWorkspace v-if="activeTab === 'workspace'" />
          <FileManagement v-if="activeTab === 'files'" />
          <ApiGuide v-if="activeTab === 'api'" />
          <AdminPanel v-if="activeTab === 'admin'" />
        </div>
      </div>
    </el-main>

    <!-- 更新日志弹窗 -->
    <el-dialog v-model="changelogVisible" title="更新日志" width="720px" top="8vh">
      <div v-if="changelogHtml" v-html="changelogHtml" class="markdown-body changelog-body"></div>
      <div v-else class="changelog-loading">加载中...</div>
    </el-dialog>
  </el-container>
</template>

<script setup>
import { ref, onMounted } from 'vue'
import { useRouter } from 'vue-router'
import axios from 'axios'
import MarkdownIt from 'markdown-it'
import { useUserStore } from '../stores/user'
import { useUploadStore } from '../stores/upload'
import { useTheme } from '../composables/useTheme.js'
import TaskWorkspace from './TaskWorkspace.vue'
import QueuePane from '../components/QueuePane.vue'
import FileManagement from './FileManagement.vue'
import ApiGuide from './ApiGuide.vue'
import AdminPanel from './AdminPanel.vue'

const userStore = useUserStore()
const uploadStore = useUploadStore()
const router = useRouter()
const { isDark, toggleTheme } = useTheme()
const activeTab = ref('workspace')
const LEFT_RAIL_STORAGE_KEY = 'paddleocr.workbench.leftCollapsed'
const readLeftCollapsed = () => {
  try {
    if (typeof window === 'undefined' || !window.localStorage) return false
    return window.localStorage.getItem(LEFT_RAIL_STORAGE_KEY) === '1'
  } catch {
    return false
  }
}
const leftCollapsed = ref(readLeftCollapsed())
const toggleLeftRail = () => {
  leftCollapsed.value = !leftCollapsed.value
  try {
    window.localStorage.setItem(LEFT_RAIL_STORAGE_KEY, leftCollapsed.value ? '1' : '0')
  } catch {}
}
const versionInfo = ref(null)
const changelogVisible = ref(false)
const changelogHtml = ref('')
const md = new MarkdownIt({ html: true, linkify: true })

onMounted(() => {
  userStore.fetchUser()
  axios.get('/api/version').then(({ data }) => { versionInfo.value = data }).catch(() => {})
})

const openParsePage = () => {
  activeTab.value = 'workspace'
  uploadStore.openParse()
}

const showChangelog = async () => {
  changelogVisible.value = true
  if (!changelogHtml.value) {
    try {
      const { data } = await axios.get('/api/changelog')
      changelogHtml.value = md.render(data.content || '')
    } catch {
      changelogHtml.value = '<p class="changelog-error">加载失败</p>'
    }
  }
}

const handleLogout = async () => {
  try {
    const { data } = await axios.post('/auth/logout')
    document.cookie = 'paddleocr_session=; path=/; max-age=0'
    // 跳 SSO logout 清掉 SSO session
    window.location.href = data.sso_logout || '/auth/login'
  } catch {
    document.cookie = 'paddleocr_session=; path=/; max-age=0'
    window.location.href = '/auth/login'
  }
}
</script>

<style scoped>
.app-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 0 20px;
  background: var(--ocr-panel);
  border-bottom: 1px solid var(--ocr-border);
}

.app-header-start {
  display: flex;
  align-items: center;
  gap: 16px;
}

.app-header-end {
  display: flex;
  align-items: center;
  gap: 12px;
}

.app-brand {
  margin: 0;
  font-family: var(--ocr-font-display);
  font-size: 18px;
  font-weight: 400;
  color: var(--ocr-text);
}

.app-nav :deep(.el-tabs__item) {
  font-family: var(--ocr-font-display);
  font-weight: 400;
}

.app-main {
  padding: 0;
  background: var(--ocr-page);
}

.app-user {
  color: var(--ocr-muted);
}

.theme-toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  padding: 0;
  border: 1px solid var(--ocr-border);
  border-radius: var(--ocr-radius-item);
  background: var(--ocr-panel);
  color: var(--ocr-muted);
  cursor: pointer;
  transition: color 0.2s, background 0.2s, border-color 0.2s;
}

.theme-toggle:hover {
  border-color: var(--ocr-accent);
  background: var(--ocr-accent-soft);
  color: var(--ocr-accent);
}

.theme-toggle:focus-visible {
  outline: 2px solid var(--ocr-focus);
  outline-offset: 2px;
}

.version-link {
  font-size: 12px;
  color: var(--ocr-muted);
  white-space: nowrap;
  cursor: pointer;
  padding: 2px 6px;
  border-radius: 4px;
  transition: all 0.2s;
}
.version-link:hover {
  color: var(--ocr-accent);
  background: var(--ocr-accent-soft);
}
.changelog-loading {
  color: var(--ocr-muted);
  text-align: center;
  padding: 40px;
}
.changelog-body {
  max-height: 65vh;
  overflow-y: auto;
  padding-right: 8px;
  font-size: 14px;
  line-height: 1.7;
}
.changelog-body :deep(h1) { font-size: 20px; margin: 0 0 12px; }
.changelog-body :deep(h2) { font-size: 17px; margin: 20px 0 8px; border-bottom: 1px solid var(--ocr-border); padding-bottom: 6px; }
.changelog-body :deep(h3) { font-size: 15px; margin: 14px 0 6px; }
.changelog-body :deep(ul) { padding-left: 20px; margin: 6px 0; }
.changelog-body :deep(a) { color: var(--ocr-accent); }
.changelog-body :deep(.changelog-error) { color: var(--ocr-danger); }

/* 窄屏收紧顶栏间距，避免“新建解析”按钮加入后页签/用户名换行 */
@media (max-width: 900px) {
  .app-header {
    padding: 0 12px;
  }

  .app-header-start {
    gap: 8px;
    min-width: 0;
  }

  .app-user {
    white-space: nowrap;
  }

  .app-nav :deep(.el-tabs__item) {
    padding: 0 10px;
    white-space: nowrap;
  }
}
</style>
