/**
 * `@travel-kb/shared` 跨端共享包统一出口模块。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared）
 * 核心职责：
 *   - 集中导出共享 TypeScript 类型、HTTP/SSE/图片鉴权工具、四季主题工具及安全渲染组件。
 */

export * from './types/common'
export * from './types/dict'
export * from './types/chat'
export * from './api/http'
export * from './api/sse'
export * from './api/commonImages'
export * from './utils/season'

export { default as MarkdownRenderer } from './components/MarkdownRenderer.vue'
export { default as CitationCardList } from './components/CitationCardList.vue'
