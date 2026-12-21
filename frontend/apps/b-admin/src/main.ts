/**
 * M11 B 端后台应用入口模块（独立打包、深蓝后台主题、Element Plus + ECharts 5，无 TailwindCSS）。
 *
 * 所属模块：M11 B 端后台（入口层）
 */

import { createApp } from 'vue'
import { createPinia } from 'pinia'
import ElementPlus from 'element-plus'
import zhCn from 'element-plus/es/locale/lang/zh-cn'
import 'element-plus/dist/index.css'
import '@/styles/b-theme.css'

import App from './App.vue'
import { router } from './router'

const app = createApp(App)
app.use(createPinia())
app.use(router)
app.use(ElementPlus, { locale: zhCn })
app.mount('#app')
