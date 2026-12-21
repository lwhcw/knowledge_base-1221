<!--
  M10 C 端 PC 桌面问答主页面（ChatPage.vue）。

  所属模块：M10 C 端前台（主视图，对应 docs/specs/M10）
  核心职责：
    - 呈现青绿色系 PC 居中双栏布局（左侧历史会话栏 + 右侧智能问答区）与四季代码渲染轻量粒子特效。
    - 集成目的地三级级联 + 五大品类筛选、默认开启的联网搜索开关、SSE 流式渲染与停止生成、
      非阻塞自校验琥珀色警示条与「基于来源重新核对」、关闭联网拒答「一键开启联网并重试」、
      安全 Markdown/引用卡片、大图预览及点赞/点踩反馈闭环。
-->
<script setup lang="ts">
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ElImageViewer, ElMessage, ElMessageBox } from 'element-plus'
import {
  CATEGORY_OPTIONS,
  CitationCardList,
  MarkdownRenderer,
  getCurrentSeasonInfo,
  type CategoryCode,
  type ChatMessage,
  type DestinationNode,
} from '@travel-kb/shared'
import { cFeedbackApi } from '@/api/cApi'
import { useCChatStore } from '@/stores/cChat'
import SeasonCanvas from '@/components/SeasonCanvas.vue'
import FeedbackDialog from '@/components/FeedbackDialog.vue'

const route = useRoute()
const router = useRouter()
const store = useCChatStore()

const season = getCurrentSeasonInfo()
const fxEnabled = ref(true)
const inputEl = ref<HTMLTextAreaElement | null>(null)
const inputText = ref('')
const messagesEl = ref<HTMLElement | null>(null)
const userScrolledUp = ref(false)
const highlightedCite = ref<{ msgId: string; index: number } | null>(null)

// 图片放大预览状态
const previewVisible = ref(false)
const previewImages = ref<string[]>([])
const previewIndex = ref(0)

// 点踩反馈弹窗状态
const feedbackDialogOpen = ref(false)
const feedbackTargetMsg = ref<ChatMessage | null>(null)

// 目的地级联选择值（路径数组）
const destCascaderValue = ref<string[]>([])

// 初始态展示的五大旅行品类标签（点击后选中对应品类并聚焦输入框，不硬编码虚构问题）
const travelCategoryChips: ReadonlyArray<{ code: CategoryCode; icon: string; label: string; hint: string }> = [
  { code: 'traffic', icon: '🚗', label: '交通出行', hint: '帮我查一下目的地的交通换乘和接驳攻略' },
  { code: 'scenic', icon: '🏔️', label: '热门景点', hint: '推荐几个值得打卡的热门景点和门票贴士' },
  { code: 'route', icon: '🗺️', label: '经典线路', hint: '帮我规划一条经典省心的游玩线路' },
  { code: 'food', icon: '🍜', label: '特色美食', hint: '当地有哪些必吃的特色美食和口碑老店？' },
  { code: 'hotel', icon: '🏨', label: '精选酒店', hint: '推荐位置方便、性价比高的住宿区域或酒店' },
]

// 若用户已有有效历史会话，则优先展示最近 5 条真实历史会话作为快捷入口
const recentHistorySessions = computed(() =>
  store.sessions
    .filter((s) => s.title && s.title !== '下一站去哪' && s.title !== '新对话')
    .slice(0, 5)
)

const cascaderProps = {
  value: 'full_path',
  label: 'name',
  children: 'children',
  checkStrictly: true,
  emitPath: false,
}

const activeSessionTitle = computed(() => {
  const s = store.sessions.find((x) => x.session_id === store.activeSessionId)
  return s?.title && s.title !== '新对话' ? s.title : '下一站去哪'
})

