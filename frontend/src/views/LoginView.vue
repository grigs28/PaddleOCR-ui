<template>
  <div class="login-page">
    <el-card class="login-card">
      <template #header>
        <h2 class="login-title">PaddleOCR Web UI</h2>
      </template>
      <p class="login-hint">正在跳转到统一登录平台...</p>
      <el-icon class="is-loading login-spinner" :size="32"><Loading /></el-icon>
    </el-card>
  </div>
</template>

<script setup>
import { Loading } from '@element-plus/icons-vue'

// 自动跳转到 SSO 统一登录
window.location.href = '/auth/login'
</script>

<style scoped>
.login-page {
  height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  background: var(--ocr-page);
}

.login-card {
  width: 400px;
  text-align: center;
}

.login-title {
  margin: 0;
  color: var(--ocr-text);
}

.login-hint {
  color: var(--ocr-muted);
  margin-bottom: 24px;
}

.login-spinner {
  color: var(--ocr-accent);
}
</style>
