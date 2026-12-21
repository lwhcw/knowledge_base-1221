/**
 * 问答、会话、引用溯源、SSE 事件与自反馈共享类型模块。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared，对应 docs/specs/M05 / M06 / M08）
 * 核心职责：
 *   - 精确映射后端 SSE 5 类事件（status/meta/delta/done/error）、引用卡片（含 D3 失效态）、
 *     会话与消息对象及反馈提交请求/响应。
 * 核心对外导出：
 *   - `SessionItem`、`CitationItem`、`ChatMessage`
 *   - `SSEStatusPayload`、`SSEMetaPayload`、`SSEDeltaPayload`、`SSEDonePayload`、`SSEErrorPayload`
 *   - `FeedbackSubmitReq`、`FeedbackSubmitResp`
 */

import type { CategoryCode, ReasonTagCode, Visibility } from './common'

export type IntentType = 'chitchat' | 'travel_qa' | 'realtime'
export type SourceType = 'kb' | 'web' | 'hybrid' | 'none'

export interface SessionItem {
  session_id: string
  title: string
  default_destination_path: string | null
  default_category: CategoryCode | null
  message_count: number
  created_at: string
  updated_at: string
}

export interface CitationItem {
  index: number
  source: 'kb' | 'web'
  /** D3 历史消息实时核验失效标识：为 true 时隐藏原文与图片，展示「来源资料已更新或下架」 */
  expired_or_withdrawn?: boolean
  notice?: string
  // 知识库来源字段
  doc_id?: number
  version?: number
  doc_title?: string
  visibility?: Visibility
  category?: CategoryCode | string
  destination_path?: string
  section_title?: string
  chunk_id?: string
  image_keys?: string[]
  // 联网来源字段
  title?: string
  url?: string
  domain?: string
  published_at?: string | null
  // 公共字段
  snippet?: string
  score?: number | null
}

export interface GraphContextItem {
  text: string
  doc_id?: number
  version?: number
  visibility?: Visibility
}

export interface ChatMessage {
  message_id: string
  session_id: string
  role: 'user' | 'assistant'
  content: string
  effective_scope?: string[]
  intent?: IntentType | null
  source_type?: SourceType | null
  citations?: CitationItem[]
  graph_context?: GraphContextItem[]
  self_check_passed?: boolean | null
  verification_warning?: string | null
  latency_ms?: number | null
  created_at?: string
  // 前端运行期扩展字段（非后端落库）
  isStreaming?: boolean
  stageText?: string
  isChecking?: boolean
  interrupted?: boolean
  errorMsg?: string | null
  origQuery?: string
  webSearchDisabledAtSend?: boolean
  feedbackRating?: 'up' | 'down' | null
}

export interface SSEStatusPayload {
  stage: 'routing' | 'retrieving' | 'web_searching' | 'generating' | 'checking'
  message: string
}

export interface SSEMetaPayload {
  message_id: string
  session_id: string
  intent: IntentType
  source_type: SourceType
  citations: CitationItem[]
}

export interface SSEDeltaPayload {
  content: string
}

export interface SSEDonePayload {
  message_id: string
  latency_ms: number
  self_check_passed: boolean
  verification_warning: string | null
}

export interface SSEErrorPayload {
  code: number
  message: string
  trace_id: string
}

export interface FeedbackSubmitReq {
  message_id: string
  rating: 'up' | 'down'
  reason_tags?: ReasonTagCode[]
  comment?: string
}

export interface FeedbackSubmitResp {
  id: number
  message_id: string
  rating: 'up' | 'down'
  reason_tags: string[] | null
  comment: string | null
  status: 'pending' | 'resolved' | 'ignored'
  updated_at: string
}
