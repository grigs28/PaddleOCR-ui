<template>
  <el-tabs v-model="activeTab" style="padding: 20px;">
    <el-tab-pane label="用户管理" name="users">
      <AdminUserTable />
    </el-tab-pane>
    <el-tab-pane label="API Key 管理" name="apikeys">
      <el-card>
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 16px;">
          <h3 style="margin: 0;">API Keys</h3>
          <div style="display: flex; gap: 8px;">
            <el-input v-model="newKeyName" placeholder="Key 名称" style="width: 150px;" size="small" />
            <el-button type="primary" size="small" @click="createKey">创建</el-button>
          </div>
        </div>
        <el-table :data="apiKeys" stripe>
          <el-table-column prop="name" label="名称" width="150" />
          <el-table-column prop="api_key_prefix" label="Key">
            <template #default="{ row }">
              <span v-if="row._fullKey">{{ row._fullKey }}</span>
              <span v-else>{{ row.api_key_prefix }}</span>
              <el-button v-if="row.is_active" text type="primary" size="small" @click="revealKey(row)">
                <el-icon><View /></el-icon>
              </el-button>
              <el-button v-if="row._fullKey" text type="primary" size="small" @click="copyText(row._fullKey)">
                复制
              </el-button>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="80">
            <template #default="{ row }">
              <el-tag :type="row.is_active ? 'success' : 'info'" size="small">
                {{ row.is_active ? '有效' : '已吊销' }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="创建时间">
            <template #default="{ row }">{{ formatTime(row.created_at) }}</template>
          </el-table-column>
          <el-table-column label="最后使用">
            <template #default="{ row }">{{ row.last_used_at ? formatTime(row.last_used_at) : '-' }}</template>
          </el-table-column>
          <el-table-column label="操作" width="80">
            <template #default="{ row }">
              <el-popconfirm v-if="row.is_active" title="确认吊销此 Key？" @confirm="revokeKey(row.id)">
                <template #reference>
                  <el-button text type="danger" size="small">吊销</el-button>
                </template>
              </el-popconfirm>
              <span v-else class="admin-key-muted">-</span>
            </template>
          </el-table-column>
        </el-table>
      </el-card>

      <!-- 创建成功弹窗 -->
      <el-dialog v-model="showNewKey" title="API Key 已创建" width="520px" :close-on-click-modal="false">
        <el-alert type="warning" :closable="false" style="margin-bottom: 16px;">
          请立即复制保存，此 Key 仅显示一次，关闭后无法再查看完整内容。
        </el-alert>
        <el-input :model-value="newKeyValue" readonly>
          <template #append>
            <el-button @click="copyKey">复制</el-button>
          </template>
        </el-input>
        <template #footer>
          <el-button type="primary" @click="showNewKey = false">我已保存</el-button>
        </template>
      </el-dialog>
    </el-tab-pane>

    <!-- 系统设置 -->
    <el-tab-pane label="系统设置" name="settings">
      <el-card>
        <h3 style="margin: 0 0 16px;">超时与并发配置</h3>
        <el-form label-width="200px" size="small">
          <el-form-item v-for="(meta, key) in intSettings" :key="key" :label="meta.label">
            <el-input-number v-model="settingsData[key].value" :min="meta.min" :max="meta.max" :step="1" />
            <span class="admin-setting-hint">范围: {{ meta.min }} ~ {{ meta.max }}</span>
          </el-form-item>
        </el-form>
      </el-card>

      <el-card style="margin-top: 16px;">
        <h3 style="margin: 0 0 16px;">引擎启用</h3>
        <el-form label-width="200px" size="small">
          <el-form-item v-for="(meta, key) in boolSettings" :key="key" :label="meta.label">
            <el-switch v-model="settingsData[key].value" size="small" />
            <span class="admin-setting-hint">
              仅影响新任务；开启不会立即加载引擎，关闭不中断在途任务
            </span>
          </el-form-item>
        </el-form>
      </el-card>

      <el-card style="margin-top: 16px;">
        <h3 style="margin: 0 0 16px;">服务地址配置</h3>
        <el-form label-width="200px" size="small">
          <el-form-item v-for="(meta, key) in strSettings" :key="key" :label="meta.label">
            <div style="display: flex; gap: 8px; align-items: center; width: 100%;">
              <el-input v-model="settingsData[key].value" :type="(key === 'acad_service_apikey' || key === 'db_password') ? 'password' : 'text'"
                :show-password="key === 'acad_service_apikey' || key === 'db_password'" style="flex: 1;" placeholder="留空则不启用" />
              <el-button v-if="key === 'ocr_service_url'" size="small" :loading="testingOcr"
                @click="testConnection('ocr')">
                测试连接
              </el-button>
              <el-button v-if="key === 'mineru_service_url'" size="small" :loading="testingMineru"
                @click="testConnection('mineru')">
                测试连接
              </el-button>
              <el-button v-if="key === 'acad_service_url'" size="small" :loading="testingAcad"
                @click="testConnection('acad')">
                测试连接
              </el-button>
            </div>
          </el-form-item>
        </el-form>
        <div v-if="testResult" class="admin-test-result" :class="testResult.ok ? 'is-ok' : 'is-error'">
          {{ testResult.message }}
        </div>
      </el-card>

      <el-button type="primary" style="margin-top: 16px;" @click="saveSettings" :loading="savingSettings">保存配置</el-button>
    </el-tab-pane>

    <!-- 系统日志 -->
    <el-tab-pane label="系统日志" name="logs">
      <el-card>
        <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
          <h3 style="margin: 0;">系统日志</h3>
          <div style="display: flex; gap: 8px; align-items: center;">
            <el-radio-group v-model="logLevel" size="small">
              <el-radio-button value="ALL">全部</el-radio-button>
              <el-radio-button value="INFO">INFO</el-radio-button>
              <el-radio-button value="WARNING">WARNING</el-radio-button>
              <el-radio-button value="ERROR">ERROR</el-radio-button>
            </el-radio-group>
            <span class="admin-log-lines-label">显示行数:</span>
            <el-input-number v-model="logLines" :min="50" :max="2000" :step="50" size="small" style="width: 120px;" />
            <el-checkbox v-model="logAutoRefresh" size="small">自动刷新</el-checkbox>
            <el-button size="small" @click="fetchLogs">刷新</el-button>
          </div>
        </div>
        <div ref="logContainer" @scroll="onLogScroll" class="admin-log-console">
          <div v-for="(line, i) in filteredLogData" :key="i" :class="['admin-log-line', logClass(line)]">{{ line }}</div>
          <div v-if="filteredLogData.length === 0" class="admin-log-empty">暂无日志</div>
        </div>
        <div v-if="logUserScrolledUp" style="margin-top: 6px; text-align: right;">
          <el-button size="small" type="primary" plain @click="scrollLogToBottom">↓ 回到底部（查看最新）</el-button>
        </div>
      </el-card>
    </el-tab-pane>
  </el-tabs>
</template>

<script setup>
import { ref, computed, onMounted, watch, onUnmounted, nextTick } from 'vue'
import axios from 'axios'
import { ElMessage } from 'element-plus'
import AdminUserTable from '../components/AdminUserTable.vue'
import { formatTime } from '../utils/format'
import { View } from '@element-plus/icons-vue'

const activeTab = ref('users')
const apiKeys = ref([])
const newKeyName = ref('')
const showNewKey = ref(false)
const newKeyValue = ref('')

// --- 系统设置 ---
const settingsData = ref({})
const savingSettings = ref(false)
const testingOcr = ref(false)
const testingAcad = ref(false)
const testingMineru = ref(false)
const testResult = ref(null)

const intSettings = computed(() => {
  const result = {}
  for (const [k, v] of Object.entries(settingsData.value)) {
    if (v.type === 'int') result[k] = v
  }
  return result
})

const strSettings = computed(() => {
  const result = {}
  for (const [k, v] of Object.entries(settingsData.value)) {
    if (v.type === 'str') result[k] = v
  }
  return result
})

const boolSettings = computed(() => {
  const result = {}
  for (const [k, v] of Object.entries(settingsData.value)) {
    if (v.type === 'bool') result[k] = v
  }
  return result
})

const testConnection = async (service) => {
  const loading = { ocr: testingOcr, acad: testingAcad, mineru: testingMineru }[service] || testingOcr
  loading.value = true
  testResult.value = null
  try {
    const { data } = await axios.post('/api/v1/admin/test-connection', { service })
    testResult.value = data
  } catch (e) {
    testResult.value = { ok: false, message: '请求失败: ' + (e.response?.data?.detail || e.message) }
  } finally {
    loading.value = false
  }
}

const fetchSettings = async () => {
  const { data } = await axios.get('/api/v1/admin/settings')
  settingsData.value = data.settings || {}
}

const saveSettings = async () => {
  savingSettings.value = true
  try {
    const body = {}
    for (const [key, meta] of Object.entries(settingsData.value)) {
      body[key] = meta.value
    }
    await axios.put('/api/v1/admin/settings', body)
    ElMessage.success('配置已保存并立即生效')
  } catch (e) {
    ElMessage.error('保存失败: ' + (e.response?.data?.detail || e.message))
  } finally {
    savingSettings.value = false
  }
}

// --- 系统日志 ---
const logData = ref([])
const logLines = ref(200)
const logAutoRefresh = ref(true)
const logLevel = ref('ALL')
const logContainer = ref(null)
const logUserScrolledUp = ref(false)
let logTimer = null

// 级别筛选（日志格式: 时间戳 模块名 级别 消息）
const filteredLogData = computed(() => {
  if (logLevel.value === 'ALL') return logData.value
  return logData.value.filter(line => line.includes(` ${logLevel.value} `))
})

const scrollLogToBottom = () => {
  const el = logContainer.value
  if (el) el.scrollTop = el.scrollHeight
  logUserScrolledUp.value = false
}

const onLogScroll = () => {
  const el = logContainer.value
  if (!el) return
  // 距底部 30px 内视为"在底部"，恢复跟随最新日志
  logUserScrolledUp.value = el.scrollHeight - el.scrollTop - el.clientHeight > 30
}

const fetchLogs = async () => {
  try {
    const { data } = await axios.get('/api/v1/admin/logs', { params: { lines: logLines.value } })
    logData.value = data.logs || []
    // 只在用户没有上翻时，自动滚动到底部显示最新日志
    if (!logUserScrolledUp.value) {
      await nextTick()
      const el = logContainer.value
      if (el) el.scrollTop = el.scrollHeight
    }
  } catch {}
}

const logClass = (line) => {
  if (line.includes(' ERROR ')) return 'is-error'
  if (line.includes(' WARNING ')) return 'is-warning'
  if (line.includes(' INFO ')) return 'is-info'
  return ''
}

watch(logAutoRefresh, (v) => {
  if (v) {
    fetchLogs()
    logTimer = setInterval(fetchLogs, 5000)
  } else {
    clearInterval(logTimer)
    logTimer = null
  }
})

watch(activeTab, (v) => {
  if (v === 'settings') fetchSettings()
  if (v === 'logs') { fetchLogs(); if (logAutoRefresh.value) logTimer = setInterval(fetchLogs, 5000) }
  else { clearInterval(logTimer); logTimer = null }
})

onUnmounted(() => { clearInterval(logTimer) })

// --- API Keys ---
const fetchKeys = async () => {
  const { data } = await axios.get('/auth/api-keys')
  apiKeys.value = data.api_keys || []
}

const createKey = async () => {
  const { data } = await axios.post('/auth/api-keys', null, { params: { name: newKeyName.value || '默认' } })
  newKeyValue.value = data.api_key
  showNewKey.value = true
  newKeyName.value = ''
  fetchKeys()
}

const copyKey = () => {
  const ta = document.createElement('textarea')
  ta.value = newKeyValue.value
  ta.style.position = 'fixed'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  document.execCommand('copy')
  document.body.removeChild(ta)
  ElMessage.success('已复制到剪贴板')
}

const revokeKey = async (id) => {
  await axios.delete(`/auth/api-keys/${id}`)
  ElMessage.success('已吊销')
  fetchKeys()
}

const revealKey = async (row) => {
  const { data } = await axios.get(`/auth/api-keys/${row.id}/reveal`)
  row._fullKey = data.api_key
}

const copyText = (text) => {
  const ta = document.createElement('textarea')
  ta.value = text
  ta.style.position = 'fixed'
  ta.style.opacity = '0'
  document.body.appendChild(ta)
  ta.select()
  document.execCommand('copy')
  document.body.removeChild(ta)
  ElMessage.success('已复制')
}

onMounted(fetchKeys)
</script>

<style scoped>
.admin-key-muted {
  color: var(--ocr-muted-weak);
}

.admin-setting-hint {
  margin-left: 8px;
  font-size: 12px;
  color: var(--ocr-muted);
}

.admin-test-result {
  margin-top: 8px;
  font-size: 12px;
}

.admin-test-result.is-ok { color: var(--ocr-success); }
.admin-test-result.is-error { color: var(--ocr-danger); }

.admin-log-lines-label {
  font-size: 12px;
  color: var(--ocr-muted);
}

/* 日志控制台保留深色终端语义，两种主题下一致 */
.admin-log-console {
  padding: 12px;
  border-radius: 4px;
  background: #1e1e1e;
  color: #d4d4d4;
  font-family: 'Consolas', 'Monaco', monospace;
  font-size: 12px;
  line-height: 1.6;
  max-height: 500px;
  overflow-y: auto;
  white-space: pre-wrap;
  word-break: break-all;
  position: relative;
}

.admin-log-line { color: #d4d4d4; }
.admin-log-line.is-error { color: #f56c6c; }
.admin-log-line.is-warning { color: #e6a23c; }
.admin-log-line.is-info { color: #67c23a; }

.admin-log-empty { color: #666; }
</style>
