/**
 * M11 B 端 HTTP 客户端与全量业务 API 封装模块（鉴权、账号、内部问答、文档、反馈、字典）。
 *
 * 所属模块：M11 B 端后台（API 层，对应 docs/specs/M11 §3.6）
 * 核心职责：
 *   - 统一注入 `Authorization: Bearer <JWT>`，401/40101 触发单飞登出跳转防止并发多次弹窗。
 *   - 完整封装 B 端 6 大领域接口与文件流下载、图片批量签名（支持 `online` 与 `admin_preview`）。
 */

import { ElMessage } from 'element-plus'
import {
  batchSignImageUrls,
  createHttpClient,
  ErrorCode,
  requestData,
  type CategoryCode,
  type CategoryTagItem,
  type ChatMessage,
  type DestinationNode,
  type FeedbackSubmitReq,
  type FeedbackSubmitResp,
  type PageData,
  type SessionItem,
} from '@travel-kb/shared'
import type {
  BatchUploadResp,
  DocChunkItem,
  DocGraphTriple,
  DocImageItem,
  DocItem,
  DocUploadResp,
  DocVersionItem,
  FeedbackDetailResp,
  FeedbackListItem,
  FeedbackStatsResp,
  LoginResp,
  MaintenanceOperation,
  MaintenanceReport,
  MaintenanceRequest,
  UserInfo,
  UserRole,
} from '@/types/admin'

/** 上传进度事件结构（与 Axios `AxiosProgressEvent` 兼容，避免在子包直接依赖 axios）。 */
export interface UploadProgressEvent {
  loaded: number
  total?: number
}

/** 文件上传请求可选参数，透传 Axios 真实上传进度与取消信号。 */
export interface UploadRequestOptions {
  onUploadProgress?: (event: UploadProgressEvent) => void
  signal?: AbortSignal
  /** 为 true 时不触发全局错误弹窗，由上传进度面板内联展示错误原因。 */
  silentError?: boolean
}

const TOKEN_STORAGE_KEY = 'tk_b_token'
let unauthorizedRedirecting = false

export function getBToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_STORAGE_KEY)
  } catch {
    return null
  }
}

export function setBToken(token: string | null): void {
  try {
    if (token) localStorage.setItem(TOKEN_STORAGE_KEY, token)
    else localStorage.removeItem(TOKEN_STORAGE_KEY)
  } catch {
    // 忽略
  }
}

export function handleBUnauthorized(): void {
  setBToken(null)
  if (unauthorizedRedirecting) return
  unauthorizedRedirecting = true
  ElMessage.warning('登录状态已失效，请重新登录')
  if (!window.location.pathname.endsWith('/login')) {
    window.location.href = '/b/login'
  }
  setTimeout(() => {
    unauthorizedRedirecting = false
  }, 1500)
}

export const bHttp = createHttpClient({
  baseURL: '/api/v1',
  timeout: 60000,
  getToken: getBToken,
  onUnauthorized: handleBUnauthorized,
  onErrorToast: (err) => {
    if (err.code === ErrorCode.ROLE_FORBIDDEN) {
      ElMessage.error('当前角色权限不足，无法执行此操作')
    } else if (err.code === ErrorCode.DOC_LOCKED) {
      ElMessage.warning('该文档正在解析或版本替换中，请稍后再试')
    } else {
      ElMessage.error(err.message || '请求失败')
    }
  },
})

/**
 * 静默 HTTP 客户端：与 `bHttp` 共享 JWT 鉴权与 401 处理，但不自动弹出全局 Toast，
 * 专用于后台任务轮询及上传进度面板的内联错误展示，避免网络抖动时反复弹窗打断操作。
 */
export const bSilentHttp = createHttpClient({
  baseURL: '/api/v1',
  timeout: 60000,
  getToken: getBToken,
  onUnauthorized: handleBUnauthorized,
})

export const bAuthApi = {
  login: (username: string, password: string) =>
    requestData<LoginResp>(bHttp, { url: '/b/auth/login', method: 'POST', data: { username, password } }),
  logout: () => requestData<unknown>(bHttp, { url: '/b/auth/logout', method: 'POST' }),
  me: () => requestData<UserInfo>(bHttp, { url: '/b/auth/me', method: 'GET' }),
  changePassword: (old_password: string, new_password: string) =>
    requestData<unknown>(bHttp, {
      url: '/b/auth/password',
      method: 'PUT',
      data: { old_password, new_password },
    }),
}

