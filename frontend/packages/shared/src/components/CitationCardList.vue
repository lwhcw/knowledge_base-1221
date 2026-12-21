<!--
  公共溯源引用卡片列表组件（CitationCardList.vue）。

  所属模块：Phase 4 共享包（@travel-kb/shared，对应 M10/M11 §3.6 & D3 失效降级规范）
  核心职责：
    - 严格区分 `[掌柜知识库]`（可折叠卡片）与 `[联网搜索]`（外链卡片），绝不混排。
    - 落实 D3 历史消息降级展示：当引用项 `expired_or_withdrawn === true` 时隐藏原文与图片，
      渲染柔和灰态提示「来源资料已更新或下架」。
    - 支持通过 `highlightedIndex` 高亮并滚动定位被点击正文 `[n]` 角标对应的引用卡片；
      B 端模式额外展示 `[内部资料]`/`[公开资料]` 徽章及「查看原文档」快捷跳转按钮。
-->
<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import type { CitationItem, IntentType, SourceType } from '../types/chat'
import { CATEGORY_LABEL_MAP, type CategoryCode, type ClientType } from '../types/common'
import { getPublicImageUrl } from '../api/commonImages'

const props = withDefaults(
  defineProps<{
    citations: CitationItem[]
    sourceType?: SourceType | null
    intent?: IntentType | null
    mode?: ClientType
    highlightedIndex?: number | null
    imageUrlMap?: Record<string, string>
  }>(),
  {
    sourceType: 'none',
    intent: 'travel_qa',
    mode: 'c_end',
    highlightedIndex: null,
    imageUrlMap: () => ({}),
  }
)

const emit = defineEmits<{
  (e: 'open-doc', docId: number): void
  (e: 'image-click', url: string, allUrls: string[]): void
}>()

const kbExpanded = ref(false)
const webExpanded = ref(true)

const kbCitations = computed(() => (props.citations ?? []).filter((c) => c.source === 'kb'))
const webCitations = computed(() => (props.citations ?? []).filter((c) => c.source === 'web'))

const shouldRender = computed(() => {
  if (props.intent === 'chitchat') return false
  return kbCitations.value.length > 0 || webCitations.value.length > 0
})

watch(
  () => props.highlightedIndex,
  (idx) => {
    if (!idx) return
    if (kbCitations.value.some((c) => c.index === idx)) kbExpanded.value = true
    if (webCitations.value.some((c) => c.index === idx)) webExpanded.value = true
  }
)

function resolveThumbUrl(key: string): string {
  return props.imageUrlMap[key] || getPublicImageUrl(key)
}

function getCategoryLabel(cat?: string): string {
  if (!cat) return ''
  return CATEGORY_LABEL_MAP[cat as CategoryCode] ?? cat
}
</script>

<template>
  <div v-if="shouldRender" class="tk-cite-root">
    <!-- 知识库来源分组 -->
    <div v-if="kbCitations.length > 0" class="tk-cite-group">
      <div class="tk-cite-header" @click="kbExpanded = !kbExpanded">
        <div class="tk-cite-header-left">
          <span class="tk-badge kb">[掌柜知识库]</span>
          <span class="tk-cite-summary">参考了 {{ kbCitations.length }} 份掌柜资料</span>
        </div>
        <span class="tk-cite-chevron">{{ kbExpanded ? '收起 ▴' : '展开 ▾' }}</span>
      </div>
      <div v-show="kbExpanded" class="tk-cite-list">
        <div
          v-for="item in kbCitations"
          :key="`kb-${item.index}`"
          class="tk-cite-card"
          :class="{
            highlighted: highlightedIndex === item.index,
            withdrawn: item.expired_or_withdrawn,
          }"
        >
          <!-- D3：已下架/过期/无权查看的引用降级展示 -->
          <template v-if="item.expired_or_withdrawn">
            <div class="tk-cite-card-top">
              <span class="tk-cite-idx">[{{ item.index }}]</span>
              <span class="tk-withdrawn-text">{{ item.notice || '来源资料已更新或下架' }}</span>
            </div>
          </template>
          <template v-else>
            <div class="tk-cite-card-top">
              <div class="tk-cite-title-row">
                <span class="tk-cite-idx">[{{ item.index }}]</span>
                <strong class="tk-cite-doc-title">{{ item.doc_title || '知识库文档' }}</strong>
                <span
                  v-if="mode === 'b_end' && item.visibility"
                  class="tk-vis-badge"
                  :class="item.visibility"
                >
                  {{ item.visibility === 'internal' ? '内部资料' : '公开资料' }}
                </span>
                <span v-if="item.category" class="tk-meta-chip">{{ getCategoryLabel(item.category) }}</span>
              </div>
              <button
                v-if="mode === 'b_end' && item.doc_id"
                type="button"
                class="tk-open-doc-btn"
                @click.stop="emit('open-doc', item.doc_id)"
              >
                查看原文档 →
              </button>
            </div>
            <div v-if="item.destination_path || item.section_title" class="tk-cite-meta">
              <span v-if="item.destination_path">📍 {{ item.destination_path }}</span>
              <span v-if="item.section_title">§ {{ item.section_title }}</span>
            </div>
            <p v-if="item.snippet" class="tk-cite-snippet">{{ item.snippet }}</p>
            <div v-if="item.image_keys && item.image_keys.length > 0" class="tk-cite-thumbs">
              <img
                v-for="imgKey in item.image_keys"
                :key="imgKey"
                :src="resolveThumbUrl(imgKey)"
                alt="来源附图"
                loading="lazy"
                class="tk-cite-thumb"
                @click.stop="
                  emit(
                    'image-click',
                    resolveThumbUrl(imgKey),
                    item.image_keys.map((k) => resolveThumbUrl(k))
                  )
                "
              />
            </div>
          </template>
        </div>
      </div>
    </div>

    <!-- 联网搜索来源分组 -->
    <div v-if="webCitations.length > 0" class="tk-cite-group">
      <div class="tk-cite-header" @click="webExpanded = !webExpanded">
        <div class="tk-cite-header-left">
          <span class="tk-badge web">[联网搜索]</span>
          <span class="tk-cite-summary">参考了 {{ webCitations.length }} 条公开网页</span>
        </div>
        <span class="tk-cite-chevron">{{ webExpanded ? '收起 ▴' : '展开 ▾' }}</span>
      </div>
      <div v-show="webExpanded" class="tk-cite-list">
        <a
          v-for="item in webCitations"
          :key="`web-${item.index}`"
          :href="item.url || '#'"
          target="_blank"
          rel="noopener noreferrer"
          class="tk-cite-card tk-web-card"
          :class="{ highlighted: highlightedIndex === item.index }"
        >
          <div class="tk-cite-card-top">
            <div class="tk-cite-title-row">
              <span class="tk-cite-idx web">[{{ item.index }}]</span>
              <strong class="tk-cite-doc-title">{{ item.title || item.url }}</strong>
            </div>
            <span class="tk-web-domain">{{ item.domain }}{{ item.published_at ? ` · ${item.published_at}` : '' }}</span>
          </div>
          <p v-if="item.snippet" class="tk-cite-snippet">{{ item.snippet }}</p>
        </a>
      </div>
    </div>
  </div>
