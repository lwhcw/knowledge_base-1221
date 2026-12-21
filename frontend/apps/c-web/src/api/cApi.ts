/**
 * M10 C 端 HTTP 客户端与全量 API 封装模块。
 *
 * 所属模块：M10 C 端前台（API 层，对应 docs/specs/M10 §3.8）
 * 核心职责：
 *   - 封装 `/api/v1/c/dict/*`、`/api/v1/c/chat/*` 与 `/api/v1/c/feedback` 接口。
 *   - 全程自动附带 `X-Session-Id`（匿名访客凭证 `visitorId`）并捕获服务端首次签发的访客 ID（D2）。
 * 核心对外导出：
 *   - `getVisitorId`、`saveVisitorId`
 *   - `cDictApi`、`cChatApi`、`cFeedbackApi`
 */

import { ElMessage } from 'element-plus'
import {
  createHttpClient,
  requestData,
  type CategoryCode,
  type CategoryWithTags,
  type ChatMessage,
  type DestinationNode,
  type FeedbackSubmitReq,
  type FeedbackSubmitResp,
  type PageData,
  type SessionItem,
} from '@travel-kb/shared'

const VISITOR_STORAGE_KEY = 'tk_c_visitor_id'
let memoryVisitorId: string | null = null

export function getVisitorId(): string | null {
  try {
    return localStorage.getItem(VISITOR_STORAGE_KEY) || memoryVisitorId
  } catch {
    return memoryVisitorId
  }
}

export function saveVisitorId(id: string): void {
  memoryVisitorId = id
  try {
    localStorage.setItem(VISITOR_STORAGE_KEY, id)
  } catch {
    // 浏览器禁用 localStorage 时自动降级内存态
  }
}

export const cHttp = createHttpClient({
  baseURL: '/api/v1',
  getVisitorId,
  onVisitorIdIssued: saveVisitorId,
  onErrorToast: (err) => {
    ElMessage.error(err.message || '请求失败，请稍后重试')
  },
})

export const cDictApi = {
  getDestinationsTree: () =>
    requestData<DestinationNode[]>(cHttp, {
      url: '/c/dict/destinations/tree',
      method: 'GET',
    }),
  getCategories: () =>
    requestData<CategoryWithTags[]>(cHttp, {
      url: '/c/dict/categories',
      method: 'GET',
    }),
}

export const cChatApi = {
  createSession: (payload?: {
    default_destination_path?: string | null
    default_category?: CategoryCode | null
  }) =>
    requestData<SessionItem>(cHttp, {
      url: '/c/chat/sessions',
      method: 'POST',
      data: payload ?? {},
    }),

  listSessions: (sessionIds: string[]) =>
    requestData<{ items: SessionItem[]; total: number }>(cHttp, {
      url: '/c/chat/sessions',
      method: 'GET',
      params: { session_ids: sessionIds.join(',') },
    }),

  patchSession: (
    sessionId: string,
    payload: {
      title?: string
      default_destination_path?: string | null
      default_category?: CategoryCode | null
    }
  ) =>
    requestData<SessionItem>(cHttp, {
      url: `/c/chat/sessions/${encodeURIComponent(sessionId)}`,
      method: 'PATCH',
      data: payload,
    }),

  clearSession: (sessionId: string) =>
    requestData<{ session_id: string; cleared: boolean }>(cHttp, {
      url: `/c/chat/sessions/${encodeURIComponent(sessionId)}/clear`,
      method: 'POST',
    }),

  deleteSession: (sessionId: string) =>
    requestData<{ session_id: string; deleted: boolean }>(cHttp, {
      url: `/c/chat/sessions/${encodeURIComponent(sessionId)}`,
      method: 'DELETE',
    }),

  listMessages: (sessionId: string, page = 1, pageSize = 50) =>
    requestData<PageData<ChatMessage>>(cHttp, {
      url: `/c/chat/sessions/${encodeURIComponent(sessionId)}/messages`,
      method: 'GET',
      params: { page, page_size: pageSize },
    }),
}

export const cFeedbackApi = {
  submit: (payload: FeedbackSubmitReq) =>
    requestData<FeedbackSubmitResp>(cHttp, {
      url: '/c/feedback',
      method: 'POST',
      data: payload,
    }),
}