function findDestLabel(nodes: DestinationNode[], fullPath: string): string {
  for (const n of nodes) {
    if (n.full_path === fullPath) return n.full_path.replace(/^\//, '').replace(/\//g, ' / ')
    if (n.children?.length) {
      const found = findDestLabel(n.children, fullPath)
      if (found) return found
    }
  }
  return fullPath
}

function handleDestChange(val: string | string[] | null) {
  const selected = Array.isArray(val) ? val[val.length - 1] ?? null : val
  store.selectedDestPath = selected || null
}

function selectCategory(cat: CategoryCode | null) {
  store.selectedCategory = cat
}

function scrollToBottom(force = false) {
  nextTick(() => {
    const el = messagesEl.value
    if (!el) return
    if (force || !userScrolledUp.value) {
      el.scrollTop = el.scrollHeight
    }
  })
}

function handleMessagesScroll() {
  const el = messagesEl.value
  if (!el) return
  userScrolledUp.value = el.scrollHeight - el.scrollTop - el.clientHeight > 80
}

async function handleSend() {
  if (store.isBusy) {
    store.stopStreaming()
    return
  }
  const text = inputText.value.trim()
  if (!text) return
  inputText.value = ''
  userScrolledUp.value = false
  await store.sendQuery(text)
  scrollToBottom(true)
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    void handleSend()
  }
}

function handleTravelTagClick(tag: { code: CategoryCode; hint: string }) {
  store.selectedCategory = tag.code
  inputText.value = tag.hint
  nextTick(() => inputEl.value?.focus())
}

async function handleQuickAsk(text: string) {
  const cleaned = text.replace(/^[^\u4e00-\u9fa5A-Za-z0-9]+/, '').trim()
  userScrolledUp.value = false
  await store.sendQuery(cleaned)
  scrollToBottom(true)
}

async function handleNewSession() {
  const sid = await store.createNewSession()
  await router.replace(`/chat/${sid}`)
}

async function handleSelectSession(sid: string) {
  await store.selectSession(sid)
  await router.replace(`/chat/${sid}`)
  scrollToBottom(true)
}

async function handleClearSession() {
  if (!store.activeSessionId) return
  try {
    await ElMessageBox.confirm(
      '清空后仅在当前页面隐藏历史记录，不影响已提交的反馈统计，确定清空吗？',
      '清空当前对话',
      { type: 'warning', confirmButtonText: '确认清空', cancelButtonText: '取消' }
    )
    await store.clearActiveSession()
    await store.loadSessions()
    ElMessage.success('已清空当前对话')
  } catch {
    // 取消
  }
}

async function handleDeleteSession(sid: string) {
  try {
    await ElMessageBox.confirm('确定删除该历史对话吗？', '删除对话', {
      type: 'warning',
      confirmButtonText: '删除',
      cancelButtonText: '取消',
    })
    await store.deleteSession(sid)
    if (store.activeSessionId) {
      await router.replace(`/chat/${store.activeSessionId}`)
    } else {
      await router.replace('/chat')
    }
    ElMessage.success('已删除对话')
  } catch {
    // 取消
  }
}

function handleCitationClick(msgId: string, index: number) {
  highlightedCite.value = { msgId, index }
  setTimeout(() => {
    if (highlightedCite.value?.msgId === msgId && highlightedCite.value.index === index) {
      highlightedCite.value = null
    }
  }, 1800)
}

function handleImageClick(url: string, allUrls: string[]) {
  previewImages.value = allUrls.length > 0 ? allUrls : [url]
  previewIndex.value = Math.max(0, previewImages.value.indexOf(url))
  previewVisible.value = true
}

async function handleCopy(msg: ChatMessage) {
  const plain = msg.content.replace(/\{\{IMG:img_[a-zA-Z0-9_-]+\}\}/g, '').trim()
  try {
    await navigator.clipboard.writeText(plain)
    ElMessage.success('已复制回答内容')
  } catch {
    ElMessage.warning('浏览器未授权剪贴板写入')
  }
}

async function handleThumbUp(msg: ChatMessage) {
  if (!msg.message_id || msg.message_id.startsWith('tmp_')) return
  await cFeedbackApi.submit({ message_id: msg.message_id, rating: 'up' })
  msg.feedbackRating = 'up'
  ElMessage.success('感谢认可，掌柜会继续加油')
}

function openThumbDown(msg: ChatMessage) {
  if (!msg.message_id || msg.message_id.startsWith('tmp_')) return
  feedbackTargetMsg.value = msg
  feedbackDialogOpen.value = true
}

