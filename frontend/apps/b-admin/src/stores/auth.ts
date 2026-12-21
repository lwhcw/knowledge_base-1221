/**
 * M11 B 端认证与 RBAC 角色状态 Store（auth.ts）。
 *
 * 所属模块：M11 B 端后台（Store 层）
 */

import { defineStore } from 'pinia'
import { bAuthApi, getBToken, setBToken } from '@/api/bApi'
import type { UserInfo, UserRole } from '@/types/admin'

export const useAuthStore = defineStore('bAuth', {
  state: () => ({
    token: getBToken(),
    user: null as UserInfo | null,
  }),

  getters: {
    isAuthenticated: (state) => Boolean(state.token),
    isAdmin: (state) => state.user?.role === 'admin',
    canWrite: (state) => state.user?.role === 'admin' || state.user?.role === 'editor',
  },

  actions: {
    hasRole(roles: UserRole[]): boolean {
      return Boolean(this.user && roles.includes(this.user.role))
    },

    async login(username: string, password: string) {
      const resp = await bAuthApi.login(username, password)
      this.token = resp.access_token
      this.user = resp.user
      setBToken(resp.access_token)
    },

    async fetchMe() {
      if (!this.token) return null
      const me = await bAuthApi.me()
      this.user = me
      return me
    },

    async logout() {
      try {
        if (this.token) await bAuthApi.logout()
      } finally {
        this.token = null
        this.user = null
        setBToken(null)
      }
    },
  },
})
