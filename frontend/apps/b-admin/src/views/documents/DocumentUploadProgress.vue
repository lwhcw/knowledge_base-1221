<!--
  M11 知识库文档上传与后台入库进度展示组件（DocumentUploadProgress.vue）。

  所属模块：M11 B 端后台（文档上传与异步解析进度面板）
  核心职责：
    - 统一承载单文件上传、新版本替换、批量多文件上传以及从列表重新打开的后台入库进度视图。
    - 两阶段真实进度展示：
        1. 第一阶段（文件上传）：基于 Axios `onUploadProgress` 展示 0%–100% 真实进度（total 未知时
           切换不确定进度动画），区分「正在上传」「等待服务器确认」「服务器已接收」。
        2. 第二阶段（知识入库）：基于后端真实状态（`pending` / `processing` / `ready|active` / `failed`）
           使用 Element Plus 不确定进度条、步骤条与真实耗时展示，严禁伪造百分比或细粒度阶段。
    - 全组件采用 Element Plus 图标与局部作用域样式，禁止使用 Emoji 作为正式界面图标。
-->
<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  CircleCheckFilled,
  CircleCloseFilled,
  Clock,
  Document,
  Loading,
  RefreshRight,
  View,
  WarningFilled,
} from '@element-plus/icons-vue'
import {
  formatElapsedChinese,
  formatElapsedClock,
  formatFileSize,
  isTrackItemBackendActive,
  isTrackItemTransferring,
} from '@/composables/useIngestProgress'
import type { IngestErrorKind, IngestTrackItem } from '@/types/admin'

const props = defineProps<{
  /** 待展示的追踪任务列表（1 项为单文件/新版本视图，多项为批量汇总视图）。 */
  items: IngestTrackItem[]
  /** 轮询网络异常时的柔和重连提示（为空表示正常）。 */
  syncError?: string
  /** 当前是否有正在传输中的文件，用于控制取消按钮与关闭提示。 */
  isTransferring?: boolean
}>()

const emit = defineEmits<{
  /** 点击失败项的「重试 / 重新入库」按钮。 */
  (e: 'retry', item: IngestTrackItem): void
  /** 点击成功态的「查看文档」按钮。 */
  (e: 'view-doc', docId: number): void
  /** 点击「转入后台运行」按钮。 */
  (e: 'background'): void
  /** 点击「完成」或关闭按钮。 */
  (e: 'done'): void
  /** 点击「取消上传」中止正在进行的文件传输。 */
  (e: 'cancel-upload'): void
}>()

const nowTs = ref(Date.now())
let clockTimer: number | null = null

const isBatch = computed(() => props.items.length > 1)
const singleItem = computed(() => props.items[0] ?? null)

const hasAnyActive = computed(() =>
  props.items.some((item) => isTrackItemTransferring(item) || isTrackItemBackendActive(item))
)

const batchSummary = computed(() => {
  const total = props.items.length
  let completed = 0
  let processing = 0
  let waiting = 0
  let failed = 0
  for (const item of props.items) {
    if (item.phase === 'completed') completed += 1
    else if (item.phase === 'failed') failed += 1
    else if (item.phase === 'waiting') waiting += 1
    else processing += 1
  }
  const percent = total > 0 ? Math.round((completed / total) * 100) : 0
  return { total, completed, processing, waiting, failed, percent }
})

const canSendToBackground = computed(() =>
  !props.isTransferring && props.items.some(isTrackItemBackendActive)
)

const allSettled = computed(
  () =>
    props.items.length > 0 &&
    props.items.every((item) => item.phase === 'completed' || item.phase === 'failed')
)

function getExtColor(ext: string): string {
  const lower = ext.toLowerCase()
  if (lower === 'pdf') return '#dc2626'
  if (lower === 'docx') return '#2563eb'
  if (lower === 'md') return '#0f766e'
  return '#475569'
}

function getElapsedMs(item: IngestTrackItem): number {
  const end = item.finishedAt ?? nowTs.value
  return Math.max(0, end - item.startedAt)
}

