<!--
  M11 B 端内部问答工作台页面（InternalChatPage.vue）。

  所属模块：M11 B 端后台（对应 docs/specs/M11 §3.2）
  核心职责：
    - 左侧历史会话栏（新建 / 切换 / 清空 / 删除）+ 右侧问答工作区。
    - 顶部工具条支持可见性收窄切换（全部 / 仅公开模拟 C 端 / 仅内部），模拟 C 端时展示醒目橙色提示条。
    - 复用公共 `MarkdownRenderer` 与 `CitationCardList(mode="b_end")`，支持点击「查看原文档」直达文档详情抽屉、
      非阻塞尾随自校验重核（`strict_verify`）与 B 端内部点赞/点踩反馈闭环。
-->
<script setup lang="ts">
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { ElImageViewer, ElMessage, ElMessageBox } from 'element-plus'
import {
  CATEGORY_OPTIONS,
  CitationCardList,
  MarkdownRenderer,
  REASON_TAG_OPTIONS,
  type ChatMessage,
  type DestinationNode,
  type ReasonTagCode,
  type VisibilityFilter,
} from '@travel-kb/shared'
import { bDictApi, bFeedbackApi } from '@/api/bApi'
import { useBChatStore } from '@/stores/bChat'

const router = useRouter()
const store = useBChatStore()

const destinations = ref<DestinationNode[]>([])
const inputText = ref('')
const messagesEl = ref<HTMLElement | null>(null)
const highlightedCite = ref<{ msgId: string; index: number } | null>(null)

// 图片预览
const previewVisible = ref(false)
const previewImages = ref<string[]>([])
const previewIndex = ref(0)

// 内部点踩弹窗
const fbDialogOpen = ref(false)
const fbTargetMsg = ref<ChatMessage | null>(null)
const fbReasons = ref<ReasonTagCode[]>([])
const fbComment = ref('')
const fbSubmitting = ref(false)

const visOptions: Array<{ label: string; value: VisibilityFilter }> = [
  { label: '全部资料', value: 'all' },
  { label: '仅公开（模拟 C 端）', value: 'public' },
  { label: '仅内部', value: 'internal' },
]

const cascaderProps = {
  value: 'full_path',
  label: 'name',
  children: 'children',
  checkStrictly: true,
  emitPath: false,
}

function scrollToBottom() {
  nextTick(() => {
    if (messagesEl.value) messagesEl.value.scrollTop = messagesEl.value.scrollHeight
  })
}

async function handleSend() {
  if (store.isBusy) {
    store.stopStreaming()
    return
  }
  const q = inputText.value.trim()
  if (!q) return
  inputText.value = ''
  await store.sendQuery(q)
  scrollToBottom()
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Enter' && !e.shiftKey) {
    e.preventDefault()
    void handleSend()
  }
}

async function handleClear() {
  try {
    await ElMessageBox.confirm('确定清空当前内部会话的展示历史吗？（保留审计证据）', '清空会话', {
      type: 'warning',
    })
    await store.clearActiveSession()
    ElMessage.success('已清空当前对话')
  } catch {
    // 取消
  }
}

async function handleDelete(sid: string) {
  try {
    await ElMessageBox.confirm('确定删除该会话吗？', '删除会话', { type: 'warning' })
    await store.deleteSession(sid)
    ElMessage.success('已删除会话')
  } catch {
    // 取消
  }
}

function handleOpenDoc(docId: number) {
  void router.push({ path: '/documents', query: { openDocId: String(docId) } })
}

function handleImageClick(url: string, allUrls: string[]) {
  previewImages.value = allUrls.length > 0 ? allUrls : [url]
  previewIndex.value = Math.max(0, previewImages.value.indexOf(url))
  previewVisible.value = true
}

async function handleCopy(msg: ChatMessage) {
  const plain = msg.content.replace(/\{\{IMG:img_[a-zA-Z0-9_-]+\}\}/g, '').trim()
  await navigator.clipboard.writeText(plain)
  ElMessage.success('已复制回答')
}

