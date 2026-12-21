/**
 * 统一 Axios HTTP 客户端工厂模块。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared，对应 docs/specs/M10 & M11 §4）
 * 核心职责：
 *   - 按端侧注入鉴权请求头（C 端 `X-Session-Id` 匿名访客凭证；B 端 `Authorization: Bearer <JWT>`）。
 *   - 自动捕获服务端回传的 `X-Session-Id` 响应头并回调持久化（D2）。
 *   - 统一拆包 `ApiResponse<T>`（仅 `code === 0` 视为成功），将业务/网络异常标准化为 `ApiError`。
 * 核心对外导出：
 *   - `ApiError`
 *   - `createHttpClient`
 */

import axios, { type AxiosInstance, type AxiosRequestConfig } from 'axios'
import { ErrorCode, type ApiResponse } from '../types/common'

export class ApiError extends Error {
  code: number
  httpStatus?: number
  traceId?: string

  constructor(code: number, message: string, httpStatus?: number, traceId?: string) {
    super(message)
    this.name = 'ApiError'
    this.code = code
    this.httpStatus = httpStatus
    this.traceId = traceId
  }
}

export interface HttpClientOptions {
  baseURL?: string
  timeout?: number
  getToken?: () => string | null
  getVisitorId?: () => string | null
  onVisitorIdIssued?: (visitorId: string) => void
  onUnauthorized?: () => void
  onErrorToast?: (err: ApiError) => void
}

/**
 * 创建带双端鉴权拦截与统一错误拆包的 Axios 实例。
 */
export function createHttpClient(options: HttpClientOptions = {}): AxiosInstance {
  const client = axios.create({
    baseURL: options.baseURL ?? '/api/v1',
    timeout: options.timeout ?? 30000,
  })

  client.interceptors.request.use((config) => {
    const token = options.getToken?.()
    if (token) {
      config.headers.Authorization = `Bearer ${token}`
    }
    const visitorId = options.getVisitorId?.()
    if (visitorId) {
      config.headers['X-Session-Id'] = visitorId
    }
    return config
  })

  client.interceptors.response.use(
    (response) => {
      // D2：捕获服务端首次自动签发的匿名访客凭证
      const issuedVisitorId = response.headers?.['x-session-id']
      if (typeof issuedVisitorId === 'string' && issuedVisitorId.trim()) {
        options.onVisitorIdIssued?.(issuedVisitorId.trim())
      }

      // 二进制流（如文件下载 / 图片 Blob）直接透传
      if (response.config.responseType === 'blob' || response.config.responseType === 'arraybuffer') {
        return response
      }

      const body = response.data as ApiResponse<unknown>
      if (body && typeof body.code === 'number') {
        if (body.code === ErrorCode.OK) {
          return body.data as never
        }
        const err = new ApiError(body.code, body.message || '请求失败', response.status, body.trace_id)
        if (body.code === ErrorCode.UNAUTHORIZED) {
          options.onUnauthorized?.()
        } else {
          options.onErrorToast?.(err)
        }
        return Promise.reject(err)
      }
      return response.data
    },
    (error) => {
      const status: number | undefined = error?.response?.status
      const body = error?.response?.data as Partial<ApiResponse<unknown>> | undefined
      const code = typeof body?.code === 'number' ? body.code : status ? status * 100 + 1 : ErrorCode.INTERNAL_ERROR
      const message = body?.message || error?.message || '网络请求异常，请稍后重试'
      const apiErr = new ApiError(code, message, status, body?.trace_id)

      if (status === 401 || code === ErrorCode.UNAUTHORIZED) {
        options.onUnauthorized?.()
      } else {
        options.onErrorToast?.(apiErr)
      }
      return Promise.reject(apiErr)
    }
  )

  return client
}

/**
 * 强类型请求辅助函数（配合拆包后的 AxiosInstance 消除类型断言样板）。
 */
export function requestData<T>(client: AxiosInstance, config: AxiosRequestConfig): Promise<T> {
  return client.request(config) as unknown as Promise<T>
}
