/**
 * M11 B 端 Vite 客户端与 Vue SFC 类型声明模块。
 *
 * 所属模块：M11 B 端后台
 */

/// <reference types="vite/client" />

declare module '*.vue' {
  import type { DefineComponent } from 'vue'
  const component: DefineComponent<Record<string, unknown>, Record<string, unknown>, unknown>
  export default component
}