function getErrorKindLabel(kind: IngestErrorKind | null): string {
  switch (kind) {
    case 'validation':
      return '文件格式校验失败'
    case 'transfer':
      return '文件传输失败'
    case 'parse':
      return '后台解析失败'
    case 'ingest':
      return '已登记文档入库失败'
    case 'network_unknown':
      return '网络请求状态未知'
    default:
      return '处理失败'
  }
}

/** 获取单任务当前执行的真实中文状态文案（严格基于真实状态，不编造进度）。 */
function getCurrentTaskText(item: IngestTrackItem): string {
  if (item.phase === 'waiting') return '等待上传'
  if (item.phase === 'validating') return '正在校验文件格式与大小'
  if (item.phase === 'uploading') {
    if (item.uploadTotal && item.uploadTotal > 0) {
      return `正在上传文件，已上传 ${formatFileSize(item.uploadLoaded)} / ${formatFileSize(item.uploadTotal)}`
    }
    return `正在上传文件，已上传 ${formatFileSize(item.uploadLoaded)}`
  }
  if (item.phase === 'confirming') return '文件传输完成，正在等待服务器确认'
  if (item.phase === 'pending') {
    if (item.mode === 'replace' && item.version && item.currentVersion) {
      return `新版本 v${item.version} 上传成功，正在等待后台解析（当前 v${item.currentVersion} 继续提供服务）`
    }
    return '文件上传成功，正在等待后台任务执行'
  }
  if (item.phase === 'processing') {
    if (item.stageHint) return item.stageHint
    if (item.mode === 'replace' && item.version && item.currentVersion) {
      return `正在解析新版本 v${item.version}，当前 v${item.currentVersion} 版本继续提供服务`
    }
    return '正在进行文档解析与知识入库，请稍候'
  }
  if (item.phase === 'completed') {
    if (item.mode === 'replace' && item.version) {
      return `新版本 v${item.version} 已成功发布`
    }
    return '文档解析及知识入库完成'
  }
  // failed
  if (item.mode === 'replace' && item.currentVersion) {
    return `新版本入库失败，当前 v${item.currentVersion} 版本仍可正常使用`
  }
  return item.errorMsg || '文档入库失败'
}

/** 计算单文件 5 步清单中每一步的状态。 */
function getStepStatus(
  item: IngestTrackItem,
  stepIndex: number
): 'done' | 'active' | 'pending' | 'error' {
  // 0: 文件校验完成 | 1: 文件上传 | 2: 等待后台解析 | 3: 知识入库 | 4: 入库完成
  if (item.phase === 'failed') {
    if (item.errorKind === 'validation') {
      return stepIndex === 0 ? 'error' : 'pending'
    }
    if (item.errorKind === 'transfer' || item.errorKind === 'network_unknown') {
      if (stepIndex === 0) return 'done'
      return stepIndex === 1 ? 'error' : 'pending'
    }
    // 后台解析/入库失败
    if (stepIndex <= 2) return 'done'
    return stepIndex === 3 ? 'error' : 'pending'
  }

  const orderMap: Record<IngestTrackItem['phase'], number> = {
    waiting: -1,
    validating: 0,
    uploading: 1,
    confirming: 1,
    pending: 2,
    processing: 3,
    completed: 5,
    failed: 3,
  }
  const current = orderMap[item.phase]
  if (stepIndex < current) return 'done'
  if (stepIndex === current) return 'active'
  return 'pending'
}

function getStatusTagType(item: IngestTrackItem): 'info' | 'primary' | 'success' | 'danger' {
  if (item.phase === 'completed') return 'success'
  if (item.phase === 'failed') return 'danger'
  if (item.phase === 'waiting') return 'info'
  return 'primary'
}

function getStatusTagLabel(item: IngestTrackItem): string {
  switch (item.phase) {
    case 'waiting':
      return '等待上传'
    case 'validating':
      return '校验中'
    case 'uploading':
      return '上传中'
    case 'confirming':
      return '服务器确认中'
    case 'pending':
      return '等待解析'
    case 'processing':
      return '解析入库中'
    case 'completed':
      return '入库完成'
    case 'failed':
      return '处理失败'
  }
}