async function handleThumbUp(msg: ChatMessage) {
  if (!msg.message_id || msg.message_id.startsWith('tmp_')) return
  await bFeedbackApi.submit({ message_id: msg.message_id, rating: 'up' })
  msg.feedbackRating = 'up'
  ElMessage.success('已提交正面反馈')
}

function openThumbDown(msg: ChatMessage) {
  if (!msg.message_id || msg.message_id.startsWith('tmp_')) return
  fbTargetMsg.value = msg
  fbReasons.value = []
  fbComment.value = ''
  fbDialogOpen.value = true
}

async function submitThumbDown() {
  if (!fbTargetMsg.value || fbReasons.value.length === 0) {
    ElMessage.warning('请至少勾选一个原因标签')
    return
  }
  fbSubmitting.value = true
  try {
    await bFeedbackApi.submit({
      message_id: fbTargetMsg.value.message_id,
      rating: 'down',
      reason_tags: fbReasons.value,
      comment: fbComment.value.trim() || undefined,
    })
    fbTargetMsg.value.feedbackRating = 'down'
    fbDialogOpen.value = false
    ElMessage.success('内部纠错反馈已入库')
  } finally {
    fbSubmitting.value = false
  }
}

watch(
  () => store.activeMessages.map((m) => m.content.length).join(','),
  () => scrollToBottom()
)

onMounted(async () => {
  await Promise.allSettled([
    store.loadSessions(),
    bDictApi.getDestinationsTree().then((res) => (destinations.value = res)),
  ])
  if (store.sessions.length > 0 && !store.activeSessionId) {
    await store.selectSession(store.sessions[0].session_id)
  }
})

onBeforeUnmount(() => store.stopStreaming())
</script>

