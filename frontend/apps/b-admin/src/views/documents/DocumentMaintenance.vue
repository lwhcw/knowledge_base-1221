<!-- M11 知识库维护栏。仅管理员可见，按版本提交任务并展示巡检与清理明细。 -->
<script setup lang="ts">
import { computed, onBeforeUnmount, ref, shallowRef } from 'vue'
import { ElMessage } from 'element-plus'
import { maintenanceApi } from '@/api/bApi'
import type { DocItem, MaintenanceOperation, MaintenanceReport } from '@/types/admin'

const props = defineProps<{ selected: DocItem[] }>()
const emit = defineEmits<{ refresh: [] }>()
const names = { inspect: '五库巡检', rebuild: '重建 Milvus 索引', cleanup: '批量清理' }
const states = { queued: '等待执行', running: '执行中', completed: '已结束', failed: '任务失败' }
const labels = { ok: '正常', warning: '需复核', skipped: '已跳过', failed: '失败' }
const action = ref<MaintenanceOperation>('inspect')
const snapshot = shallowRef<DocItem[]>([])
const confirmOpen = ref(false)
const confirmation = ref('')
const submitting = ref(false)
const visible = ref(false)
const loading = ref(false)
const problemOnly = ref(false)
const report = shallowRef<MaintenanceReport | null>(null)
const problems = computed(() => report.value?.items.filter(row => row.status !== 'ok') ?? [])
const rebuildingDisabled = computed(() =>
  !props.selected.length || props.selected.some(doc => doc.parse_status !== 'ready'))
let timer: number | undefined
let generation = 0

/** 关闭抽屉时使迟到的异步响应失效，不取消服务器正在执行的维护。 */
function stopPolling() {
  generation++
  window.clearTimeout(timer)
}
onBeforeUnmount(stopPolling)

/** 展示指定报告，仅追踪该任务，完成后刷新清理涉及的文档列表。 */
function showReport(data: MaintenanceReport | null) {
  report.value = data
  if (!data) return
  if (data.status === 'running' || data.status === 'queued') {
    timer = window.setTimeout(() => load(data.operation, data.job_id), 2500)
  } else if (data.operation === 'cleanup') {
    emit('refresh')
  }
}

/** 读取最近报告或轮询指定任务，暂停后允许手动恢复。 */
async function load(kind: MaintenanceOperation, jobId?: string) {
  stopPolling()
  const current = generation
  if (!jobId) {
    action.value = kind
    report.value = null
    problemOnly.value = false
    visible.value = true
    loading.value = true
  }
  try {
    const data = await maintenanceApi.report(kind, jobId)
    if (current === generation) showReport(data)
  } catch {
    if (current === generation) ElMessage.error('读取维护报告失败，请刷新重试')
  } finally {
    if (current === generation) loading.value = false
  }
}

/** 固定确认时的选择，列表轮询和翻页均不得扩大清理范围。 */
function prepare(kind: MaintenanceOperation) {
  action.value = kind
  confirmation.value = ''
  snapshot.value = kind === 'inspect' ? [] : props.selected.map(doc => ({ ...doc }))
  confirmOpen.value = true
}

/** 由服务端复核操作权限、确认字样与目标版本，前端只提交明确选中的 ID。 */
async function submit() {
  if (submitting.value) return
  submitting.value = true
  try {
    const data = await maintenanceApi.start(action.value, {
      targets: snapshot.value.map(doc => ({ doc_id: doc.id, version: doc.current_version })),
      confirmation: confirmation.value,
    })
    stopPolling()
    loading.value = false
    problemOnly.value = false
    confirmOpen.value = false
    visible.value = true
    showReport(data)
  } catch {
    ElMessage.error('提交未确认，请先查看最近报告')
  } finally {
    submitting.value = false
  }
}
</script>