onMounted(() => {
  clockTimer = window.setInterval(() => {
    if (hasAnyActive.value) {
      nowTs.value = Date.now()
    }
  }, 1000)
})

onBeforeUnmount(() => {
  if (clockTimer !== null) {
    window.clearInterval(clockTimer)
    clockTimer = null
  }
})
</script>

<template>
  <div class="ingest-progress-root">
    <!-- 网络轮询同步异常提示条（绝不误判为入库失败） -->
    <el-alert
      v-if="syncError"
      :title="syncError"
      type="warning"
      show-icon
      :closable="false"
      class="sync-alert"
    />

    <!-- ==================== 单文件 / 新版本替换视图 ==================== -->
    <template v-if="!isBatch && singleItem">
      <!-- 文件基础信息卡片 -->
      <div class="file-header-card">
        <div class="file-header-left">
          <el-icon class="file-ext-icon" :style="{ color: getExtColor(singleItem.fileExt) }">
            <Document />
          </el-icon>
          <div class="file-meta">
            <el-tooltip :content="singleItem.fileName" placement="top" :show-after="400">
              <div class="file-name-ellipsis">{{ singleItem.fileName }}</div>
            </el-tooltip>
            <div class="file-sub-row">
              <span v-if="singleItem.fileSize > 0">{{ formatFileSize(singleItem.fileSize) }}</span>
              <span v-if="singleItem.mode === 'replace' && singleItem.currentVersion" class="ver-note">
                当前生效版本：v{{ singleItem.currentVersion }}
                <template v-if="singleItem.version">
                  &nbsp;·&nbsp;目标版本：v{{ singleItem.version }}
                </template>
              </span>
              <span v-else-if="singleItem.version" class="ver-note">版本：v{{ singleItem.version }}</span>
            </div>
          </div>
        </div>
        <el-tag :type="getStatusTagType(singleItem)" effect="light" size="small">
          {{ getStatusTagLabel(singleItem) }}
        </el-tag>
      </div>

      <!-- 版本替换专属提示 -->
      <el-alert
        v-if="singleItem.mode === 'replace' && (singleItem.phase === 'pending' || singleItem.phase === 'processing')"
        :title="`正在解析新版本 v${singleItem.version ?? (singleItem.currentVersion ?? 1) + 1}，当前 v${singleItem.currentVersion} 版本继续提供服务。`"
        type="info"
        show-icon
        :closable="false"
        class="replace-alert"
      />
      <el-alert
        v-else-if="singleItem.mode === 'replace' && singleItem.phase === 'failed'"
        :title="`新版本入库失败，当前 v${singleItem.currentVersion} 版本仍可正常使用。`"
        type="error"
        show-icon
        :closable="false"
        class="replace-alert"
      />
      <el-alert
        v-else-if="singleItem.mode === 'replace' && singleItem.phase === 'completed'"
        :title="`新版本 v${singleItem.version} 已成功发布。`"
        type="success"
        show-icon
        :closable="false"
        class="replace-alert"
      />

      <!-- 阶段一：真实文件上传进度 / 阶段二：后台知识入库动态进度 -->
      <div class="progress-stage-box">
        <div class="progress-stage-header">
          <span class="stage-label">
            {{
              singleItem.phase === 'uploading' || singleItem.phase === 'confirming' || singleItem.phase === 'validating'
                ? '阶段 1 / 2：文件上传进度'
                : singleItem.phase === 'completed'
                  ? '阶段 2 / 2：知识入库完成'
                  : singleItem.phase === 'failed'
                    ? '任务已终止'
                    : '阶段 2 / 2：后台文档解析与知识入库'
            }}
          </span>
          <span
            v-if="singleItem.phase === 'uploading' && singleItem.uploadTotal"
            class="stage-percent"
          >
            {{ singleItem.uploadPercent }}%
          </span>
          <span v-else-if="singleItem.phase === 'confirming'" class="stage-percent">100%</span>
          <span v-else-if="singleItem.phase === 'completed'" class="stage-percent is-success">100%</span>
        </div>

        <!-- 真实上传进度条（total 可用时 0~100%，不可用时不确定动画） -->
        <el-progress
          v-if="singleItem.phase === 'uploading' || singleItem.phase === 'validating'"
          :percentage="singleItem.uploadTotal ? singleItem.uploadPercent : 50"
          :indeterminate="!singleItem.uploadTotal || singleItem.phase === 'validating'"
          :duration="2"
          :stroke-width="10"
          :show-text="false"
        />
        <!-- 服务器确认中 -->
        <el-progress
          v-else-if="singleItem.phase === 'confirming'"
          :percentage="100"
          :indeterminate="true"
          :duration="2"
          :stroke-width="10"
          :show-text="false"
        />
        <!-- 后台解析入库中（不确定动态进度条，严禁虚假百分比） -->
        <el-progress
          v-else-if="singleItem.phase === 'pending' || singleItem.phase === 'processing'"
          :percentage="50"
          :indeterminate="true"
          :duration="2.4"
          :stroke-width="10"
          :show-text="false"
        />
        <!-- 完成 -->
        <el-progress
          v-else-if="singleItem.phase === 'completed'"
          :percentage="100"
          status="success"
          :stroke-width="10"
          :show-text="false"
        />
        <!-- 失败 -->
        <el-progress
          v-else
          :percentage="100"
          status="exception"
          :stroke-width="10"
          :show-text="false"
        />

        <!-- 进度条下方实时展示当前执行任务文字 -->
        <div class="current-task-caption" :class="`is-${singleItem.phase}`">
          {{ getCurrentTaskText(singleItem) }}
        </div>
      </div>

      <!-- 步骤状态清单 -->
      <div class="step-list-box">
        <div
          v-for="(step, idx) in [
            { title: '文件校验完成', desc: '' },
            {
              title:
                singleItem.phase === 'uploading'
                  ? '正在上传文件'
                  : singleItem.phase === 'confirming'
                    ? '文件传输完成，等待服务器确认'
                    : '文件上传完成',
              desc: '',
            },
            { title: '等待后台解析', desc: '' },
            {
              title: '文档解析与知识入库',
              desc: '包含文字识别、图片提取、文档分块、向量生成及知识图谱构建等处理。',
            },
            { title: '入库完成', desc: '' },
          ]"
          :key="idx"
          class="step-row"
          :class="`step-${getStepStatus(singleItem, idx)}`"
        >
          <el-icon class="step-icon" :class="{ 'is-spin': getStepStatus(singleItem, idx) === 'active' }">
            <CircleCheckFilled v-if="getStepStatus(singleItem, idx) === 'done'" />
            <Loading v-else-if="getStepStatus(singleItem, idx) === 'active'" />
            <CircleCloseFilled v-else-if="getStepStatus(singleItem, idx) === 'error'" />
            <Clock v-else />
          </el-icon>
          <div class="step-content">
            <div class="step-title">{{ step.title }}</div>
            <div
              v-if="step.desc && (getStepStatus(singleItem, idx) === 'active' || singleItem.phase === 'pending')"
              class="step-desc"
            >
              {{ step.desc }}
            </div>
          </div>
        </div>
      </div>

      <!-- 入库成功真实资产统计卡片（仅展示后端真实返回的非空字段） -->
      <div v-if="singleItem.phase === 'completed'" class="result-summary-card is-success">
        <div class="summary-grid">
          <div class="summary-kv">
            <span class="kv-label">文件名称</span>
            <span class="kv-val">{{ singleItem.fileName }}</span>
          </div>
          <div v-if="singleItem.version !== null" class="summary-kv">
            <span class="kv-label">文档版本</span>
            <span class="kv-val">v{{ singleItem.version }}</span>
          </div>
          <div v-if="singleItem.chunkCount !== null" class="summary-kv">
            <span class="kv-label">文档切片</span>
            <span class="kv-val">{{ singleItem.chunkCount }} 个</span>
          </div>
          <div v-if="singleItem.imageCount !== null" class="summary-kv">
            <span class="kv-label">提取图片</span>
            <span class="kv-val">{{ singleItem.imageCount }} 张</span>
          </div>
          <div v-if="singleItem.entityCount !== null" class="summary-kv">
            <span class="kv-label">知识实体</span>
            <span class="kv-val">{{ singleItem.entityCount }} 个</span>
          </div>
          <div class="summary-kv">
            <span class="kv-label">处理耗时</span>
            <span class="kv-val">{{ formatElapsedChinese(getElapsedMs(singleItem)) }}</span>
          </div>
        </div>
      </div>

      <!-- 失败详情卡片（区分错误类别，展示后端真实 error_msg） -->
      <div v-if="singleItem.phase === 'failed'" class="result-summary-card is-failed">
        <div class="failed-header">
          <el-icon><WarningFilled /></el-icon>
          <span>{{ getErrorKindLabel(singleItem.errorKind) }}</span>
        </div>
        <div class="failed-reason">{{ singleItem.errorMsg || '文档处理失败，请检查后重试' }}</div>
      </div>

      <!-- 已耗时提示 -->
      <div class="elapsed-footer">
        <el-icon><Clock /></el-icon>
        <span>已耗时 {{ formatElapsedClock(getElapsedMs(singleItem)) }}</span>
      </div>
    </template>

    <!-- ==================== 批量上传任务进度面板 ==================== -->
    <template v-else-if="isBatch">
      <div class="batch-summary-card">
        <div class="batch-counters">
          <span class="counter-item">共 <strong>{{ batchSummary.total }}</strong> 份文档</span>
          <span class="counter-item is-success">已完成 <strong>{{ batchSummary.completed }}</strong> 份</span>
          <span class="counter-item is-primary">处理中 <strong>{{ batchSummary.processing }}</strong> 份</span>
          <span class="counter-item is-muted">等待上传 <strong>{{ batchSummary.waiting }}</strong> 份</span>
          <span class="counter-item is-danger">失败 <strong>{{ batchSummary.failed }}</strong> 份</span>
        </div>
        <div class="batch-overall-bar">
          <el-progress
            :percentage="batchSummary.percent"
            :status="
              batchSummary.completed === batchSummary.total
                ? 'success'
                : batchSummary.failed > 0 && batchSummary.processing === 0 && batchSummary.waiting === 0
                  ? 'exception'
                  : undefined
            "
            :stroke-width="10"
          />
        </div>
      </div>

      <div class="batch-item-list">
        <div
          v-for="item in items"
          :key="item.key"
          class="batch-item-card"
          :class="`is-${item.phase}`"
        >
          <div class="batch-item-top">
            <div class="batch-item-info">
              <el-icon class="batch-file-icon" :style="{ color: getExtColor(item.fileExt) }">
                <Document />
              </el-icon>
              <el-tooltip :content="item.fileName" placement="top" :show-after="400">
                <span class="batch-file-name">{{ item.fileName }}</span>
              </el-tooltip>
              <span v-if="item.fileSize > 0" class="batch-file-size">{{ formatFileSize(item.fileSize) }}</span>
            </div>
            <div class="batch-item-right">
              <el-tag :type="getStatusTagType(item)" size="small" effect="light">
                {{ getStatusTagLabel(item) }}
              </el-tag>
              <el-button
                v-if="item.phase === 'failed' && item.canRetry"
                size="small"
                type="warning"
                plain
                :icon="RefreshRight"
                @click="emit('retry', item)"
              >
                重试
              </el-button>
            </div>
          </div>

          <div class="batch-item-progress">
            <el-progress
              v-if="item.phase === 'uploading' || item.phase === 'validating'"
              :percentage="item.uploadTotal ? item.uploadPercent : 50"
              :indeterminate="!item.uploadTotal || item.phase === 'validating'"
              :duration="2"
              :stroke-width="6"
              :show-text="Boolean(item.uploadTotal)"
            />
            <el-progress
              v-else-if="item.phase === 'confirming' || item.phase === 'pending' || item.phase === 'processing'"
              :percentage="50"
              :indeterminate="true"
              :duration="2.2"
              :stroke-width="6"
              :show-text="false"
            />
            <el-progress
              v-else-if="item.phase === 'completed'"
              :percentage="100"
              status="success"
              :stroke-width="6"
            />
            <el-progress
              v-else-if="item.phase === 'failed'"
              :percentage="100"
              status="exception"
              :stroke-width="6"
              :show-text="false"
            />
            <el-progress
              v-else
              :percentage="0"
              :stroke-width="6"
              :show-text="false"
            />
          </div>

          <div class="batch-item-caption" :class="`is-${item.phase}`">
            <el-icon v-if="item.phase === 'completed'"><CircleCheckFilled /></el-icon>
            <el-icon v-else-if="item.phase === 'failed'"><CircleCloseFilled /></el-icon>
            <el-icon v-else-if="item.phase === 'waiting'"><Clock /></el-icon>
            <el-icon v-else class="is-spin"><Loading /></el-icon>
            <span>{{ getCurrentTaskText(item) }}</span>
          </div>
        </div>
      </div>
    </template>

    <!-- 底部操作区 -->
    <div class="progress-actions">
      <div class="progress-actions-left">
        <span v-if="isTransferring" class="transfer-guard-tip">
          文件正在上传中，请勿关闭窗口
        </span>
      </div>
      <div class="progress-actions-right">
        <el-button v-if="isTransferring" type="danger" plain @click="emit('cancel-upload')">
          取消上传
        </el-button>
        <el-button
          v-if="!isBatch && singleItem && singleItem.phase === 'failed' && singleItem.canRetry"
          type="warning"
          :icon="RefreshRight"
          @click="emit('retry', singleItem)"
        >
          {{ singleItem.docId ? '重新入库' : '重试上传' }}
        </el-button>
        <el-button
          v-if="canSendToBackground"
          type="primary"
          plain
          @click="emit('background')"
        >
          转入后台运行
        </el-button>
        <el-button
          v-if="!isBatch && singleItem && singleItem.phase === 'completed' && singleItem.docId"
          type="primary"
          plain
          :icon="View"
          @click="emit('view-doc', singleItem.docId)"
        >
          查看文档
        </el-button>
        <el-button
          v-if="allSettled"
          type="primary"
          @click="emit('done')"
        >
          完成
        </el-button>
      </div>
    </div>
  </div>
