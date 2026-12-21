/**
 * M10 C 端 Pinia 状态管理模块（D2 访客/会话解耦 + SSE 流式问答状态机）。
 *
 * 所属模块：M10 C 端前台（Store 层，对应 docs/specs/M10 §2.1 & §3.4）
 * 核心职责：
 *   - 持久化匿名访客凭证 `visitorId`、本地聊天会话 ID 列表（上限 50 个）与默认开启的 `webSearchEnabled`。
 *   - 驱动 SSE 流式问答（`status* → meta → delta* → status(checking)? → done`）、中断取消、
 *     非阻塞自校验重核（`strict_verify: true`）与关闭联网拒答一键重试。
 * 核心对外导出：
 *   - `useCChatStore`
 */

import { defineStore } from 'pinia'
import {
  streamChatCompletion,
  type CategoryCode,
  type ChatMessage,
  type DestinationNode,
  type SessionItem,
} from '@travel-kb/shared'
import { cChatApi, cDictApi, getVisitorId, saveVisitorId } from '@/api/cApi'

const SESSION_IDS_KEY = 'tk_c_session_ids'
const WEB_SEARCH_KEY = 'tk_c_web_search'
const MAX_LOCAL_SESSIONS = 50

function readStoredSessionIds(): string[] {
  try {
    const raw = localStorage.getItem(SESSION_IDS_KEY)
    const parsed = raw ? JSON.parse(raw) : []
    return Array.isArray(parsed) ? parsed.filter((x): x is string => typeof x === 'string').slice(0, MAX_LOCAL_SESSIONS) : []
  } catch {
    return []
  }
}

function writeStoredSessionIds(ids: string[]): void {
  try {
    localStorage.setItem(SESSION_IDS_KEY, JSON.stringify(ids.slice(0, MAX_LOCAL_SESSIONS)))
  } catch {
    // 忽略存储不可用异常
  }
}

function readStoredWebSearch(): boolean {
  try {
    const raw = localStorage.getItem(WEB_SEARCH_KEY)
    return raw === null ? true : raw === 'true'
  } catch {
    return true
  }
}

