<!--
  公共安全 Markdown 渲染组件（MarkdownRenderer.vue）。

  所属模块：Phase 4 共享包（@travel-kb/shared，对应 M10/M11 §4.2）
  核心职责：
    - 使用 markdown-it({ html: false }) + DOMPurify 白名单消毒，彻底防 XSS 注入。
    - 将正文中的 `[n]` 角标转为可点击按钮（派发 `citation-click` 事件）。
    - 将正文中的 `{{IMG:img_xxx}}` 占位符替换为受控懒加载图片（支持传入 B 端短时签名映射表 `imageUrlMap`，
      点击图片派发 `image-click` 事件供端侧调用大图预览）。
-->
<script setup lang="ts">
import { computed } from 'vue'
import MarkdownIt from 'markdown-it'
import DOMPurify from 'dompurify'
import { getPublicImageUrl } from '../api/commonImages'

const props = withDefaults(
  defineProps<{
    content: string
    /** 可选图片键到签名 URL 映射（B 端传入签名 URL；缺省时回退公开代理路径） */
    imageUrlMap?: Record<string, string>
  }>(),
  {
    imageUrlMap: () => ({}),
  }
)

const emit = defineEmits<{
  (e: 'citation-click', index: number): void
  (e: 'image-click', url: string, allUrls: string[]): void
}>()

// 严禁开启 html: true，防止检索文档或联网文本中的恶意 HTML 注入
const md = new MarkdownIt({
  html: false,
  linkify: true,
  breaks: true,
})

const renderedHtml = computed(() => {
  if (!props.content) return ''

  // 步骤 1：先将 {{IMG:img_xxx}} 转为不会与 Markdown 语法冲突的占位令牌
  const imgKeys: string[] = []
  const preProcessed = props.content.replace(/\{\{IMG:(img_[a-zA-Z0-9_-]+)\}\}/g, (_m, key: string) => {
    const idx = imgKeys.length
    imgKeys.push(key)
    return `\n\n@@TK_IMG_${idx}@@\n\n`
  })

  // 步骤 2：Markdown 渲染为 HTML
  let html = md.render(preProcessed)

  // 步骤 3：把正文中的 [n] 转为可点击角标按钮（跳过 <code>/<pre> 代码块内部）
  html = html.replace(/(<pre[\s\S]*?<\/pre>|<code[\s\S]*?<\/code>)|\[(\d+)\]/g, (match, codeBlock, num) => {
    if (codeBlock) return codeBlock
    return `<button type="button" class="tk-cite-badge" data-cite-index="${num}">[${num}]</button>`
  })

  // 步骤 4：把图片占位令牌还原为受控 <img> 卡片
  html = html.replace(/<p>@@TK_IMG_(\d+)@@<\/p>|@@TK_IMG_(\d+)@@/g, (_m, i1, i2) => {
    const key = imgKeys[Number(i1 ?? i2)]
    if (!key) return ''
    const url = props.imageUrlMap[key] || getPublicImageUrl(key)
    return `<figure class="tk-inline-img-wrap"><img class="tk-inline-img" src="${url}" alt="资料附图" loading="lazy" data-image-key="${key}" /><figcaption class="tk-inline-img-cap">资料附图 · 点击查看大图</figcaption></figure>`
  })

  // 步骤 5：DOMPurify 严格白名单消毒，链接统一强制安全新开窗口
  DOMPurify.addHook('afterSanitizeAttributes', (node) => {
    if (node.tagName === 'A') {
      node.setAttribute('target', '_blank')
      node.setAttribute('rel', 'noopener noreferrer')
    }
  })
  const safe = DOMPurify.sanitize(html, {
    ALLOWED_TAGS: [
      'p', 'br', 'strong', 'em', 'del', 'ul', 'ol', 'li', 'blockquote',
      'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'code', 'pre', 'hr',
      'table', 'thead', 'tbody', 'tr', 'th', 'td', 'a', 'button',
      'figure', 'figcaption', 'img', 'span',
    ],
    ALLOWED_ATTR: ['href', 'target', 'rel', 'type', 'class', 'src', 'alt', 'loading', 'data-cite-index', 'data-image-key'],
  })
  DOMPurify.removeAllHooks()
  return safe
})

function handleContainerClick(event: MouseEvent) {
  const target = event.target as HTMLElement | null
  if (!target) return

  const citeBtn = target.closest('.tk-cite-badge') as HTMLElement | null
  if (citeBtn?.dataset.citeIndex) {
    emit('citation-click', Number(citeBtn.dataset.citeIndex))
    return
  }

  const imgEl = target.closest('.tk-inline-img') as HTMLImageElement | null
  if (imgEl) {
    const root = event.currentTarget as HTMLElement
    const allImgs = Array.from(root.querySelectorAll<HTMLImageElement>('.tk-inline-img')).map((el) => el.src)
    emit('image-click', imgEl.src, allImgs)
  }
}

function handleContainerError(event: Event) {
  const target = event.target as HTMLElement | null
  if (target && target.tagName === 'IMG') {
    const img = target as HTMLImageElement
    if (img.dataset.fallbackApplied) return
    img.dataset.fallbackApplied = '1'
    img.alt = '图片暂不可用'
    img.classList.add('tk-img-broken')
  }
}
</script>

<template>
  <div class="tk-md-body" @click="handleContainerClick" @error.capture="handleContainerError" v-html="renderedHtml" />
</template>

<style scoped>
.tk-md-body {
  font-size: 14px;
  line-height: 1.72;
  color: #1e293b;
  word-break: break-word;
}
.tk-md-body :deep(p) {
  margin: 0 0 8px;
}
.tk-md-body :deep(p:last-child) {
  margin-bottom: 0;
}
.tk-md-body :deep(ul),
.tk-md-body :deep(ol) {
  margin: 6px 0 8px;
  padding-left: 20px;
}
.tk-md-body :deep(li) {
  margin: 4px 0;
}
.tk-md-body :deep(table) {
  width: 100%;
  border-collapse: collapse;
  margin: 8px 0;
  font-size: 13px;
}
.tk-md-body :deep(th),
.tk-md-body :deep(td) {
  border: 1px solid #e2e8f0;
  padding: 6px 10px;
  text-align: left;
}
.tk-md-body :deep(th) {
  background: #f8fafc;
  font-weight: 600;
}
.tk-md-body :deep(.tk-cite-badge) {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  padding: 0 5px;
  margin: 0 2px;
  font-size: 11px;
  font-weight: 700;
  line-height: 1.5;
  color: #1d4ed8;
  background: #eff6ff;
  border: 1px solid #bfdbfe;
  border-radius: 4px;
  cursor: pointer;
  vertical-align: baseline;
  transition: background 0.15s ease;
}
.tk-md-body :deep(.tk-cite-badge:hover) {
  background: #dbeafe;
}
.tk-md-body :deep(.tk-inline-img-wrap) {
  margin: 10px 0;
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  overflow: hidden;
  background: #f8fafc;
  max-width: 420px;
}
.tk-md-body :deep(.tk-inline-img) {
  display: block;
  width: 100%;
  max-height: 240px;
  object-fit: cover;
  cursor: zoom-in;
}
.tk-md-body :deep(.tk-inline-img.tk-img-broken) {
  min-height: 64px;
  padding: 16px;
  background: #f1f5f9;
  color: #64748b;
  font-size: 12px;
  cursor: default;
}
.tk-md-body :deep(.tk-inline-img-cap) {
  padding: 6px 10px;
  font-size: 11.5px;
  color: #64748b;
  background: #ffffff;
  border-top: 1px solid #f1f5f9;
}
</style>