</template>

<style scoped>
.tk-cite-root {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tk-cite-group {
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  background: #f8fafc;
  overflow: hidden;
}
.tk-cite-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 7px 12px;
  cursor: pointer;
  user-select: none;
  font-size: 12.5px;
}
.tk-cite-header:hover {
  background: #f1f5f9;
}
.tk-cite-header-left {
  display: flex;
  align-items: center;
  gap: 8px;
}
.tk-badge {
  font-size: 11px;
  font-weight: 700;
  padding: 2px 7px;
  border-radius: 999px;
}
.tk-badge.kb {
  background: #eff6ff;
  color: #1d4ed8;
  border: 1px solid #bfdbfe;
}
.tk-badge.web {
  background: #ecfdf5;
  color: #047857;
  border: 1px solid #a7f3d0;
}
.tk-cite-summary {
  color: #475569;
  font-weight: 500;
}
.tk-cite-chevron {
  font-size: 11.5px;
  color: #64748b;
}
.tk-cite-list {
  padding: 0 10px 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}
.tk-cite-card {
  display: block;
  text-decoration: none;
  color: inherit;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  padding: 9px 11px;
  transition: border-color 0.2s, box-shadow 0.2s;
}
.tk-cite-card.highlighted {
  border-color: #2563eb;
  box-shadow: 0 0 0 2px rgba(37, 99, 235, 0.16);
}
.tk-cite-card.withdrawn {
  background: #f8fafc;
  border-style: dashed;
  color: #94a3b8;
}
.tk-withdrawn-text {
  font-size: 12.5px;
  color: #64748b;
}
.tk-cite-card-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  flex-wrap: wrap;
}
.tk-cite-title-row {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}
.tk-cite-idx {
  font-size: 11px;
  font-weight: 700;
  color: #1d4ed8;
}
.tk-cite-idx.web {
  color: #047857;
}
.tk-cite-doc-title {
  font-size: 13px;
  color: #0f172a;
}
.tk-vis-badge {
  font-size: 10.5px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
}
.tk-vis-badge.internal {
  background: #fef2f2;
  color: #dc2626;
  border: 1px solid #fecaca;
}
.tk-vis-badge.public {
  background: #eff6ff;
  color: #1d4ed8;
  border: 1px solid #bfdbfe;
}
.tk-meta-chip {
  font-size: 11px;
  padding: 1px 6px;
  border-radius: 4px;
  background: #f1f5f9;
  color: #475569;
}
.tk-open-doc-btn {
  border: none;
  background: transparent;
  color: #2563eb;
  font-size: 12px;
  font-weight: 500;
  cursor: pointer;
}
.tk-open-doc-btn:hover {
  text-decoration: underline;
}
.tk-cite-meta {
  display: flex;
  gap: 10px;
  flex-wrap: wrap;
  margin-top: 4px;
  font-size: 11.5px;
  color: #64748b;
}
.tk-cite-snippet {
  margin: 6px 0 0;
  font-size: 12.5px;
  line-height: 1.58;
  color: #475569;
  display: -webkit-box;
  -webkit-line-clamp: 3;
  -webkit-box-orient: vertical;
  overflow: hidden;
}
.tk-cite-thumbs {
  margin-top: 8px;
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.tk-cite-thumb {
  width: 72px;
  height: 54px;
  object-fit: cover;
  border-radius: 6px;
  border: 1px solid #e2e8f0;
  cursor: zoom-in;
}
.tk-web-card:hover {
  border-color: #10b981;
}
.tk-web-domain {
  font-size: 11px;
  color: #047857;
}
</style>