<template>
  <div class="b-chat-container">
    <!-- 左侧内部会话栏 -->
    <aside class="b-chat-left">
      <div class="b-chat-left-head">
        <strong>内部会话</strong>
        <el-button size="small" type="primary" @click="store.createSession()">+ 新建</el-button>
      </div>
      <div class="b-chat-sess-list">
        <div v-if="store.sessions.length === 0" class="b-chat-empty">暂无内部会话</div>
        <div
          v-for="s in store.sessions"
          :key="s.session_id"
          class="b-chat-sess-item"
          :class="{ active: s.session_id === store.activeSessionId }"
          @click="store.selectSession(s.session_id)"
        >
          <span class="b-chat-sess-title">{{ s.title || '下一站去哪' }}</span>
          <button type="button" class="b-chat-sess-del" @click.stop="handleDelete(s.session_id)">×</button>
        </div>
      </div>
      <div class="b-chat-left-foot">
        <el-button
          size="small"
          style="width: 100%"
          :disabled="!store.activeSessionId || store.activeMessages.length === 0"
          @click="handleClear"
        >
          清空当前对话
        </el-button>
      </div>
    </aside>

    <!-- 右侧内部问答主区 -->
    <section class="b-chat-right">
      <div class="b-chat-toolbar">
        <el-segmented v-model="store.visibilityFilter" :options="visOptions" :disabled="store.isBusy" />
        <div class="b-toolbar-filters">
          <el-cascader
            v-model="store.selectedDestPath"
            :options="destinations"
            :props="cascaderProps"
            clearable
            size="small"
            placeholder="全部目的地"
            style="width: 170px"
          />
          <el-select
            v-model="store.selectedCategory"
            clearable
            size="small"
            placeholder="全部品类"
            style="width: 120px"
          >
            <el-option v-for="c in CATEGORY_OPTIONS" :key="c.code" :label="c.label" :value="c.code" />
          </el-select>
          <div class="b-web-toggle">
            <el-switch v-model="store.webSearchEnabled" size="small" />
            <span>联网搜索</span>
          </div>
        </div>
      </div>

      <div v-if="store.visibilityFilter === 'public'" class="b-sim-banner">
        ⚠️ 当前正在模拟 C 端视角，仅检索公开（public）且有效期内的资料，已严格隔离内部底价与操作 SOP。
      </div>

      <div ref="messagesEl" class="b-chat-messages">
        <div v-if="store.activeMessages.length === 0" class="b-chat-welcome">
          <h3>内部问答工作台</h3>
          <p>支持切换「全部 / 仅公开(模拟 C 端) / 仅内部」视角，快速核对内部协议底价与 C 端召回效果。</p>
        </div>

        <template v-else>
          <div v-for="msg in store.activeMessages" :key="msg.message_id" class="b-msg-row" :class="msg.role">
            <div v-if="msg.role === 'user'" class="b-bubble-user">{{ msg.content }}</div>
            <div v-else class="b-bubble-ai">
              <div v-if="msg.stageText && !msg.content" class="b-stage-tip">{{ msg.stageText }}</div>
              <MarkdownRenderer
                v-if="msg.content"
                :content="msg.content"
                :image-url-map="store.imageUrlMap"
                @citation-click="(idx) => (highlightedCite = { msgId: msg.message_id, index: idx })"
                @image-click="handleImageClick"
              />
              <div v-if="msg.isChecking" class="b-stage-tip checking">{{ msg.stageText }}</div>
              <div v-if="msg.errorMsg" class="b-err-tip">⚠️ {{ msg.errorMsg }}</div>

              <div
                v-if="!msg.isStreaming && msg.self_check_passed === false && msg.verification_warning"
                class="b-warn-bar"
              >
                <span>⚠️ {{ msg.verification_warning }}</span>
                <el-button
                  v-if="msg.origQuery"
                  size="small"
                  type="warning"
                  plain
                  @click="store.sendQuery(msg.origQuery, { strictVerify: true })"
                >
                  基于来源重新核对
                </el-button>
              </div>

              <CitationCardList
                :citations="msg.citations ?? []"
                :source-type="msg.source_type"
                :intent="msg.intent"
                mode="b_end"
                :image-url-map="store.imageUrlMap"
                :highlighted-index="highlightedCite?.msgId === msg.message_id ? highlightedCite.index : null"
                @open-doc="handleOpenDoc"
                @image-click="handleImageClick"
              />

              <div v-if="!msg.isStreaming && msg.content" class="b-msg-actions">
                <div style="display: flex; gap: 6px">
                  <el-button size="small" text @click="handleCopy(msg)">📋 复制</el-button>
                  <el-button
                    size="small"
                    text
                    :type="msg.feedbackRating === 'up' ? 'success' : undefined"
                    @click="handleThumbUp(msg)"
                  >
                    👍 准确
                  </el-button>
                  <el-button
                    size="small"
                    text
                    :type="msg.feedbackRating === 'down' ? 'danger' : undefined"
                    @click="openThumbDown(msg)"
                  >
                    👎 纠错
                  </el-button>
                </div>
                <span v-if="msg.latency_ms" class="b-latency">
                  耗时 {{ (msg.latency_ms / 1000).toFixed(2) }}s
                </span>
              </div>
            </div>
          </div>
        </template>
      </div>

      <div class="b-chat-input">
        <el-input
          v-model="inputText"
          type="textarea"
          :rows="2"
          maxlength="1000"
          resize="none"
          placeholder="输入内部业务提问，如：九寨沟协议酒店旺季底价与退改规则...（Enter 发送）"
          @keydown="handleKeydown"
        />
        <el-button
          :type="store.isBusy ? 'danger' : 'primary'"
          style="height: 54px; min-width: 96px"
          @click="handleSend"
        >
          {{ store.isBusy ? '停止生成' : '发送' }}
        </el-button>
      </div>
    </section>

    <el-dialog v-model="fbDialogOpen" title="提交内部问答纠错反馈" width="440px">
      <el-checkbox-group v-model="fbReasons" style="margin-bottom: 12px">
        <el-checkbox v-for="r in REASON_TAG_OPTIONS" :key="r.code" :value="r.code">{{ r.label }}</el-checkbox>
      </el-checkbox-group>
      <el-input v-model="fbComment" type="textarea" :rows="3" maxlength="500" placeholder="补充说明（选填）" />
      <template #footer>
        <el-button @click="fbDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="fbSubmitting" @click="submitThumbDown">提交</el-button>
      </template>
    </el-dialog>

    <ElImageViewer
      v-if="previewVisible"
      :url-list="previewImages"
      :initial-index="previewIndex"
      @close="previewVisible = false"
    />
  </div>