<template>
  <div class="maintenance">
    <strong>知识库维护</strong>
    <span>本页已选 {{ selected.length }} 份</span>
    <el-button @click="prepare('inspect')">五库巡检</el-button>
    <el-button :disabled="rebuildingDisabled" @click="prepare('rebuild')">重建所选索引</el-button>
    <el-button type="danger" plain :disabled="!selected.length" @click="prepare('cleanup')">批量清理</el-button>
    <el-dropdown @command="load($event)">
      <el-button text type="primary">最近报告 ▾</el-button>
      <template #dropdown>
        <el-dropdown-menu>
          <el-dropdown-item v-for="(label, kind) in names" :key="kind" :command="kind">{{ label }}</el-dropdown-item>
        </el-dropdown-menu>
      </template>
    </el-dropdown>
  </div>
  <el-dialog v-model="confirmOpen" :title="names[action]" width="540px"
    :close-on-click-modal="false" :show-close="!submitting" :close-on-press-escape="!submitting">
    <p v-if="action === 'inspect'">只读检查全部已就绪文档的当前版本及历史来源引用，不受列表筛选影响。</p>
    <template v-else>
      <el-alert v-if="action === 'cleanup'" type="error" :closable="false" show-icon
        title="将永久删除所选文档全部版本的原文件、Markdown、图片、向量切片及图谱关系。会话历史、版本流水和审计记录保留。此操作无法撤销。" />
      <p v-else>使用标准 Markdown 重新生成向量，按当前版本写回 Milvus。不会重新解析文件或修改图谱。</p>
      <p>已选 {{ snapshot.length }} 份文档</p>
      <ol><li v-for="doc in snapshot" :key="doc.id">{{ doc.title }} （#{{ doc.id }} · v{{ doc.current_version }}）</li></ol>
      <el-input v-if="action === 'cleanup'" v-model="confirmation" placeholder="请输入“确认清理”" />
    </template>
    <template #footer>
      <el-button :disabled="submitting" @click="confirmOpen = false">取消</el-button>
      <el-button :type="action === 'cleanup' ? 'danger' : 'primary'" :loading="submitting"
        :disabled="action === 'cleanup' && confirmation !== '确认清理'" @click="submit">
        {{ action === 'cleanup' ? '永久清理所选文档' : '开始执行' }}
      </el-button>
    </template>
  </el-dialog>
  <el-drawer v-model="visible" :title="names[action] + ' · 任务报告'" size="min(900px, 90%)" @close="stopPolling">
    <div v-loading="loading">
      <template v-if="report">
        <div class="summary">
          <strong>{{ states[report.status] }} · {{ report.items.length }} / {{ report.total }} 份</strong>
          <span>{{ new Date(report.created_at).toLocaleString() }}</span>
          <el-button link type="primary" @click="load(action, report.job_id)">刷新</el-button>
        </div>
        <el-alert v-for="message in report.issues" :key="message" :title="message" type="warning" :closable="false" />
        <el-checkbox v-model="problemOnly">只看异常与跳过（{{ problems.length }}）</el-checkbox>
        <el-table :data="problemOnly ? problems : report.items" max-height="60vh" stripe>
          <el-table-column label="文档" min-width="160">
            <template #default="{ row }">{{ row.title || '#' + row.doc_id }} · v{{ row.version }}</template>
          </el-table-column>
          <el-table-column v-if="action !== 'cleanup'" label="切片 实际 / 预期" width="145">
            <template #default="{ row }">{{ row.actual_chunks ?? '—' }} / {{ row.expected_chunks ?? '—' }}</template>
          </el-table-column>
          <el-table-column v-if="action === 'inspect'" label="关系数" width="80">
            <template #default="{ row }">{{ row.edges ?? '—' }}</template>
          </el-table-column>
          <el-table-column label="结果" width="95">
            <template #default="{ row }">
              <el-tag :type="row.status === 'ok' ? 'success' : row.status === 'failed' ? 'danger' : 'warning'">
                {{ labels[row.status as keyof typeof labels] }}
              </el-tag>
            </template>
          </el-table-column>
          <el-table-column label="说明" min-width="190">
            <template #default="{ row }">{{ row.issues.join('，') || '—' }}</template>
          </el-table-column>
        </el-table>
      </template>
      <el-empty v-else-if="!loading" description="近 7 天暂无该项报告" />
    </div>
  </el-drawer>
</template>

<style scoped>
.maintenance, .summary { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; }
.maintenance { background: #f4f7fb; padding: 12px 16px; margin-bottom: 14px; border-radius: 6px; }
.maintenance span, .summary span { color: #53657c; font-size: 13px; }
.maintenance :deep(.el-button + .el-button) { margin-left: 0; }
ol { max-height: 210px; overflow: auto; overflow-wrap: anywhere; line-height: 1.9; }
</style>
