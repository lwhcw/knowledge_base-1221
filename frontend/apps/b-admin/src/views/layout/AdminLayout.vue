<!--
  M11 B 端管理后台主布局壳层（AdminLayout.vue）。

  所属模块：M11 B 端后台（Layout 层，对应 docs/specs/M11 §3.1）
  核心职责：
    - 左侧折叠导航（按角色控制「基础字典与账号」菜单显隐）+ 顶栏当季徽章（无干扰粒子）+ 修改密码弹窗 + 登出。
-->
<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { getCurrentSeasonInfo } from '@travel-kb/shared'
import { bAuthApi } from '@/api/bApi'
import { useAuthStore } from '@/stores/auth'

const route = useRoute()
const router = useRouter()
const authStore = useAuthStore()
const season = getCurrentSeasonInfo()

const collapsed = ref(false)
const pwdDialogOpen = ref(false)
const pwdSubmitting = ref(false)
const pwdForm = reactive({ oldPassword: '', newPassword: '' })

const menuItems = computed(() => {
  const list = [
    { path: '/chat', label: '内部问答', icon: '💬' },
    { path: '/documents', label: '知识库管理', icon: '📚' },
    { path: '/feedback', label: '反馈与知识缺口', icon: '📊' },
  ]
  if (authStore.canWrite) {
    list.push({ path: '/system', label: '基础字典与账号', icon: '⚙️' })
  }
  return list
})

const currentTitle = computed(() => String(route.meta.title || '内部问答'))

async function handleLogout() {
  await authStore.logout()
  ElMessage.success('已退出登录')
  await router.replace('/login')
}

async function submitPassword() {
  if (!pwdForm.oldPassword || pwdForm.newPassword.length < 8) {
    ElMessage.warning('请输入原密码且新密码至少 8 位')
    return
  }
  pwdSubmitting.value = true
  try {
    await bAuthApi.changePassword(pwdForm.oldPassword, pwdForm.newPassword)
    ElMessage.success('密码修改成功')
    pwdDialogOpen.value = false
    pwdForm.oldPassword = ''
    pwdForm.newPassword = ''
  } finally {
    pwdSubmitting.value = false
  }
}
</script>

<template>
  <div class="b-app-shell">
    <aside class="b-sidebar" :class="{ collapsed }">
      <div class="b-sidebar-logo">
        <span class="b-logo-mark">掌</span>
        <span v-if="!collapsed" class="b-logo-text">掌柜智库后台</span>
      </div>

      <nav class="b-menu">
        <button
          v-for="item in menuItems"
          :key="item.path"
          type="button"
          class="b-menu-item"
          :class="{ active: route.path.startsWith(item.path) }"
          @click="router.push(item.path)"
        >
          <span>{{ item.icon }}</span>
          <span v-if="!collapsed">{{ item.label }}</span>
        </button>
      </nav>

      <div class="b-sidebar-season">
        <span>{{ season.emoji }}</span>
        <div v-if="!collapsed">
          <div class="b-sidebar-season-title">{{ season.month }}月 · {{ season.name }}</div>
          <div class="b-sidebar-season-sub">按系统时间自动同步</div>
        </div>
      </div>
    </aside>

    <div class="b-main">
      <header class="b-header">
        <div class="b-header-left">
          <el-button size="small" @click="collapsed = !collapsed">☰</el-button>
          <span class="b-crumb-root">旅游掌柜智库</span>
          <span class="b-crumb-sep">/</span>
          <strong class="b-crumb-cur">{{ currentTitle }}</strong>
        </div>

        <div class="b-header-right">
          <span class="b-header-season-badge">{{ season.badgeText }}</span>
          <el-tag type="primary" effect="light">
            {{ authStore.user?.display_name || authStore.user?.username }} · {{ authStore.user?.role }}
          </el-tag>
          <el-button size="small" @click="pwdDialogOpen = true">修改密码</el-button>
          <el-button size="small" type="danger" plain @click="handleLogout">退出</el-button>
        </div>
      </header>

      <main class="b-content">
        <router-view />
      </main>
    </div>

    <el-dialog v-model="pwdDialogOpen" title="修改个人密码" width="420px">
      <el-form label-position="top">
        <el-form-item label="当前密码">
          <el-input v-model="pwdForm.oldPassword" type="password" show-password />
        </el-form-item>
        <el-form-item label="新密码（至少 8 位）">
          <el-input v-model="pwdForm.newPassword" type="password" show-password />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="pwdSubmitting" @click="pwdDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="pwdSubmitting" @click="submitPassword">确认修改</el-button>
      </template>
    </el-dialog>
  </div>
</template>
