/**
 * M11 B 端独立路由与 JWT/RBAC 路由守卫模块（Vite `base: '/b/'`）。
 *
 * 所属模块：M11 B 端后台（Router 层，对应 docs/specs/M11 §1.3）
 */

import { createRouter, createWebHistory } from 'vue-router'
import { ElMessage } from 'element-plus'
import { useAuthStore } from '@/stores/auth'
import type { UserRole } from '@/types/admin'

import LoginPage from '@/views/LoginPage.vue'
import AdminLayout from '@/views/layout/AdminLayout.vue'
import InternalChatPage from '@/views/chat/InternalChatPage.vue'
import DocumentListPage from '@/views/documents/DocumentListPage.vue'
import FeedbackBoardPage from '@/views/feedback/FeedbackBoardPage.vue'
import SystemSettingsPage from '@/views/system/SystemSettingsPage.vue'

export const router = createRouter({
  history: createWebHistory('/b/'),
  routes: [
    {
      path: '/login',
      name: 'BLogin',
      component: LoginPage,
      meta: { title: '掌柜后台登录', requiresAuth: false },
    },
    {
      path: '/',
      component: AdminLayout,
      redirect: '/chat',
      meta: { requiresAuth: true },
      children: [
        {
          path: 'chat',
          name: 'BInternalChat',
          component: InternalChatPage,
          meta: { title: '内部问答', requiresAuth: true, roles: ['admin', 'editor', 'staff'] },
        },
        {
          path: 'documents',
          name: 'BDocumentList',
          component: DocumentListPage,
          meta: { title: '知识库管理', requiresAuth: true, roles: ['admin', 'editor', 'staff'] },
        },
        {
          path: 'feedback',
          name: 'BFeedbackBoard',
          component: FeedbackBoardPage,
          meta: { title: '反馈与知识缺口', requiresAuth: true, roles: ['admin', 'editor', 'staff'] },
        },
        {
          path: 'system',
          name: 'BSystemSettings',
          component: SystemSettingsPage,
          meta: { title: '基础字典与账号', requiresAuth: true, roles: ['admin', 'editor'] },
        },
      ],
    },
    { path: '/:pathMatch(.*)*', redirect: '/chat' },
  ],
})

router.beforeEach(async (to) => {
  const authStore = useAuthStore()
  const requiresAuth = to.matched.some((r) => r.meta.requiresAuth)

  if (requiresAuth && !authStore.token) {
    return { path: '/login', query: { redirect: to.fullPath } }
  }

  if (authStore.token && !authStore.user) {
    try {
      await authStore.fetchMe()
    } catch {
      return { path: '/login' }
    }
  }

  if (to.path === '/login' && authStore.token) {
    return '/chat'
  }

  const allowedRoles = to.meta.roles as UserRole[] | undefined
  if (allowedRoles && authStore.user && !allowedRoles.includes(authStore.user.role)) {
    ElMessage.warning('当前角色无权访问该页面')
    return '/chat'
  }
  return true
})