function onFeedbackSubmitted() {
  if (feedbackTargetMsg.value) {
    feedbackTargetMsg.value.feedbackRating = 'down'
  }
}

async function handleStrictReverify(msg: ChatMessage) {
  if (!msg.origQuery || store.isBusy) return
  await store.sendQuery(msg.origQuery, { strictVerify: true })
  scrollToBottom(true)
}

async function handleEnableWebRetry(msg: ChatMessage) {
  if (!msg.origQuery || store.isBusy) return
  store.setWebSearchEnabled(true)
  await store.sendQuery(msg.origQuery)
  scrollToBottom(true)
}

function shouldShowWebRetry(msg: ChatMessage): boolean {
  return Boolean(
    !msg.isStreaming &&
      msg.webSearchDisabledAtSend &&
      msg.source_type === 'none' &&
      msg.intent !== 'chitchat' &&
      msg.origQuery
  )
}

watch(
  () => store.activeMessages.map((m) => m.content.length).join(','),
  () => scrollToBottom(false)
)

onMounted(async () => {
  await store.init()
  const paramSid = typeof route.params.sessionId === 'string' ? route.params.sessionId : null
  if (paramSid) {
    await store.selectSession(paramSid)
  } else if (store.sessions.length > 0) {
    await store.selectSession(store.sessions[0].session_id)
  }
  scrollToBottom(true)
})

onBeforeUnmount(() => {
  store.stopStreaming()
})
</script>