export const bUsersApi = {
  list: (params?: { keyword?: string; role?: UserRole; page?: number; page_size?: number }) =>
    requestData<PageData<UserInfo>>(bHttp, { url: '/b/users', method: 'GET', params }),
  create: (data: { username: string; display_name: string; password: string; role: UserRole }) =>
    requestData<UserInfo>(bHttp, { url: '/b/users', method: 'POST', data }),
  update: (id: number, data: { display_name?: string; role?: UserRole }) =>
    requestData<UserInfo>(bHttp, { url: `/b/users/${id}`, method: 'PUT', data }),
  setStatus: (id: number, status: number) =>
    requestData<unknown>(bHttp, { url: `/b/users/${id}/status`, method: 'PATCH', data: { status } }),
  resetPassword: (id: number, new_password: string) =>
    requestData<unknown>(bHttp, {
      url: `/b/users/${id}/reset-password`,
      method: 'POST',
      data: { new_password },
    }),
}

export const bChatApi = {
  createSession: (payload?: { default_destination_path?: string | null; default_category?: CategoryCode | null }) =>
    requestData<SessionItem>(bHttp, { url: '/b/chat/sessions', method: 'POST', data: payload ?? {} }),
  listSessions: (page = 1, pageSize = 50) =>
    requestData<PageData<SessionItem>>(bHttp, {
      url: '/b/chat/sessions',
      method: 'GET',
      params: { page, page_size: pageSize },
    }),
  clearSession: (sessionId: string) =>
    requestData<unknown>(bHttp, { url: `/b/chat/sessions/${encodeURIComponent(sessionId)}/clear`, method: 'POST' }),
  deleteSession: (sessionId: string) =>
    requestData<unknown>(bHttp, { url: `/b/chat/sessions/${encodeURIComponent(sessionId)}`, method: 'DELETE' }),
  listMessages: (sessionId: string, page = 1, pageSize = 100) =>
    requestData<PageData<ChatMessage>>(bHttp, {
      url: `/b/chat/sessions/${encodeURIComponent(sessionId)}/messages`,
      method: 'GET',
      params: { page, page_size: pageSize },
    }),
}

/** M03 管理员维护任务，轮询时固定 job_id，避免被另一位管理员的任务覆盖。 */
export const maintenanceApi = {
  start: (operation: MaintenanceOperation, data: MaintenanceRequest) =>
    requestData<MaintenanceReport>(bHttp, { url: `/b/maintenance/${operation}`, method: 'POST', data }),
  report: (operation: MaintenanceOperation, job_id?: string) =>
    requestData<MaintenanceReport | null>(bHttp, {
      url: `/b/maintenance/${operation}`, method: 'GET', params: { job_id },
    }),
}

export const bDocsApi = {
  list: (params: Record<string, unknown>, options?: { silent?: boolean }) =>
    requestData<PageData<DocItem>>(options?.silent ? bSilentHttp : bHttp, {
      url: '/b/documents',
      method: 'GET',
      params,
    }),
  detail: (id: number, options?: { silent?: boolean }) =>
    requestData<DocItem>(options?.silent ? bSilentHttp : bHttp, {
      url: `/b/documents/${id}`,
      method: 'GET',
    }),
  uploadSingle: (formData: FormData, options?: UploadRequestOptions) =>
    requestData<DocUploadResp>(options?.silentError ? bSilentHttp : bHttp, {
      url: '/b/documents',
      method: 'POST',
      data: formData,
      timeout: 300000,
      headers: { 'Content-Type': 'multipart/form-data' },
      onUploadProgress: options?.onUploadProgress,
      signal: options?.signal,
    }),
  uploadBatch: (formData: FormData, options?: UploadRequestOptions) =>
    requestData<BatchUploadResp>(options?.silentError ? bSilentHttp : bHttp, {
      url: '/b/documents/batch',
      method: 'POST',
      data: formData,
      timeout: 300000,
      headers: { 'Content-Type': 'multipart/form-data' },
      onUploadProgress: options?.onUploadProgress,
      signal: options?.signal,
    }),
  uploadNewVersion: (id: number, formData: FormData, options?: UploadRequestOptions) =>
    requestData<DocVersionItem>(options?.silentError ? bSilentHttp : bHttp, {
      url: `/b/documents/${id}/versions`,
      method: 'POST',
      data: formData,
      timeout: 300000,
      headers: { 'Content-Type': 'multipart/form-data' },
      onUploadProgress: options?.onUploadProgress,
      signal: options?.signal,
    }),
  updateMeta: (id: number, data: Record<string, unknown>) =>
    requestData<DocItem>(bHttp, { url: `/b/documents/${id}`, method: 'PUT', data }),
  toggleStatus: (id: number, is_enabled: boolean) =>
    requestData<unknown>(bHttp, { url: `/b/documents/${id}/status`, method: 'PATCH', data: { is_enabled } }),
  retry: (id: number, version?: number, options?: { silent?: boolean }) =>
    requestData<DocVersionItem>(options?.silent ? bSilentHttp : bHttp, {
      url: `/b/documents/${id}/retry`,
      method: 'POST',
      data: version != null ? { version } : undefined,
    }),
  remove: (id: number) => requestData<unknown>(bHttp, { url: `/b/documents/${id}`, method: 'DELETE' }),
  getMarkdown: (id: number) =>
    requestData<{ doc_id: number; version: number; content: string; truncated: boolean; image_url_map: Record<string, string> }>(bHttp, {
      url: `/b/documents/${id}/markdown`,
      method: 'GET',
    }),
  getChunks: (id: number, page = 1, pageSize = 50) =>
    requestData<PageData<DocChunkItem>>(bHttp, {
      url: `/b/documents/${id}/chunks`,
      method: 'GET',
      params: { page, page_size: pageSize },
    }),
  getImages: (id: number) =>
    requestData<Array<DocImageItem & { url?: string }>>(bHttp, { url: `/b/documents/${id}/images`, method: 'GET' }),
  getGraph: (id: number) =>
    requestData<{
      doc_id: number
      version: number
      nodes: Array<{ uid: string; name: string; label: string }>
      edges: Array<{ source: string; target: string; type: string; desc: string; is_enabled: boolean }>
    }>(bHttp, { url: `/b/documents/${id}/graph`, method: 'GET' }),
  getVersions: (id: number, options?: { silent?: boolean }) =>
    requestData<DocVersionItem[]>(options?.silent ? bSilentHttp : bHttp, {
      url: `/b/documents/${id}/versions`,
      method: 'GET',
    }),
  downloadFile: async (id: number, type: 'raw' | 'md', filename: string) => {
    const resp = await bHttp.get(`/b/documents/${id}/download`, {
      params: { type },
      responseType: 'blob',
    })
    const url = URL.createObjectURL(resp.data as Blob)
    const a = document.createElement('a')
    a.href = url
    a.download = filename
    a.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  },
}

