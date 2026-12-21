<!--
  M11 B 端管理后台登录页（LoginPage.vue）。

  所属模块：M11 B 端后台（认证视图，对应 docs/specs/M11 §3.1）
-->
<script setup lang="ts">
import { reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { getCurrentSeasonInfo } from '@travel-kb/shared'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const season = getCurrentSeasonInfo()

const form = reactive({
  username: '',
  password: '',
})
const loading = ref(false)

async function handleLogin() {
  if (!form.username.trim() || !form.password) {
    ElMessage.warning('请输入账号和密码')
    return
  }
  loading.value = true
  try {
    await authStore.login(form.username.trim(), form.password)
    ElMessage.success(`欢迎回来，${authStore.user?.display_name || authStore.user?.username}`)
    const redirect = typeof route.query.redirect === 'string' ? route.query.redirect : '/chat'
    await router.replace(redirect)
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <div class="b-login-stage">
    <div class="b-login-card">
      <div class="b-login-head">
        <div class="b-login-logo">掌</div>
        <h1>旅游掌柜智库后台</h1>
        <p>知识库管理 · 内部问答 · 自反馈与缺口运营</p>
        <span class="b-login-season">{{ season.badgeText }}</span>
      </div>

      <el-form label-position="top" @submit.prevent="handleLogin">
        <el-form-item label="账号">
          <el-input
            v-model="form.username"
            size="large"
            placeholder="请输入 B 端账号（如 admin）"
            autocomplete="username"
          />
        </el-form-item>
        <el-form-item label="密码">
          <el-input
            v-model="form.password"
            size="large"
            type="password"
            show-password
            placeholder="请输入密码"
            autocomplete="current-password"
            @keyup.enter="handleLogin"
          />
        </el-form-item>
        <el-button
          type="primary"
          size="large"
          :loading="loading"
          style="width: 100%; margin-top: 6px"
          native-type="submit"
        >
          登录管理后台
        </el-button>
      </el-form>
    </div>
  </div>
</template>

<style scoped>
.b-login-stage {
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  background: linear-gradient(135deg, #0f172a 0%, #1e3a8a 52%, #2563eb 100%);
  padding: 20px;
}
.b-login-card {
  width: 100%;
  max-width: 420px;
  background: #ffffff;
  border-radius: 16px;
  padding: 34px 32px 30px;
  box-shadow: 0 24px 60px rgba(15, 23, 42, 0.35);
}
.b-login-head {
  text-align: center;
  margin-bottom: 24px;
}
.b-login-logo {
  width: 48px;
  height: 48px;
  margin: 0 auto 12px;
  border-radius: 12px;
  background: linear-gradient(135deg, #2563eb, #38bdf8);
  color: #ffffff;
  font-size: 22px;
  font-weight: 700;
  display: flex;
  align-items: center;
  justify-content: center;
}
.b-login-head h1 {
  margin: 0 0 6px;
  font-size: 20px;
  color: #0f172a;
}
.b-login-head p {
  margin: 0 0 10px;
  font-size: 13px;
  color: #64748b;
}
.b-login-season {
  display: inline-block;
  font-size: 11.5px;
  padding: 3px 10px;
  border-radius: 999px;
  background: #eff6ff;
  color: #1d4ed8;
  border: 1px solid #bfdbfe;
}
</style>