</template>

<style scoped>
.ingest-progress-root {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.sync-alert,
.replace-alert {
  margin-bottom: 0;
}

.file-header-card {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding: 12px 14px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}

.file-header-left {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
  flex: 1;
}

.file-ext-icon {
  font-size: 26px;
  flex-shrink: 0;
}

.file-meta {
  min-width: 0;
  flex: 1;
}

.file-name-ellipsis {
  font-size: 14px;
  font-weight: 600;
  color: #0f172a;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.file-sub-row {
  display: flex;
  align-items: center;
  gap: 10px;
  margin-top: 3px;
  font-size: 12px;
  color: #64748b;
}

.ver-note {
  color: #1e40af;
}

.progress-stage-box {
  padding: 14px;
  border-radius: 8px;
  background: #ffffff;
  border: 1px solid #e2e8f0;
}

.progress-stage-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
  margin-bottom: 8px;
}

.stage-label {
  font-size: 13px;
  font-weight: 600;
  color: #1e293b;
}

.stage-percent {
  font-size: 14px;
  font-weight: 700;
  color: #2563eb;
  font-variant-numeric: tabular-nums;
}

.stage-percent.is-success {
  color: #16a34a;
}

.current-task-caption {
  margin-top: 8px;
  font-size: 13px;
  color: #334155;
  line-height: 1.5;
}

