/**
 * M10 C 端独立路由定义模块（Vite `base: '/c/'`）。
 *
 * 所属模块：M10 C 端前台（Router 层，对应 docs/specs/M10 §1.3）
 */

import { createRouter, createWebHistory } from 'vue-router'
import ChatPage from '@/views/ChatPage.vue'

export const router = createRouter({
  history: createWebHistory('/c/'),
  routes: [
    { path: '/', redirect: '/chat' },
    {
      path: '/chat',
      name: 'CChatHome',
      component: ChatPage,
      meta: { title: '旅游掌柜智库', clientType: 'c_end', requiresAuth: false },
    },
    {
      path: '/chat/:sessionId',
      name: 'CChatSession',
      component: ChatPage,
      meta: { title: '旅游掌柜智库', clientType: 'c_end', requiresAuth: false },
    },
    { path: '/:pathMatch(.*)*', redirect: '/chat' },
  ],
})
