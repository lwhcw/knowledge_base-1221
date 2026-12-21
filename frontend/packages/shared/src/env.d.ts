/**
 * Vue 单文件组件与 Vite 客户端环境类型声明模块。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared）
 * 核心职责：
 *   - 消除编辑器内置 TypeScript 服务对 `*.vue` 导入报 TS2307 的误报。
 */

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>
  export default component
}
