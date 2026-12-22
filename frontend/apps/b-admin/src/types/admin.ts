/**
 * M11 B 端专属业务类型定义模块（认证、账号、文档管理、反馈看板）。
 *
 * 所属模块：M11 B 端后台（TypeScript 类型层，对应 docs/specs/M11 §2 & §3.6）
 */

import type { CategoryCode, ReasonTagCode, Visibility } from '@travel-kb/shared'

export type UserRole = 'admin' | 'editor' | 'staff'

export interface UserInfo {
  id: number
  username: string
  display_name: string
  role: UserRole
  status: number
  last_login_at?: string | null
  created_at?: string
}

export interface LoginResp {
  access_token: string
  token_type: string
  expires_in?: number
  user: UserInfo
}

export type DocParseStatus = 'pending' | 'processing' | 'ready' | 'failed'
export type DocVersionStatus = 'pending' | 'processing' | 'active' | 'archived' | 'failed'

export interface DocItem {
  id: number
  title: string
  destination_id: number
  destination_path: string
  category: CategoryCode
  tags: string[] | null
  visibility: Visibility
  valid_from: string
  valid_to: string | null
  current_version: number
  latest_version?: number
  latest_version_status?: DocVersionStatus | null
  file_ext: string
  file_size: number
  parse_status: DocParseStatus
  chunk_count?: number
  entity_count?: number
  image_count?: number
  error_msg?: string | null
  is_enabled: boolean
  effective_status?: 'active' | 'scheduled' | 'upcoming' | 'expired' | 'expiring_soon' | 'disabled'
  expiring_soon?: boolean
  days_to_expire?: number | null
  days_until_expire?: number | null
  remark?: string | null
  updated_by_name?: string | null
  created_at?: string
  updated_at?: string
}

/** 单文件上传响应 DTO（对应 backend/app/schemas/document.py DocumentUploadResp）。 */
export interface DocUploadResp {
  id: number
  title: string
  destination_id: number
  destination_path: string
  category: CategoryCode
  tags: string[] | null
  visibility: Visibility
  valid_from: string
  valid_to: string | null
  current_version: number
  parse_status: DocParseStatus
  is_enabled: boolean
  task_id: string
  created_at: string
}

/** 批量上传单项响应 DTO（对应 BatchUploadItemResult）。 */
export interface BatchUploadItemResult {
  file_name: string
  success: boolean
  doc_id?: number | null
  task_id?: string | null
  error_code: number
  error_msg?: string | null
}

/** 批量上传聚合响应 DTO（对应 BatchUploadResp）。 */
export interface BatchUploadResp {
  total: number
  succeeded: number
  failed: number
  results: BatchUploadItemResult[]
}

/** M03 管理员维护类型和版本快照。 */
export type MaintenanceOperation = 'inspect' | 'rebuild' | 'cleanup'
export interface MaintenanceRequest {
  targets: Array<{ doc_id: number; version: number }>
  confirmation: string
}
export interface MaintenanceReport {
  job_id: string
  operation: MaintenanceOperation
  status: 'queued' | 'running' | 'completed' | 'failed'
  created_at: string
  total: number
  issues: string[]
  items: Array<{
    doc_id: number
    version: number
    title: string
    status: 'ok' | 'warning' | 'failed' | 'skipped'
    expected_chunks: number | null
    actual_chunks: number | null
    edges: number | null
    issues: string[]
  }>
}

export interface DocChunkItem {
  chunk_id: string
  section_title: string
  content: string
  image_keys: string[]
}

export interface DocImageItem {
  id: number
  image_key: string
  caption_hint?: string | null
  visibility: Visibility
  version: number
  width?: number | null
  height?: number | null
}

export interface DocGraphTriple {
  source_name: string
  source_type?: string
  rel_type: string
  target_name: string
  target_type?: string
  version?: number
}

export interface DocVersionItem {
  id?: number
  version: number
  file_name?: string
  status: DocVersionStatus
  chunk_count: number
  entity_count: number
  image_count: number
  error_msg?: string | null
  created_by?: number
  created_by_name?: string | null
  created_at?: string
  task_id?: string | null
  warning?: string | null
}

/** 文档上传与入库两阶段追踪状态枚举。 */
export type IngestTaskPhase =
  | 'waiting'
  | 'validating'
  | 'uploading'
  | 'confirming'
  | 'pending'
  | 'processing'
  | 'completed'
  | 'failed'

/** 失败原因分类，用于前端区分传输、校验、解析与已登记入库失败，禁止硬编码覆盖。 */
export type IngestErrorKind = 'validation' | 'transfer' | 'parse' | 'ingest' | 'network_unknown'

/** 单文档/新版本/批量子项统一的上传与后台入库追踪模型。 */
export interface IngestTrackItem {
  key: string
  mode: 'create' | 'replace' | 'existing'
  docId: number | null
  version: number | null
  currentVersion: number | null
  taskId: string | null
  title: string
  fileName: string
  fileSize: number
  fileExt: string
  phase: IngestTaskPhase
  uploadLoaded: number
  uploadTotal: number | null
  uploadPercent: number
  startedAt: number
  finishedAt: number | null
  chunkCount: number | null
  entityCount: number | null
  imageCount: number | null
  errorKind: IngestErrorKind | null
  errorMsg: string
  canRetry: boolean
  /** 预留给后续后端细粒度阶段进度接入的扩展提示字段（当前不伪造）。 */
  stageHint?: string | null
}

export interface FeedbackStatsResp {
  days: number
  total_qa_count: number
  feedback_count: number
  up_count: number
  down_count: number
  pending_down_count: number
  up_rate: number
  down_rate: number
  web_search_ratio: number
  reason_distribution: Array<{ tag: string; label: string; count: number; ratio: number }>
  source_distribution: Record<string, number>
  knowledge_gaps: Array<{
    topic_query: string
    hit_count: number
    web_trigger_count: number
    miss_count: number
    down_count: number
    sample_message_id: string
    last_asked_at: string
  }>
}

export interface FeedbackListItem {
  id: number
  session_id: string
  message_id: string
  client_type: 'c_end' | 'b_end'
  user_id?: number | null
  rating: 'up' | 'down'
  reason_tags?: ReasonTagCode[] | null
  comment?: string | null
  status: 'pending' | 'resolved' | 'ignored'
  source_type?: string | null
  handler_id?: number | null
  handle_note?: string | null
  handled_at?: string | null
  created_at: string
  user_query_preview: string
  related_docs: Array<{ doc_id: number; title: string; is_deleted: boolean }>
}

export interface FeedbackDetailResp {
  feedback: Record<string, unknown> & {
    id: number
    rating: string
    status: string
    reason_tags?: string[] | null
    comment?: string | null
    handle_note?: string | null
    handler_name?: string | null
    related_doc_ids?: number[]
  }
  conversation_snapshot: {
    snapshot_missing: boolean
    user_query?: string
    assistant_answer?: string
    rewritten_query?: string | null
    intent?: string | null
    source_type?: string | null
    citations?: unknown[]
    graph_context?: Array<{ text: string }>
    context_messages?: Array<{ message_id: string; role: string; content: string; created_at?: string }>
  }
  related_docs_status: Array<{
    doc_id: number
    title: string
    current_version: number
    is_enabled: boolean
    is_deleted: boolean
    is_expired: boolean
  }>
}
