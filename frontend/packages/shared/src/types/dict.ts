/**
 * 基础字典（目的地三级树与品类子标签）共享类型模块。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared，对应 docs/specs/M02）
 * 核心职责：
 *   - 定义省/市/景区三级目的地树节点 `DestinationNode` 与五大品类子标签类型。
 * 核心对外导出：
 *   - `DestinationLevel`、`DestinationNode`、`CategoryTagItem`、`CategoryWithTags`
 */

import type { CategoryCode } from './common'

export type DestinationLevel = 'province' | 'city' | 'scenic'

export interface DestinationNode {
  id: number
  name: string
  parent_id: number | null
  level: DestinationLevel
  full_path: string
  aliases: string[]
  sort_order: number
  is_enabled: boolean
  children?: DestinationNode[]
}

export interface CategoryTagItem {
  id: number
  category: CategoryCode
  tag_name: string
  sort_order: number
  is_enabled: boolean
}

export interface CategoryWithTags {
  code: CategoryCode
  name: string
  tags: CategoryTagItem[]
}
