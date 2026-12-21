/**
 * 跨端通用 SSE 流式问答客户端模块（基于 fetch + ReadableStream + AbortController）。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared，对应红线 4 与 docs/specs/M10 & M11 §4.1）
 * 核心职责：
 *   - 替代原生 EventSource（支持 POST Body 与自定义 X-Session-Id / Authorization Header）。
 *   - 严格解析 `status* → meta → delta* → status(checking)? → done` 时序，保证同一流内
 *     `done` 与 `error` 严格互斥；建流前非 200 状态按统一 JSON 错误体触发 `onError`。
 *   - 支持 `AbortController.abort()` 干净中断（不误报异常弹窗）。
 * 核心对外导出：
 *   - `SSEStreamCallbacks`
 *   - `streamChatCompletion`
 */

import type {
  SSEDonePayload,
  SSEDeltaPayload,
  SSEErrorPayload,
  SSEMetaPayload,
  SSEStatusPayload,
} from '../types/chat'
import { ErrorCode } from '../types/common'

export interface SSEStreamCallbacks {
  onVisitorIdIssued?: (visitorId: string) => void
  onStatus?: (payload: SSEStatusPayload) => void
  onMeta?: (payload: SSEMetaPayload) => void
  onDelta?: (payload: SSEDeltaPayload) => void
  onDone?: (payload: SSEDonePayload) => void
  onError?: (payload: SSEErrorPayload, httpStatus?: number) => void
  onUnauthorized?: () => void
}

export interface StreamChatOptions {
  url: string
  body: Record<string, unknown>
  headers?: Record<string, string>
  signal?: AbortSignal
  callbacks: SSEStreamCallbacks
}

/**
 * 发起 POST SSE 流式问答请求并逐帧分发事件回调。
 */
export async function streamChatCompletion(options: StreamChatOptions): Promise<void> {
  const { url, body, headers = {}, signal, callbacks } = options
  let terminated = false

  try {
    const response = await fetch(url, {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        Accept: 'text/event-stream',
        ...headers,
      },
      body: JSON.stringify(body),
      signal,
    })

    // D2：若服务端首次自动签发访客凭证，立即同步给调用方
    const issuedVisitorId = response.headers.get('X-Session-Id')
    if (issuedVisitorId && issuedVisitorId.trim()) {
      callbacks.onVisitorIdIssued?.(issuedVisitorId.trim())
    }

    // 建流前失败：直接按统一 JSON 响应体解析业务错误
    if (!response.ok) {
      let code: number = ErrorCode.INTERNAL_ERROR
      let message = `请求失败 (${response.status})`
      let traceId = ''
      try {
        const errJson = await response.json()
        if (typeof errJson?.code === 'number') code = errJson.code
        if (typeof errJson?.message === 'string') message = errJson.message
        if (typeof errJson?.trace_id === 'string') traceId = errJson.trace_id
      } catch {
        // 非 JSON 错误体保留默认文案
      }
      if (response.status === 401 || code === ErrorCode.UNAUTHORIZED) {
        callbacks.onUnauthorized?.()
      }
      terminated = true
      callbacks.onError?.({ code, message, trace_id: traceId }, response.status)
      return
    }

    if (!response.body) {
      terminated = true
      callbacks.onError?.({ code: ErrorCode.INTERNAL_ERROR, message: '服务端未返回流式响应体', trace_id: '' })
      return
    }

    const reader = response.body.getReader()
    const decoder = new TextDecoder('utf-8')
    let buffer = ''

    const processFrame = (rawFrame: string) => {
      if (terminated) return
      const lines = rawFrame.split(/\r?\n/)
      let eventName = 'message'
      const dataLines: string[] = []
      for (const line of lines) {
        if (line.startsWith('event:')) {
          eventName = line.slice(6).trim()
        } else if (line.startsWith('data:')) {
          dataLines.push(line.slice(5).trimStart())
        }
      }
      if (dataLines.length === 0) return
      const dataStr = dataLines.join('\n')
      let parsed: unknown
      try {
        parsed = JSON.parse(dataStr)
      } catch {
        // 单帧 JSON 畸形时不中断后续流
        return
      }

      if (eventName === 'status') {
        callbacks.onStatus?.(parsed as SSEStatusPayload)
      } else if (eventName === 'meta') {
        callbacks.onMeta?.(parsed as SSEMetaPayload)
      } else if (eventName === 'delta') {
        callbacks.onDelta?.(parsed as SSEDeltaPayload)
      } else if (eventName === 'done') {
        // 红线 4：done 与 error 严格互斥，收到 done 后立即锁定终止态
        terminated = true
        callbacks.onDone?.(parsed as SSEDonePayload)
      } else if (eventName === 'error') {
        terminated = true
        callbacks.onError?.(parsed as SSEErrorPayload)
      }
    }

    while (true) {
      const { value, done } = await reader.read()
      if (done) break
      buffer += decoder.decode(value, { stream: true })
      const frames = buffer.split(/\r?\n\r?\n/)
      buffer = frames.pop() ?? ''
      for (const frame of frames) {
        if (frame.trim()) processFrame(frame)
      }
      if (terminated) {
        await reader.cancel().catch(() => {})
        break
      }
    }

    if (!terminated && buffer.trim()) {
      processFrame(buffer)
    }
  } catch (err: unknown) {
    // 主动中断（用户点击停止 / 切会话 / 组件销毁）视为正常结束，不弹窗报错
    if (err instanceof DOMException && err.name === 'AbortError') {
      return
    }
    if (!terminated) {
      terminated = true
      callbacks.onError?.({
        code: ErrorCode.MODEL_UPSTREAM_ERROR,
        message: err instanceof Error ? err.message : '网络连接中断，请稍后重试',
        trace_id: '',
      })
    }
  }
}
