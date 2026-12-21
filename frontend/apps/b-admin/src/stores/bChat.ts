/**
 * M11 B 端内部问答 Pinia Store（支持全部 / 仅公开模拟 C 端 / 仅内部视角切换与图片签名缓存）。
 *
 * 所属模块：M11 B 端后台（Store 层，对应 docs/specs/M11 §3.2）
 */

import { defineStore } from 'pinia'
import {
  extractImageKeysFromMarkdown,
  streamChatCompletion,
  type CategoryCode,
  type ChatMessage,
  type SessionItem,
  type VisibilityFilter,
} from '@travel-kb/shared'
import { bChatApi, getBToken, handleBUnauthorized, signBImages } from '@/api/bApi'

export const useBChatStore = defineStore('bChat', {
  state: () => ({
    sessions: [] as SessionItem[],
    activeSessionId: null as string | null,
    messagesMap: {} as Record<string, ChatMessage[]>,
    visibilityFilter: 'all' as VisibilityFilter,
    selectedDestPath: null as string | null,
    selectedCategory: null as CategoryCode | null,
    webSearchEnabled: true,
    imageUrlMap: {} as Record<string, string>,
    streamStatus: 'idle' as 'idle' | 'connecting' | 'streaming' | 'checking' | 'error',
    abortController: null as AbortController | null,
  }),

  getters: {
    activeMessages(state): ChatMessage[] {
      return state.activeSessionId ? state.messagesMap[state.activeSessionId] ?? [] : []
    },
    isBusy(state): boolean {
      return state.streamStatus !== 'idle' && state.streamStatus !== 'error'
    },
  },

  actions: {
    async loadSessions() {
      const page = await bChatApi.listSessions(1, 50)
      this.sessions = page.items ?? []
    },

    async signMissingImages(keys: string[]) {
      const missing = keys.filter((k) => k && !this.imageUrlMap[k])
      if (missing.length === 0) return
      try {
        const signed = await signBImages(missing, 'online')
        this.imageUrlMap = { ...this.imageUrlMap, ...signed }
      } catch {
        // 签名失败时由组件降级为裂图提示，不阻断对话
      }
    },

    async createSession(): Promise<string> {
      this.stopStreaming()
      const sess = await bChatApi.createSession({
        default_destination_path: this.selectedDestPath,
        default_category: this.selectedCategory,
      })
      this.sessions.unshift(sess)
      this.activeSessionId = sess.session_id
      this.messagesMap[sess.session_id] = []
      return sess.session_id
    },

    async selectSession(sessionId: string) {
      this.stopStreaming()
      this.activeSessionId = sessionId
      const page = await bChatApi.listMessages(sessionId, 1, 100)
      const items = page.items ?? []
      this.messagesMap[sessionId] = items
      const allKeys: string[] = []
      for (const m of items) {
        allKeys.push(...extractImageKeysFromMarkdown(m.content || ''))
        for (const c of m.citations ?? []) {
          if (c.image_keys) allKeys.push(...c.image_keys)
        }
      }
      await this.signMissingImages(allKeys)
    },

    async clearActiveSession() {
      if (!this.activeSessionId) return
      this.stopStreaming()
      await bChatApi.clearSession(this.activeSessionId)
      this.messagesMap[this.activeSessionId] = []
    },

    async deleteSession(sessionId: string) {
      if (this.activeSessionId === sessionId) this.stopStreaming()
      await bChatApi.deleteSession(sessionId)
      this.sessions = this.sessions.filter((s) => s.session_id !== sessionId)
      delete this.messagesMap[sessionId]
      if (this.activeSessionId === sessionId) {
        this.activeSessionId = this.sessions[0]?.session_id ?? null
        if (this.activeSessionId) await this.selectSession(this.activeSessionId)
      }
    },

    stopStreaming() {
      if (this.abortController) {
        this.abortController.abort()
        this.abortController = null
      }
      if (this.activeSessionId) {
        const list = this.messagesMap[this.activeSessionId] ?? []
        const last = list[list.length - 1]
        if (last && last.role === 'assistant' && last.isStreaming) {
          last.isStreaming = false
          last.isChecking = false
          last.stageText = ''
          last.interrupted = true
        }
      }
      this.streamStatus = 'idle'
    },

    async sendQuery(rawQuery: string, options?: { strictVerify?: boolean }) {
      const query = rawQuery.trim()
      if (!query || this.isBusy) return

      let sessionId = this.activeSessionId
      if (!sessionId) sessionId = await this.createSession()
      const list = (this.messagesMap[sessionId] = this.messagesMap[sessionId] ?? [])
      const strictVerify = Boolean(options?.strictVerify)

      if (!strictVerify) {
        list.push({
          message_id: `tmp_u_${Date.now()}`,
          session_id: sessionId,
          role: 'user',
          content: query,
        })
      }

      const aiMsg: ChatMessage = {
        message_id: `tmp_a_${Date.now()}`,
        session_id: sessionId,
        role: 'assistant',
        content: '',
        citations: [],
        isStreaming: true,
        stageText: strictVerify ? '正在基于来源严格重新核对...' : '正在检索知识库...',
        isChecking: false,
        origQuery: query,
        feedbackRating: null,
      }
      list.push(aiMsg)

      const controller = new AbortController()
      this.abortController = controller
      this.streamStatus = 'connecting'

      const token = getBToken()
      await streamChatCompletion({
        url: '/api/v1/b/chat/completions',
        headers: token ? { Authorization: `Bearer ${token}` } : {},
        signal: controller.signal,
        body: {
          session_id: sessionId,
          query,
          visibility_filter: this.visibilityFilter,
          destination_path: this.selectedDestPath,
          category: this.selectedCategory,
          web_search_enabled: this.webSearchEnabled,
          strict_verify: strictVerify,
        },
        callbacks: {
          onUnauthorized: handleBUnauthorized,
          onStatus: (p) => {
            if (p.stage === 'checking') {
              this.streamStatus = 'checking'
              aiMsg.isChecking = true
              aiMsg.stageText = p.message
            } else {
              this.streamStatus = 'streaming'
              aiMsg.stageText = p.message
            }
          },
          onMeta: (p) => {
            this.streamStatus = 'streaming'
            aiMsg.message_id = p.message_id
            aiMsg.session_id = p.session_id
            aiMsg.intent = p.intent
            aiMsg.source_type = p.source_type
            aiMsg.citations = p.citations ?? []
            aiMsg.stageText = ''
            const citKeys = (p.citations ?? []).flatMap((c) => c.image_keys ?? [])
            void this.signMissingImages(citKeys)
          },
          onDelta: (p) => {
            this.streamStatus = 'streaming'
            aiMsg.stageText = ''
            aiMsg.content += p.content
          },
          onDone: (p) => {
            aiMsg.message_id = p.message_id
            aiMsg.latency_ms = p.latency_ms
            aiMsg.self_check_passed = p.self_check_passed
            aiMsg.verification_warning = p.verification_warning
            aiMsg.isStreaming = false
            aiMsg.isChecking = false
            aiMsg.stageText = ''
            this.streamStatus = 'idle'
            this.abortController = null
            void this.signMissingImages(extractImageKeysFromMarkdown(aiMsg.content))
            void this.loadSessions()
          },
          onError: (p) => {
            aiMsg.isStreaming = false
            aiMsg.isChecking = false
            aiMsg.stageText = ''
            aiMsg.errorMsg = p.message || '服务暂时不可用'
            this.streamStatus = 'error'
            this.abortController = null
          },
        },
      })
    },
  },
})
