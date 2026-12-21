<!--
  M11 反馈与知识缺口看板页面（FeedbackBoardPage.vue）。

  所属模块：M11 B 端后台（对应 docs/specs/M11 §3.4 & M08）
  核心职责：
    - 展示近 7/30 天 4 大 KPI 指标卡、本地 ECharts 双图表及多维筛选反馈明细表。
    - 为 `admin`/`editor` 角色提供 D3 不可变审计详情抽屉（触发 `feedback_audit_view` 审计日志）、
      一键跳转编辑关联文档/新建补充文档及处理状态闭环弹窗（支持 `resolved`/`ignored`/`pending` + `handle_note`）。
-->
<script setup lang="ts">
import { onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import { ElMessage } from 'element-plus'
import { MarkdownRenderer, REASON_TAG_OPTIONS } from '@travel-kb/shared'
import { bFeedbackApi } from '@/api/bApi'
import { useAuthStore } from '@/stores/auth'
import type { FeedbackDetailResp, FeedbackListItem, FeedbackStatsResp } from '@/types/admin'
import FeedbackCharts from './FeedbackCharts.vue'

const router = useRouter()
const authStore = useAuthStore()

const days = ref<7 | 30>(7)
const stats = ref<FeedbackStatsResp | null>(null)
const loadingList = ref(false)
const list = ref<FeedbackListItem[]>([])
const total = ref(0)

const filters = reactive({
  status: '',
  rating: '',
  reason_tag: '',
  client_type: '',
  page: 1,
  page_size: 20,
})

// 审计详情抽屉
const detailOpen = ref(false)
const detailLoading = ref(false)
const detailData = ref<FeedbackDetailResp | null>(null)

// 处理状态弹窗
const handleDialogOpen = ref(false)
const handleSubmitting = ref(false)
const handleTargetId = ref<number | null>(null)
const handleForm = reactive({
  status: 'resolved' as 'resolved' | 'ignored' | 'pending',
  handle_note: '',
})

const reasonLabelMap: Record<string, string> = Object.fromEntries(
  REASON_TAG_OPTIONS.map((r) => [r.code, r.label])
)

async function loadStats() {
  stats.value = await bFeedbackApi.stats(days.value)
}

async function loadList() {
  loadingList.value = true
  try {
    const params: Record<string, unknown> = { page: filters.page, page_size: filters.page_size }
    if (filters.status) params.status = filters.status
    if (filters.rating) params.rating = filters.rating
    if (filters.reason_tag) params.reason_tag = filters.reason_tag
    if (filters.client_type) params.client_type = filters.client_type
    const page = await bFeedbackApi.list(params)
    list.value = page.items ?? []
    total.value = page.total ?? 0
  } finally {
    loadingList.value = false
  }
}

async function openDetail(id: number) {
  if (!authStore.canWrite) {
    ElMessage.warning('仅 admin / editor 角色可查看不可变审计详情')
    return
  }
  detailOpen.value = true
  detailLoading.value = true
  try {
    detailData.value = await bFeedbackApi.detail(id)
  } finally {
    detailLoading.value = false
  }
}

function openHandleDialog(id: number, defaultStatus: 'resolved' | 'ignored' = 'resolved') {
  handleTargetId.value = id
  handleForm.status = defaultStatus
  handleForm.handle_note = ''
  handleDialogOpen.value = true
}

async function submitHandle() {
  if (!handleTargetId.value) return
  handleSubmitting.value = true
  try {
    await bFeedbackApi.handle(handleTargetId.value, handleForm.status, handleForm.handle_note.trim() || undefined)
    ElMessage.success('反馈状态已更新并写入审计日志')
    handleDialogOpen.value = false
    detailOpen.value = false
    await Promise.all([loadStats(), loadList()])
  } finally {
    handleSubmitting.value = false
  }
}

function jumpUploadByGap(topic: string) {
  if (!authStore.canWrite) return
  void router.push({ path: '/documents', query: { action: 'upload', title: `${topic} 补充攻略` } })
}

function jumpEditDoc(docId: number) {
  detailOpen.value = false
  void router.push({ path: '/documents', query: { openDocId: String(docId) } })
}

onMounted(async () => {
  await Promise.allSettled([loadStats(), loadList()])
})
</script>

<template>
  <div>
    <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 14px">
      <strong style="font-size: 16px; color: #0f172a">自反馈与知识缺口看板</strong>
      <el-segmented
        v-model="days"
        :options="[
          { label: '近 7 天', value: 7 },
          { label: '近 30 天', value: 30 },
        ]"
        @change="loadStats"
      />
    </div>

    <!-- 顶部 4 大指标卡 -->
    <div class="kpi-grid">
      <div class="b-card kpi-card">
        <div class="kpi-label">总知识型问答量</div>
        <div class="kpi-val">{{ stats?.total_qa_count ?? 0 }}</div>
        <div class="kpi-sub">累计反馈 {{ stats?.feedback_count ?? 0 }} 条</div>
      </div>
      <div class="b-card kpi-card">
        <div class="kpi-label">点赞率</div>
        <div class="kpi-val green">{{ ((stats?.up_rate ?? 0) * 100).toFixed(1) }}%</div>
        <div class="kpi-sub">点赞 {{ stats?.up_count ?? 0 }} 次</div>
      </div>
      <div class="b-card kpi-card">
        <div class="kpi-label">点踩率</div>
        <div class="kpi-val red">{{ ((stats?.down_rate ?? 0) * 100).toFixed(1) }}%</div>
        <div class="kpi-sub">待处理负反馈 {{ stats?.pending_down_count ?? 0 }} 条</div>
      </div>
      <div class="b-card kpi-card">
        <div class="kpi-label">联网搜索占比</div>
        <div class="kpi-val blue">{{ ((stats?.web_search_ratio ?? 0) * 100).toFixed(1) }}%</div>
        <div class="kpi-sub">反映知识库待补全缺口</div>
      </div>
    </div>

    <!-- 本地 ECharts 双图表 -->
    <FeedbackCharts :stats="stats" @gap-click="jumpUploadByGap" />

    <!-- 反馈明细表 -->
    <div class="b-card">
      <div style="display: flex; gap: 8px; flex-wrap: wrap; margin-bottom: 12px">
        <el-select v-model="filters.status" clearable placeholder="处理状态" style="width: 120px" @change="loadList">
          <el-option label="待处理" value="pending" />
          <el-option label="已处理" value="resolved" />
          <el-option label="已忽略" value="ignored" />
        </el-select>
        <el-select v-model="filters.rating" clearable placeholder="评价类型" style="width: 110px" @change="loadList">
          <el-option label="点赞" value="up" />
          <el-option label="点踩" value="down" />
        </el-select>
        <el-select v-model="filters.reason_tag" clearable placeholder="点踩原因" style="width: 140px" @change="loadList">
          <el-option v-for="r in REASON_TAG_OPTIONS" :key="r.code" :label="r.label" :value="r.code" />
        </el-select>
        <el-select v-model="filters.client_type" clearable placeholder="端侧" style="width: 110px" @change="loadList">
          <el-option label="C 端" value="c_end" />
          <el-option label="B 端" value="b_end" />
        </el-select>
        <el-button @click="loadList">刷新</el-button>
      </div>

      <el-table v-loading="loadingList" :data="list" border stripe>
        <el-table-column prop="created_at" label="提交时间" width="170" />
        <el-table-column label="端侧" width="80">
          <template #default="{ row }">
            <el-tag :type="row.client_type === 'c_end' ? 'success' : 'primary'" size="small">
              {{ row.client_type === 'c_end' ? 'C 端' : 'B 端' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column prop="user_query_preview" label="原问题摘要" min-width="200" show-overflow-tooltip />
        <el-table-column prop="source_type" label="来源" width="85" />
        <el-table-column label="评价与原因" min-width="200">
          <template #default="{ row }">
            <el-tag :type="row.rating === 'up' ? 'success' : 'danger'" size="small">
              {{ row.rating === 'up' ? '👍 点赞' : '👎 点踩' }}
            </el-tag>
            <el-tag
              v-for="tag in row.reason_tags || []"
              :key="tag"
              size="small"
              type="warning"
              style="margin-left: 4px"
            >
              {{ reasonLabelMap[tag] || tag }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="95">
          <template #default="{ row }">
            <el-tag
              size="small"
              :type="row.status === 'pending' ? 'danger' : row.status === 'resolved' ? 'success' : 'info'"
            >
              {{ row.status === 'pending' ? '待处理' : row.status === 'resolved' ? '已处理' : '已忽略' }}
            </el-tag>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="150" fixed="right">
          <template #default="{ row }">
            <el-button v-if="authStore.canWrite" size="small" link type="primary" @click="openDetail(row.id)">
              审计详情
            </el-button>
            <el-button
              v-if="authStore.canWrite"
              size="small"
              link
              type="success"
              @click="openHandleDialog(row.id, 'resolved')"
            >
              处理
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <div style="display: flex; justify-content: flex-end; margin-top: 12px">
        <el-pagination
          v-model:current-page="filters.page"
          v-model:page-size="filters.page_size"
          :total="total"
          layout="total, prev, pager, next"
          @current-change="loadList"
        />
      </div>
    </div>

    <!-- D3 不可变审计详情抽屉 -->
    <el-drawer v-model="detailOpen" title="反馈不可变审计溯源详情" size="60%">
      <div v-if="detailData" v-loading="detailLoading" style="display: flex; flex-direction: column; gap: 14px">
        <div class="b-card">
          <strong>1. 反馈元信息</strong>
          <p style="margin: 8px 0 0; font-size: 13px; color: #475569">
            状态：{{ detailData.feedback.status }} · 补充说明：{{ detailData.feedback.comment || '无' }}
            <span v-if="detailData.feedback.handle_note"> · 处理备注：{{ detailData.feedback.handle_note }}</span>
          </p>
        </div>

        <div class="b-card">
          <strong>2. 不可变原对话快照（忽略用户清屏/删除）</strong>
          <el-alert
            v-if="detailData.conversation_snapshot.snapshot_missing"
            title="原始消息快照已缺失"
            type="warning"
            :closable="false"
            style="margin-top: 8px"
          />
          <template v-else>
            <div class="snap-q"><strong>问：</strong>{{ detailData.conversation_snapshot.user_query }}</div>
            <div class="snap-a">
              <MarkdownRenderer :content="detailData.conversation_snapshot.assistant_answer || ''" />
            </div>
          </template>
        </div>

        <div class="b-card">
          <strong>3. 关联文档实时状态</strong>
          <div style="margin-top: 8px; display: flex; flex-wrap: wrap; gap: 8px">
            <span v-if="detailData.related_docs_status.length === 0" style="font-size: 12.5px; color: #94a3b8">
              无关联知识库文档
            </span>
            <el-button
              v-for="doc in detailData.related_docs_status"
              :key="doc.doc_id"
              size="small"
              :disabled="doc.is_deleted"
              @click="jumpEditDoc(doc.doc_id)"
            >
              {{ doc.title }} (v{{ doc.current_version }}){{ doc.is_deleted ? ' [已删]' : '' }}
            </el-button>
          </div>
        </div>

        <div style="display: flex; gap: 8px; justify-content: flex-end">
          <el-button @click="jumpUploadByGap(detailData.conversation_snapshot.user_query || '补充文档')">
            新建补充文档
          </el-button>
          <el-button @click="openHandleDialog(detailData.feedback.id, 'ignored')">标记忽略</el-button>
          <el-button type="primary" @click="openHandleDialog(detailData.feedback.id, 'resolved')">
            标记已处理
          </el-button>
        </div>
      </div>
    </el-drawer>

    <!-- 处理状态弹窗 -->
    <el-dialog v-model="handleDialogOpen" title="更新反馈处理状态" width="440px">
      <el-form label-position="top">
        <el-form-item label="目标状态">
          <el-radio-group v-model="handleForm.status">
            <el-radio value="resolved">已处理 (resolved)</el-radio>
            <el-radio value="ignored">已忽略 (ignored)</el-radio>
            <el-radio value="pending">重新打开 (pending)</el-radio>
          </el-radio-group>
        </el-form-item>
        <el-form-item label="处理备注（选填，最多 500 字）">
          <el-input v-model="handleForm.handle_note" type="textarea" :rows="3" maxlength="500" />
        </el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="handleSubmitting" @click="handleDialogOpen = false">取消</el-button>
        <el-button type="primary" :loading="handleSubmitting" @click="submitHandle">确认提交</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<style scoped>
.kpi-grid {
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 14px;
  margin-bottom: 14px;
}
.kpi-label {
  font-size: 12.5px;
  color: #64748b;
}
.kpi-val {
  font-size: 26px;
  font-weight: 700;
  color: #0f172a;
  margin: 6px 0 4px;
}
.kpi-val.green {
  color: #059669;
}
.kpi-val.red {
  color: #dc2626;
}
.kpi-val.blue {
  color: #2563eb;
}
.kpi-sub {
  font-size: 12px;
  color: #94a3b8;
}
.snap-q {
  margin-top: 8px;
  padding: 8px 12px;
  border-radius: 8px;
  background: #f8fafc;
  font-size: 13px;
}
.snap-a {
  margin-top: 8px;
  padding: 10px 12px;
  border-radius: 8px;
  background: #eff6ff;
}
</style>
