/**
 * 公共图片鉴权代理与批量短时签名 URL 工具模块（对应 M07 / D4）。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared）
 * 核心职责：
 *   - C 端公开图片直接拼接 `/api/v1/common/images/{image_key}`（享受 60s 短缓存）。
 *   - B 端支持调用 `POST /api/v1/common/images/sign` 批量签发短时 URL，严格区分
 *     `purpose: "online"`（内部问答在线图片）与 `purpose: "admin_preview"`（文档详情预览历史/禁用图）。
 *   - 提供从 Markdown 文本提取全部 `{{IMG:img_xxx}}` 键的工具函数。
 * 核心对外导出：
 *   - `getPublicImageUrl`
 *   - `extractImageKeysFromMarkdown`
 *   - `batchSignImageUrls`
 */

import type { AxiosInstance } from 'axios'
import { requestData } from './http'

export interface SignedImageItem {
  image_key: string
  visibility: 'public' | 'internal'
  url: string
  expires_at: string
}

export interface ImageSignResponse {
  items: SignedImageItem[]
}

const IMG_PLACEHOLDER_RE = /\{\{IMG:(img_[a-zA-Z0-9_-]+)\}\}/g

/**
 * 构造 C 端公开图片的直接代理路径。
 */
export function getPublicImageUrl(imageKey: string): string {
  return `/api/v1/common/images/${encodeURIComponent(imageKey)}`
}

/**
 * 从 Markdown 正文中按出现顺序提取去重后的 `image_key` 列表。
 */
export function extractImageKeysFromMarkdown(markdown: string): string[] {
  if (!markdown) return []
  const seen = new Set<string>()
  const result: string[] = []
  for (const match of markdown.matchAll(IMG_PLACEHOLDER_RE)) {
    const key = match[1]
    if (key && !seen.has(key)) {
      seen.add(key)
      result.push(key)
    }
  }
  return result
}

/**
 * B 端批量签发短时图片访问 URL（D4：在线问答传 online，文档详情抽屉传 admin_preview）。
 */
export async function batchSignImageUrls(
  http: AxiosInstance,
  imageKeys: string[],
  purpose: 'online' | 'admin_preview' = 'online'
): Promise<Record<string, string>> {
  const uniqueKeys = Array.from(new Set(imageKeys.filter(Boolean)))
  if (uniqueKeys.length === 0) return {}
  const resp = await requestData<ImageSignResponse>(http, {
    url: '/common/images/sign',
    method: 'POST',
    data: { image_keys: uniqueKeys, purpose },
  })
  const map: Record<string, string> = {}
  for (const item of resp?.items ?? []) {
    map[item.image_key] = item.url
  }
  return map
}