<template>
  <div class="c-page-stage" :data-season="season.key">
    <!-- 单层轻量四季代码特效画布 -->
    <SeasonCanvas :season="season" :enabled="fxEnabled" />

    <div class="c-app-shell">
      <!-- 左侧历史会话栏（PC 桌面端常驻） -->
      <aside class="c-sidebar">
        <div class="c-sidebar-brand">
          <span class="c-logo-dot">旅</span>
          <div>
            <div class="c-brand-name">旅游掌柜智库</div>
            <div class="c-brand-sub">游客智能攻略助手</div>
          </div>
        </div>

        <div class="c-sidebar-actions">
          <el-button type="primary" class="c-new-btn" @click="handleNewSession">+ 下一站去哪</el-button>
        </div>

        <div class="c-session-list">
          <div v-if="store.sessions.length === 0" class="c-session-empty">
            暂无历史对话，向右方掌柜提问吧
          </div>
          <div
            v-for="s in store.sessions"
            :key="s.session_id"
            class="c-session-item"
            :class="{ active: s.session_id === store.activeSessionId }"
            @click="handleSelectSession(s.session_id)"
          >
            <div class="c-session-title">{{ s.title || '下一站去哪' }}</div>
            <button
              type="button"
              class="c-session-del"
              title="删除对话"
              @click.stop="handleDeleteSession(s.session_id)"
            >
              ×
            </button>
          </div>
        </div>

        <div class="c-sidebar-footer">
          <el-button
            size="small"
            plain
            :disabled="!store.activeSessionId || store.activeMessages.length === 0"
            @click="handleClearSession"
          >
            清空当前对话
          </el-button>
          <button
            type="button"
            class="c-fx-toggle"
            :title="fxEnabled ? '点击暂停四季飘落特效' : '点击开启四季飘落特效'"
            @click="fxEnabled = !fxEnabled"
          >
            {{ season.emoji }} 特效{{ fxEnabled ? '开' : '关' }}
          </button>
        </div>
      </aside>

      <!-- 右侧问答主区 -->
      <section class="c-main">
        <!-- 顶栏与筛选条 -->
        <header class="c-topbar">
          <div class="c-topbar-left">
            <strong class="c-active-title">{{ activeSessionTitle }}</strong>
            <span class="c-public-tag">公开有效资料 · 免登录</span>
          </div>
          <div class="c-filter-controls">
            <el-cascader
              v-if="store.destinations.length > 0"
              v-model="destCascaderValue"
              :options="store.destinations"
              :props="cascaderProps"
              clearable
              size="small"
              placeholder="全部目的地"
              style="width: 190px"
              @change="handleDestChange"
            />
            <div class="c-cat-pills">
              <button
                type="button"
                class="c-cat-pill"
                :class="{ active: store.selectedCategory === null }"
                @click="selectCategory(null)"
              >
                全部
              </button>
              <button
                v-for="cat in CATEGORY_OPTIONS"
                :key="cat.code"
                type="button"
                class="c-cat-pill"
                :class="{ active: store.selectedCategory === cat.code }"
                @click="selectCategory(cat.code)"
              >
                {{ cat.label }}
              </button>
            </div>
          </div>
        </header>

        <!-- 四季当季氛围横幅 -->
        <div class="c-season-banner">
          <div class="c-season-banner-text">
            <strong>{{ season.bannerTitle }}</strong>
            <span>{{ season.bannerSubtitle }}</span>
          </div>
          <button type="button" class="c-season-ask-btn" @click="handleQuickAsk(season.recommendQuery)">
            当季推荐 →
          </button>
        </div>

        <!-- 消息滚动区 -->
        <div ref="messagesEl" class="c-messages" @scroll="handleMessagesScroll">
          <!-- 欢迎态：有历史会话时展示最近会话入口，初始态展示五大旅行品类标签 -->
          <div v-if="store.activeMessages.length === 0" class="c-welcome">
            <div class="c-welcome-avatar">🧭</div>
            <h2>你好，我是旅游掌柜</h2>
            <p>
              覆盖交通、景点、线路、美食、酒店五大品类。优先为你检索掌柜严选知识库，同时默认开启联网搜索补充最新实时动态。
            </p>
            <div v-if="recentHistorySessions.length > 0" class="c-welcome-section">
              <div class="c-welcome-label">最近咨询过的旅程</div>
              <div class="c-quick-chips">
                <button
                  v-for="s in recentHistorySessions"
                  :key="s.session_id"
                  type="button"
                  class="c-quick-chip"
                  @click="handleSelectSession(s.session_id)"
                >
                  🕘 {{ s.title }}
                </button>
              </div>
            </div>
            <div class="c-welcome-section">
              <div class="c-welcome-label">按旅行品类快速开始</div>
              <div class="c-quick-chips">
                <button
                  v-for="tag in travelCategoryChips"
                  :key="tag.code"
                  type="button"
                  class="c-quick-chip"
                  @click="handleTravelTagClick(tag)"
                >
                  {{ tag.icon }} {{ tag.label }}
                </button>
              </div>
            </div>
          </div>

          <!-- 对话气泡列表 -->
          <template v-else>
            <div
              v-for="msg in store.activeMessages"
              :key="msg.message_id"
              class="c-msg-row"
              :class="msg.role"
            >
              <div v-if="msg.role === 'user'" class="c-bubble-user">
                {{ msg.content }}
              </div>
              <template v-else>
                <div class="c-ai-avatar">掌</div>
                <div class="c-bubble-ai">
                  <!-- 流式阶段提示 -->
                  <div v-if="msg.stageText && !msg.content" class="c-stage-pill">
                    <span class="c-spinner" />
                    <span>{{ msg.stageText }}</span>
                  </div>

                  <!-- 正文安全 Markdown 渲染 -->
                  <MarkdownRenderer
                    v-if="msg.content"
                    :content="msg.content"
                    @citation-click="(idx) => handleCitationClick(msg.message_id, idx)"
                    @image-click="handleImageClick"
                  />

                  <!-- 尾随核对中提示 -->
                  <div v-if="msg.isChecking" class="c-stage-pill checking">
                    <span class="c-spinner" />
                    <span>{{ msg.stageText || '掌柜正在核对来源一致性...' }}</span>
                  </div>

                  <!-- 手动停止提示 -->
                  <div v-if="msg.interrupted" class="c-interrupted-tip">（已手动停止生成）</div>

                  <!-- 错误提示与重试 -->
                  <div v-if="msg.errorMsg" class="c-error-bar">
                    <span>⚠️ {{ msg.errorMsg }}</span>
                    <button
                      v-if="msg.origQuery"
                      type="button"
                      class="c-retry-btn"
                      @click="handleQuickAsk(msg.origQuery)"
                    >
                      重试
                    </button>
                  </div>

                  <!-- 红线 5：非阻塞尾随自校验柔和警示条（不覆写正文） -->
                  <div
                    v-if="!msg.isStreaming && msg.self_check_passed === false && msg.verification_warning"
                    class="c-verify-warn"
                  >
                    <span>⚠️ {{ msg.verification_warning }}</span>
                    <button
                      v-if="msg.origQuery"
                      type="button"
                      class="c-verify-btn"
                      @click="handleStrictReverify(msg)"
                    >
                      基于来源重新核对
                    </button>
                  </div>

                  <!-- 关闭联网拒答一键重试条 -->
                  <div v-if="shouldShowWebRetry(msg)" class="c-web-retry-bar">
                    <span>当前已关闭联网搜索，可一键开启后重新获取最新信息：</span>
                    <button type="button" class="c-web-retry-btn" @click="handleEnableWebRetry(msg)">
                      一键开启联网并重试
                    </button>
                  </div>

                  <!-- 溯源引用卡片（知识库折叠卡 / 联网外链卡 / D3 失效降级） -->
                  <CitationCardList
                    :citations="msg.citations ?? []"
                    :source-type="msg.source_type"
                    :intent="msg.intent"
                    mode="c_end"
                    :highlighted-index="
                      highlightedCite?.msgId === msg.message_id ? highlightedCite.index : null
                    "
                    @image-click="handleImageClick"
                  />

                  <!-- 底部操作栏 -->
                  <div v-if="!msg.isStreaming && msg.content" class="c-msg-actions">
                    <div class="c-act-group">
                      <button type="button" class="c-act-btn" @click="handleCopy(msg)">📋 复制</button>
                      <button
                        type="button"
                        class="c-act-btn"
                        :class="{ 'active-up': msg.feedbackRating === 'up' }"
                        @click="handleThumbUp(msg)"
                      >
                        👍 有帮助
                      </button>
                      <button
                        type="button"
                        class="c-act-btn"
                        :class="{ 'active-down': msg.feedbackRating === 'down' }"
                        @click="openThumbDown(msg)"
                      >
                        👎 待改进
                      </button>
                    </div>
                    <span v-if="msg.latency_ms" class="c-latency">
                      耗时 {{ (msg.latency_ms / 1000).toFixed(2) }}s
                    </span>
                  </div>
                </div>
              </template>
            </div>
          </template>
        </div>

        <!-- 底部输入区 -->
        <footer class="c-input-bar">
          <div class="c-input-toolbar">
            <div class="c-web-switch">
              <el-switch
                :model-value="store.webSearchEnabled"
                size="small"
                active-color="#0f766e"
                @update:model-value="(v: string | number | boolean) => store.setWebSearchEnabled(Boolean(v))"
              />
              <span>联网搜索 <small>(默认开启，知识库优先)</small></span>
            </div>
            <span v-if="store.selectedDestPath" class="c-filter-hint">
              当前限定：{{ findDestLabel(store.destinations, store.selectedDestPath) }}
            </span>
          </div>
          <div class="c-input-box">
            <textarea
              ref="inputEl"
              v-model="inputText"
              class="c-textarea"
              rows="2"
              maxlength="1000"
              placeholder="问问掌柜：景点攻略、交通换乘、经典线路、特色美食或酒店推荐...（Enter 发送，Shift+Enter 换行）"
              @keydown="handleKeydown"
            />
            <button
              type="button"
              class="c-send-btn"
              :class="{ stop: store.isBusy }"
              :disabled="!store.isBusy && !inputText.trim()"
              @click="handleSend"
            >
              {{ store.isBusy ? '停止生成' : '发送' }}
            </button>
          </div>
        </footer>
      </section>
    </div>

    <!-- 点踩原因弹窗 -->
    <FeedbackDialog
      v-model="feedbackDialogOpen"
      :message-id="feedbackTargetMsg?.message_id || ''"
      @submitted="onFeedbackSubmitted"
    />

    <!-- 大图预览 -->
    <ElImageViewer
      v-if="previewVisible"
      :url-list="previewImages"
      :initial-index="previewIndex"
      @close="previewVisible = false"
    />
  </div>
</template>