.current-task-caption.is-completed {
  color: #15803d;
  font-weight: 500;
}

.current-task-caption.is-failed {
  color: #dc2626;
  font-weight: 500;
}

.step-list-box {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 12px 14px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}

.step-row {
  display: flex;
  align-items: flex-start;
  gap: 8px;
  font-size: 13px;
}

.step-icon {
  margin-top: 2px;
  font-size: 16px;
  flex-shrink: 0;
}

.step-done {
  color: #16a34a;
}

.step-active {
  color: #2563eb;
  font-weight: 600;
}

.step-pending {
  color: #94a3b8;
}

.step-error {
  color: #dc2626;
  font-weight: 600;
}

.step-content {
  flex: 1;
  min-width: 0;
}

.step-desc {
  margin-top: 3px;
  font-size: 12px;
  font-weight: 400;
  color: #64748b;
  line-height: 1.5;
}

.result-summary-card {
  padding: 12px 14px;
  border-radius: 8px;
}

.result-summary-card.is-success {
  background: #f0fdf4;
  border: 1px solid #bbf7d0;
}

.result-summary-card.is-failed {
  background: #fef2f2;
  border: 1px solid #fecaca;
}

.summary-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 8px 16px;
}

.summary-kv {
  display: flex;
  align-items: center;
  gap: 8px;
  font-size: 12.5px;
  min-width: 0;
}

