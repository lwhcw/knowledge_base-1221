/**
 * 跨端公共基础类型定义模块。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared，对应 docs/specs/00 §2.1 & §2.4）
 * 核心职责：
 *   - 定义统一 JSON 响应包装 `ApiResponse<T>`、分页载体 `PageData<T>`。
 *   - 定义五大旅游品类、可见性枚举、端侧标识与业务错误码常量。
 * 核心对外导出：
 *   - `ApiResponse`、`PageData`、`CategoryCode`、`Visibility`、`ClientType`
 *   - `CATEGORY_OPTIONS`、`REASON_TAG_OPTIONS`、`ErrorCode`
 */

export type CategoryCode = 'traffic' | 'scenic' | 'route' | 'food' | 'hotel'
export type Visibility = 'public' | 'internal'
export type VisibilityFilter = 'all' | 'public' | 'internal'
export type ClientType = 'c_end' | 'b_end'
export type ReasonTagCode = 'outdated' | 'irrelevant' | 'missing_info' | 'wrong_citation' | 'other'

export interface ApiResponse<T = unknown> {
  code: number
  message: string
  data: T
  trace_id: string
}

export interface PageData<T> {
  items: T[]
  total: number
  page: number
  page_size: number
}

export const CATEGORY_OPTIONS: ReadonlyArray<{ code: CategoryCode; label: string }> = [
  { code: 'traffic', label: '交通' },
  { code: 'scenic', label: '景点' },
  { code: 'route', label: '线路' },
  { code: 'food', label: '美食' },
  { code: 'hotel', label: '酒店' },
]

export const CATEGORY_LABEL_MAP: Record<CategoryCode, string> = {
  traffic: '交通',
  scenic: '景点',
  route: '线路',
  food: '美食',
  hotel: '酒店',
}

export const REASON_TAG_OPTIONS: ReadonlyArray<{ code: ReasonTagCode; label: string }> = [
  { code: 'outdated', label: '信息过时' },
  { code: 'missing_info', label: '缺少相关资料' },
  { code: 'wrong_citation', label: '引用来源有误' },
  { code: 'irrelevant', label: '答非所问' },
  { code: 'other', label: '其他' },
]

export const ErrorCode = {
  OK: 0,
  VALIDATION_ERROR: 40001,
  UNSUPPORTED_FILE: 40002,
  INVALID_VALIDITY_RANGE: 40003,
  DICT_IN_USE: 40004,
  UNAUTHORIZED: 40101,
  INVALID_CREDENTIALS: 40102,
  USER_DISABLED: 40103,
  FORBIDDEN: 40301,
  ROLE_FORBIDDEN: 40302,
  NOT_FOUND: 40401,
  CONFLICT: 40901,
  DOC_LOCKED: 40902,
  RATE_LIMITED: 42901,
  INTERNAL_ERROR: 50001,
  MODEL_UPSTREAM_ERROR: 50201,
  MCP_UPSTREAM_ERROR: 50202,
} as const