export const useCChatStore = defineStore('cChat', {
  state: () => ({
    destinations: [] as DestinationNode[],
    sessions: [] as SessionItem[],
    sessionIds: readStoredSessionIds(),
    activeSessionId: null as string | null,
    messagesMap: {} as Record<string, ChatMessage[]>,
    selectedDestPath: null as string | null,
    selectedCategory: null as CategoryCode | null,
    webSearchEnabled: readStoredWebSearch(),
    streamStatus: 'idle' as 'idle' | 'connecting' | 'streaming' | 'checking' | 'error',
    abortController: null as AbortController | null,
  }),

  getters: {
    activeMessages(state): ChatMessage[] {
      if (!state.activeSessionId) return []
      return state.messagesMap[state.activeSessionId] ?? []
    },
    isBusy(state): boolean {
      return state.streamStatus !== 'idle' && state.streamStatus !== 'error'
    },
  },

  actions: {
    async init() {
      await Promise.allSettled([this.loadDestinations(), this.loadSessions()])
    },

    async loadDestinations() {
      try {
        this.destinations = await cDictApi.getDestinationsTree()
      } catch {
        // 字典失败时降级隐藏目的地级联，不阻断问答主流程
        this.destinations = []
      }
    },

    async loadSessions() {
      if (this.sessionIds.length === 0) {
        this.sessions = []
        return
      }
      try {
        const res = await cChatApi.listSessions(this.sessionIds)
        this.sessions = res.items ?? []
        this.sessionIds = this.sessions.map((s) => s.session_id)
        writeStoredSessionIds(this.sessionIds)
      } catch {
        this.sessions = []
      }
    },

    setWebSearchEnabled(enabled: boolean) {
      this.webSearchEnabled = enabled
      try {
        localStorage.setItem(WEB_SEARCH_KEY, String(enabled))
      } catch {
        // 忽略
      }
    },

    async createNewSession(): Promise<string> {
      this.stopStreaming()
      const sess = await cChatApi.createSession({
        default_destination_path: this.selectedDestPath,
        default_category: this.selectedCategory,
      })
      this.sessions.unshift(sess)
      this.sessionIds = [sess.session_id, ...this.sessionIds.filter((id) => id !== sess.session_id)].slice(
        0,
        MAX_LOCAL_SESSIONS
      )
      writeStoredSessionIds(this.sessionIds)
      this.activeSessionId = sess.session_id
      this.messagesMap[sess.session_id] = []
      return sess.session_id
    },

    async selectSession(sessionId: string) {
      this.stopStreaming()
      this.activeSessionId = sessionId
      try {
        const page = await cChatApi.listMessages(sessionId, 1, 100)
        this.messagesMap[sessionId] = page.items ?? []
      } catch {
        this.messagesMap[sessionId] = this.messagesMap[sessionId] ?? []
      }
    },

    async clearActiveSession() {
      if (!this.activeSessionId) return
      this.stopStreaming()
      await cChatApi.clearSession(this.activeSessionId)
      this.messagesMap[this.activeSessionId] = []
    },

    async deleteSession(sessionId: string) {
      if (this.activeSessionId === sessionId) {
        this.stopStreaming()
      }
      await cChatApi.deleteSession(sessionId)
      this.sessions = this.sessions.filter((s) => s.session_id !== sessionId)
      this.sessionIds = this.sessionIds.filter((id) => id !== sessionId)
      writeStoredSessionIds(this.sessionIds)
      delete this.messagesMap[sessionId]
      if (this.activeSessionId === sessionId) {
        this.activeSessionId = this.sessions[0]?.session_id ?? null
        if (this.activeSessionId) {
          await this.selectSession(this.activeSessionId)
        }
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
      if (!sessionId) {
        sessionId = await this.createNewSession()
      }

      const list = (this.messagesMap[sessionId] = this.messagesMap[sessionId] ?? [])
      const strictVerify = Boolean(options?.strictVerify)
      const webEnabledAtSend = this.webSearchEnabled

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
        stageText: strictVerify ? '正在基于来源严格重新核对...' : '正在连接掌柜智库...',
        isChecking: false,
        origQuery: query,
        webSearchDisabledAtSend: !webEnabledAtSend,
        feedbackRating: null,
      }
      list.push(aiMsg)

      const controller = new AbortController()
      this.abortController = controller
      this.streamStatus = 'connecting'

      const headers: Record<string, string> = {}
      const visitorId = getVisitorId()
      if (visitorId) headers['X-Session-Id'] = visitorId

      await streamChatCompletion({
        url: '/api/v1/c/chat/completions',
        headers,
        signal: controller.signal,
        body: {
          session_id: sessionId,
          query,
          destination_path: this.selectedDestPath,
          category: this.selectedCategory,
          web_search_enabled: webEnabledAtSend,
          strict_verify: strictVerify,
        },
        callbacks: {
          onVisitorIdIssued: saveVisitorId,
          onStatus: (payload) => {
            if (payload.stage === 'checking') {
              this.streamStatus = 'checking'
              aiMsg.isChecking = true
              aiMsg.stageText = payload.message
            } else {
              this.streamStatus = 'streaming'
              aiMsg.stageText = payload.message
            }
          },
          onMeta: (payload) => {
            this.streamStatus = 'streaming'
            aiMsg.message_id = payload.message_id
            aiMsg.session_id = payload.session_id
            aiMsg.intent = payload.intent
            aiMsg.source_type = payload.source_type
            aiMsg.citations = payload.citations ?? []
            aiMsg.stageText = ''
          },
          onDelta: (payload) => {
            this.streamStatus = 'streaming'
            aiMsg.stageText = ''
            aiMsg.content += payload.content
          },
          onDone: (payload) => {
            aiMsg.message_id = payload.message_id
            aiMsg.latency_ms = payload.latency_ms
            aiMsg.self_check_passed = payload.self_check_passed
            aiMsg.verification_warning = payload.verification_warning
            aiMsg.isStreaming = false
            aiMsg.isChecking = false
            aiMsg.stageText = ''
            this.streamStatus = 'idle'
            this.abortController = null
            // 首轮结束后刷新会话列表，同步首次提问截取的前 20 字标题
            void this.loadSessions()
          },
          onError: (payload) => {
            aiMsg.isStreaming = false
            aiMsg.isChecking = false
            aiMsg.stageText = ''
            aiMsg.errorMsg = payload.message || '掌柜开小差了，请稍后重试'
            this.streamStatus = 'error'
            this.abortController = null
          },
        },
      })
    },
  },
})