export const bFeedbackApi = {
  submit: (payload: FeedbackSubmitReq) =>
    requestData<FeedbackSubmitResp>(bHttp, { url: '/b/feedback', method: 'POST', data: payload }),
  stats: (days: 7 | 30 = 7, clientType?: string, gapTopN = 10) =>
    requestData<FeedbackStatsResp>(bHttp, {
      url: '/b/feedback/stats',
      method: 'GET',
      params: { days, client_type: clientType || undefined, gap_top_n: gapTopN },
    }),
  list: (params: Record<string, unknown>) =>
    requestData<PageData<FeedbackListItem>>(bHttp, { url: '/b/feedback', method: 'GET', params }),
  detail: (id: number) =>
    requestData<FeedbackDetailResp>(bHttp, { url: `/b/feedback/${id}`, method: 'GET' }),
  handle: (id: number, status: 'resolved' | 'ignored' | 'pending', handle_note?: string) =>
    requestData<unknown>(bHttp, {
      url: `/b/feedback/${id}/handle`,
      method: 'PATCH',
      data: { status, handle_note },
    }),
}

export const bDictApi = {
  getDestinationsTree: () =>
    requestData<DestinationNode[]>(bHttp, { url: '/b/dict/destinations/tree', method: 'GET' }),
  createDestination: (data: {
    name: string
    parent_id: number | null
    level: 'province' | 'city' | 'scenic'
    aliases?: string[]
    sort_order?: number
    is_enabled?: boolean
  }) => requestData<DestinationNode>(bHttp, { url: '/b/dict/destinations', method: 'POST', data }),
  updateDestination: (
    id: number,
    data: { name?: string; aliases?: string[]; sort_order?: number; is_enabled?: boolean }
  ) => requestData<DestinationNode>(bHttp, { url: `/b/dict/destinations/${id}`, method: 'PUT', data }),
  deleteDestination: (id: number) =>
    requestData<unknown>(bHttp, { url: `/b/dict/destinations/${id}`, method: 'DELETE' }),
  listCategoryTags: async (category?: CategoryCode): Promise<CategoryTagItem[]> => {
    const groups = await requestData<Array<{ code: CategoryCode; name: string; tags: CategoryTagItem[] }>>(bHttp, {
      url: '/b/dict/categories',
      method: 'GET',
      params: { include_disabled: true },
    })
    if (!category) {
      return (groups ?? []).flatMap((g) => g.tags ?? [])
    }
    const target = (groups ?? []).find((g) => g.code === category)
    return target?.tags ?? []
  },
  createCategoryTag: (data: { category: CategoryCode; tag_name: string; sort_order?: number }) =>
    requestData<CategoryTagItem>(bHttp, { url: '/b/dict/category-tags', method: 'POST', data }),
  updateCategoryTag: (id: number, data: { tag_name?: string; sort_order?: number; is_enabled?: boolean }) =>
    requestData<CategoryTagItem>(bHttp, { url: `/b/dict/category-tags/${id}`, method: 'PUT', data }),
  deleteCategoryTag: (id: number) =>
    requestData<unknown>(bHttp, { url: `/b/dict/category-tags/${id}`, method: 'DELETE' }),
}

export function signBImages(imageKeys: string[], purpose: 'online' | 'admin_preview' = 'online') {
  return batchSignImageUrls(bHttp, imageKeys, purpose)
}