</template>

<style scoped>
.b-chat-container {
  height: calc(100vh - 92px);
  display: flex;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 12px;
  overflow: hidden;
}
.b-chat-left {
  width: 248px;
  border-right: 1px solid #e2e8f0;
  background: #f8fafc;
  display: flex;
  flex-direction: column;
}
.b-chat-left-head {
  padding: 12px 14px;
  border-bottom: 1px solid #e2e8f0;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.b-chat-sess-list {
  flex: 1;
  overflow-y: auto;
  padding: 8px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.b-chat-empty {
  text-align: center;
  color: #94a3b8;
  font-size: 12.5px;
  padding: 24px 8px;
}
.b-chat-sess-item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  padding: 8px 10px;
  border-radius: 8px;
  font-size: 13px;
  cursor: pointer;
}
.b-chat-sess-item:hover {
  background: #e2e8f0;
}
.b-chat-sess-item.active {
  background: #eff6ff;
  color: #1d4ed8;
  font-weight: 600;
}
.b-chat-sess-title {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.b-chat-sess-del {
  border: none;
  background: transparent;
  color: #94a3b8;
  cursor: pointer;
}
.b-chat-left-foot {
  padding: 10px;
  border-top: 1px solid #e2e8f0;
}
.b-chat-right {
  flex: 1;
  min-width: 0;
  display: flex;
  flex-direction: column;
}
.b-chat-toolbar {
  padding: 10px 16px;
  border-bottom: 1px solid #e2e8f0;
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
}
.b-toolbar-filters {
  display: flex;
  align-items: center;
  gap: 8px;
}
.b-web-toggle {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: #475569;
}
.b-sim-banner {
  padding: 8px 16px;
  background: #fffbeb;
  border-bottom: 1px solid #fde68a;
  color: #92400e;
  font-size: 12.5px;
}
.b-chat-messages {
  flex: 1;
  overflow-y: auto;
  padding: 18px 22px;
  background: #f8fafc;
  display: flex;
  flex-direction: column;
  gap: 14px;
}
.b-chat-welcome {
  margin: auto;
  text-align: center;
  color: #64748b;
}
.b-msg-row {
  display: flex;
}
.b-msg-row.user {
  justify-content: flex-end;
}
.b-bubble-user {
  max-width: 70%;
  padding: 10px 14px;
  border-radius: 12px 12px 2px 12px;
  background: #2563eb;
  color: #ffffff;
  font-size: 13.5px;
  white-space: pre-wrap;
}
.b-bubble-ai {
  max-width: 85%;
  background: #ffffff;
  border: 1px solid #e2e8f0;
  border-radius: 2px 12px 12px 12px;
  padding: 12px 15px;
}
.b-stage-tip {
  font-size: 12px;
  color: #2563eb;
}
.b-stage-tip.checking {
  margin-top: 8px;
  color: #b45309;
}
.b-err-tip {
  margin-top: 8px;
  font-size: 12.5px;
  color: #dc2626;
}
.b-warn-bar {
  margin-top: 10px;
  padding: 8px 12px;
  border-radius: 8px;
  background: #fffbeb;
  border: 1px solid #fde68a;
  color: #92400e;
  font-size: 12.5px;
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
}
.b-msg-actions {
  margin-top: 8px;
  padding-top: 6px;
  border-top: 1px solid #f1f5f9;
  display: flex;
  justify-content: space-between;
  align-items: center;
}
.b-latency {
  font-size: 11.5px;
  color: #94a3b8;
}
.b-chat-input {
  padding: 12px 16px;
  border-top: 1px solid #e2e8f0;
  display: flex;
  gap: 10px;
}
</style>