.kv-label {
  color: #64748b;
  flex-shrink: 0;
}

.kv-val {
  color: #0f172a;
  font-weight: 600;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.failed-header {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  font-weight: 600;
  color: #b91c1c;
  margin-bottom: 4px;
}

.failed-reason {
  font-size: 12.5px;
  color: #991b1b;
  line-height: 1.5;
  word-break: break-word;
}

.elapsed-footer {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12.5px;
  color: #64748b;
  font-variant-numeric: tabular-nums;
}

/* 批量模式样式 */
.batch-summary-card {
  padding: 12px 14px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}

.batch-counters {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  font-size: 13px;
  color: #334155;
  margin-bottom: 10px;
}

.counter-item.is-success strong {
  color: #16a34a;
}

.counter-item.is-primary strong {
  color: #2563eb;
}

.counter-item.is-muted strong {
  color: #64748b;
}

.counter-item.is-danger strong {
  color: #dc2626;
}

.batch-item-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
  max-height: 380px;
  overflow-y: auto;
  padding-right: 4px;
}

.batch-item-card {
  padding: 10px 12px;
  border-radius: 8px;
  border: 1px solid #e2e8f0;
  background: #ffffff;
}

.batch-item-card.is-failed {
  border-color: #fecaca;
  background: #fef2f2;
}

.batch-item-card.is-completed {
  border-color: #bbf7d0;
}

.batch-item-top {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  margin-bottom: 8px;
}

.batch-item-info {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  flex: 1;
}

.batch-file-icon {
  font-size: 18px;
  flex-shrink: 0;
}

.batch-file-name {
  font-size: 13px;
  font-weight: 600;
  color: #0f172a;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.batch-file-size {
  font-size: 12px;
  color: #64748b;
  flex-shrink: 0;
}

.batch-item-right {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-shrink: 0;
}

.batch-item-progress {
  margin-bottom: 6px;
}

.batch-item-caption {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: #475569;
}

.batch-item-caption.is-completed {
  color: #15803d;
}

.batch-item-caption.is-failed {
  color: #b91c1c;
}

.progress-actions {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
  padding-top: 8px;
  border-top: 1px solid #e2e8f0;
}

.transfer-guard-tip {
  font-size: 12px;
  color: #b45309;
}

.progress-actions-right {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-left: auto;
}

.is-spin {
  animation: ingest-spin 1.1s linear infinite;
}

@keyframes ingest-spin {
  from {
    transform: rotate(0deg);
  }
  to {
    transform: rotate(360deg);
  }
}
</style>
