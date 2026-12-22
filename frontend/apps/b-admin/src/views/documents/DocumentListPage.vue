<!--
  M11 知识库文档管理主页面（DocumentListPage.vue）。

  所属模块：M11 B 端后台（对应 docs/specs/M11 §3.3）
  核心职责：
    - 提供全量多维筛选（关键词 / 目的地级联 / 品类 / 可见性 / 生效态 / 解析状态）与 5 秒解析状态自动轮询。
    - 完整支持单文件与批量上传（格式校验或解析失败明确提示「文件格式不对，上传失败」）、
      更新版本、编辑元数据、启停开关、失败重试、级联删除与 5-Tab 详情抽屉。
    - 支持路由参数 `?openDocId=123` 与 `?action=upload` 联动反馈看板一键跳转。
-->
<script setup lang="ts">
import { onBeforeUnmount, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox, type UploadUserFile } from 'element-plus'
import {
  CATEGORY_LABEL_MAP,
  CATEGORY_OPTIONS,
  ErrorCode,
  type CategoryCode,
  type DestinationNode,
  type Visibility,
} from '@travel-kb/shared'
import { bDictApi, bDocsApi } from '@/api/bApi'
import { useAuthStore } from '@/stores/auth'
import type { DocItem } from '@/types/admin'
import DocumentDetailDrawer from './DocumentDetailDrawer.vue'
import DocumentMaintenance from './DocumentMaintenance.vue'

const route = useRoute()
const authStore = useAuthStore()

const loading = ref(false)
const items = ref<DocItem[]>([])
const selected = ref<DocItem[]>([])
const total = ref(0)
const destinations = ref<DestinationNode[]>([])
let pollTimer: number | null = null

const filters = reactive({
  keyword: '',
  destination_path: '' as string | null,
  category: '' as CategoryCode | '',
  visibility: '' as Visibility | '',
  effective_status: '',
  parse_status: '',
  page: 1,
  page_size: 20,
})

// 详情抽屉
const drawerOpen = ref(false)
const activeDocId = ref<number | null>(null)

// 上传弹窗（单文件简洁表单 / 多文件逐行可编辑清单 + 文件名智能预填）
interface UploadRowItem {
  uid: number
  fileName: string
  raw: File
  title: string
  destination_id: number | null
  category: CategoryCode
  visibility: Visibility
  valid_from: string
  valid_to: string
  remark: string
  status: 'idle' | 'uploading' | 'ok' | 'error'
  errorMsg: string
}

const uploadOpen = ref(false)
const uploadSubmitting = ref(false)
const uploadFiles = ref<UploadUserFile[]>([])
const uploadRows = ref<UploadRowItem[]>([])
const uploadForm = reactive({
  title: '',
  destination_id: null as number | null,
  category: 'scenic' as CategoryCode,
  visibility: 'public' as Visibility,
  valid_from: new Date().toISOString().slice(0, 10),
  valid_to: '',
  remark: '',
})

// 更新版本弹窗
const versionOpen = ref(false)
const versionDoc = ref<DocItem | null>(null)
const versionFiles = ref<UploadUserFile[]>([])
const versionSubmitting = ref(false)

// 编辑元数据弹窗
const editOpen = ref(false)
const editDocId = ref<number | null>(null)
const editSubmitting = ref(false)
const editForm = reactive({
  title: '',
  destination_id: null as number | null,
  category: 'scenic' as CategoryCode,
  visibility: 'public' as Visibility,
  valid_from: '',
  valid_to: '',
  remark: '',
})

const destPathProps = { value: 'full_path', label: 'name', children: 'children', checkStrictly: true, emitPath: false }
const destIdProps = { value: 'id', label: 'name', children: 'children', checkStrictly: true, emitPath: false }

const ALLOWED_EXTS = ['docx', 'pdf', 'md', 'txt']
const MAX_FILE_BYTES = 50 * 1024 * 1024

/** 扁平化目的地树并按名称长度倒序排列，优先匹配更具体的市/景区名称与别名。 */
function flattenDestinations(nodes: DestinationNode[]): Array<{ id: number; tokens: string[] }> {
  const flat: Array<{ id: number; tokens: string[] }> = []
  const walk = (list: DestinationNode[]) => {
    for (const n of list) {
      if (n.children?.length) walk(n.children)
      const tokens = [n.name, ...(n.aliases ?? [])].map((t) => t.trim()).filter((t) => t.length >= 2)
      flat.push({ id: n.id, tokens })
    }
  }
  walk(nodes)
  return flat
}

/** 按文件名关键词本地智能预填标题、目的地、品类与可见性（零外部调用开销）。 */
function inferRowDefaults(file: File): Omit<UploadRowItem, 'uid' | 'fileName' | 'raw' | 'status' | 'errorMsg'> {
  const baseName = file.name.replace(/\.[^.]+$/, '')
  const today = new Date().toISOString().slice(0, 10)

  // 1. 敏感词优先预判为 internal，防误传内部资料为公开
  const visibility: Visibility = /内部|机密|底价|SOP|结算|赔付/i.test(baseName)
    ? 'internal'
    : uploadForm.visibility

  // 2. 品类关键词匹配
  let category: CategoryCode = uploadForm.category
  if (/交通|机票|高铁|大巴|接驳|航线|车站|机场/.test(baseName)) category = 'traffic'
  else if (/酒店|住宿|民宿|客栈/.test(baseName)) category = 'hotel'
  else if (/美食|小吃|餐厅|菜/.test(baseName)) category = 'food'
  else if (/线路|行程|几日游|多日游/.test(baseName)) category = 'route'
  else if (/景点|景区|博物院|古城|公园|寺|山|湖/.test(baseName)) category = 'scenic'

  // 3. 匹配字典树中已有目的地（含别名）
  let destination_id: number | null = uploadForm.destination_id
  for (const item of flattenDestinations(destinations.value)) {
    if (item.tokens.some((tok) => baseName.includes(tok))) {
      destination_id = item.id
      break
    }
  }

  return {
    title: baseName,
    destination_id,
    category,
    visibility,
    valid_from: uploadForm.valid_from || today,
    valid_to: uploadForm.valid_to || '',
    remark: uploadForm.remark || '',
  }
}

function handleUploadFilesChange(_file: UploadUserFile, fileList: UploadUserFile[]) {
  uploadFiles.value = fileList
  const existingMap = new Map(uploadRows.value.map((r) => [r.uid, r]))
  const nextRows: UploadRowItem[] = []
  for (const [idx, f] of fileList.entries()) {
    if (!f.raw) continue
    const rowUid = f.uid ?? Date.now() + idx
    const existing = existingMap.get(rowUid)
    if (existing) {
      nextRows.push(existing)
    } else {
      const inferred = inferRowDefaults(f.raw)
      nextRows.push({
        uid: rowUid,
        fileName: f.name,
        raw: f.raw,
        ...inferred,
        status: 'idle',
        errorMsg: '',
      })
    }
  }
  uploadRows.value = nextRows
  // 单文件时同步将智能预填结果回填至单文件表单，方便直接确认
  if (nextRows.length === 1) {
    const r = nextRows[0]
    if (!uploadForm.title.trim()) uploadForm.title = r.title
    if (!uploadForm.destination_id && r.destination_id) uploadForm.destination_id = r.destination_id
    uploadForm.category = r.category
    uploadForm.visibility = r.visibility
  }
}

function removeUploadRow(uid: number) {
  uploadRows.value = uploadRows.value.filter((r) => r.uid !== uid)
  uploadFiles.value = uploadFiles.value.filter((f) => f.uid !== uid)
}

function applyBatchDefaults(onlyEmpty: boolean) {
  for (const row of uploadRows.value) {
    if (!onlyEmpty || !row.destination_id) row.destination_id = uploadForm.destination_id
    if (!onlyEmpty) {
      row.category = uploadForm.category
      row.visibility = uploadForm.visibility
      row.valid_from = uploadForm.valid_from
      row.valid_to = uploadForm.valid_to
      row.remark = uploadForm.remark
    } else if (!row.valid_to && uploadForm.valid_to) {
      row.valid_to = uploadForm.valid_to
    }
  }
  ElMessage.success(onlyEmpty ? '已填充所有空白项' : '已将默认值应用到全部文件')
}

function stopPolling() {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
}

function syncPolling() {
  const hasPending = items.value.some(
    (d) =>
      d.parse_status === 'pending' ||
      d.parse_status === 'processing' ||
      d.latest_version_status === 'processing'
  )
  if (hasPending && pollTimer === null) {
    pollTimer = window.setInterval(() => void fetchList(true), 5000)
  } else if (!hasPending) {
    stopPolling()
  }
}

async function fetchList(silent = false) {
  if (!silent) loading.value = true
  try {
    const params: Record<string, unknown> = { page: filters.page, page_size: filters.page_size }
    if (filters.keyword.trim()) params.keyword = filters.keyword.trim()
    if (filters.destination_path) params.destination_path = filters.destination_path
    if (filters.category) params.category = filters.category
    if (filters.visibility) params.visibility = filters.visibility
    if (filters.effective_status) params.effective_status = filters.effective_status
    if (filters.parse_status) params.parse_status = filters.parse_status
    const page = await bDocsApi.list(params)
    items.value = page.items ?? []
    total.value = page.total ?? 0
    syncPolling()
  } finally {
    if (!silent) loading.value = false
  }
}

function resetFilters() {
  filters.keyword = ''
  filters.destination_path = ''
  filters.category = ''
  filters.visibility = ''
  filters.effective_status = ''
  filters.parse_status = ''
  filters.page = 1
  void fetchList()
}

function validateUploadFiles(files: UploadUserFile[]): boolean {
  if (files.length === 0) {
    ElMessage.warning('请先选择待上传文件')
    return false
  }
  for (const f of files) {
    const raw = f.raw
    if (!raw) continue
    const ext = raw.name.split('.').pop()?.toLowerCase() ?? ''
    if (!ALLOWED_EXTS.includes(ext)) {
      ElMessage.error('文件格式不对，上传失败')
      return false
    }
    if (raw.size > MAX_FILE_BYTES) {
      ElMessage.error(`文件 ${raw.name} 超过 50MB 大小限制`)
      return false
    }
  }
  return true
}

async function submitUpload() {
  if (uploadRows.value.length === 0) {
    ElMessage.warning('请先选择待上传文件')
    return
  }

  // 单文件模式：同步表单值到唯一行
  if (uploadRows.value.length === 1) {
    const row = uploadRows.value[0]
    row.title = uploadForm.title.trim() || row.title
    row.destination_id = uploadForm.destination_id
    row.category = uploadForm.category
    row.visibility = uploadForm.visibility
    row.valid_from = uploadForm.valid_from
    row.valid_to = uploadForm.valid_to
    row.remark = uploadForm.remark
  }

  // 逐行前置校验
  for (const row of uploadRows.value) {
    const ext = row.raw.name.split('.').pop()?.toLowerCase() ?? ''
    if (!ALLOWED_EXTS.includes(ext)) {
      row.status = 'error'
      row.errorMsg = '文件格式不对，上传失败'
      ElMessage.error(`${row.fileName}：文件格式不对，上传失败`)
      return
    }
    if (row.raw.size > MAX_FILE_BYTES) {
      row.status = 'error'
      row.errorMsg = '超过 50MB 限制'
      ElMessage.error(`${row.fileName} 超过 50MB 大小限制`)
      return
    }
    if (!row.destination_id) {
      ElMessage.warning(`请为《${row.fileName}》选择目的地`)
      return
    }
    if (row.valid_to && row.valid_to < row.valid_from) {
      ElMessage.warning(`《${row.fileName}》失效日期不能早于生效日期`)
      return
    }
  }

  uploadSubmitting.value = true
  let okCount = 0
  let failCount = 0
  try {
    for (const row of uploadRows.value) {
      if (row.status === 'ok') {
        okCount += 1
        continue
      }
      row.status = 'uploading'
      row.errorMsg = ''
      const fd = new FormData()
      fd.append('file', row.raw)
      if (row.title.trim()) fd.append('title', row.title.trim())
      fd.append('destination_id', String(row.destination_id))
      fd.append('category', row.category)
      fd.append('visibility', row.visibility)
      fd.append('valid_from', row.valid_from)
      if (row.valid_to) fd.append('valid_to', row.valid_to)
      if (row.remark.trim()) fd.append('remark', row.remark.trim())
      try {
        await bDocsApi.uploadSingle(fd)
        row.status = 'ok'
        okCount += 1
      } catch (err: any) {
        row.status = 'error'
        row.errorMsg = err?.code === ErrorCode.UNSUPPORTED_FILE ? '文件格式不对，上传失败' : err?.message || '上传失败'
        failCount += 1
      }
    }

    await fetchList()
    if (failCount === 0) {
      ElMessage.success(`共 ${okCount} 份文档已提交异步解析队列`)
      uploadOpen.value = false
      uploadFiles.value = []
      uploadRows.value = []
      uploadForm.title = ''
    } else {
      ElMessage.warning(`成功 ${okCount} 份，失败 ${failCount} 份，请检查标红行后重试`)
    }
  } finally {
    uploadSubmitting.value = false
  }
}

function openUpdateVersion(doc: DocItem) {
  versionDoc.value = doc
  versionFiles.value = []
  versionOpen.value = true
}

async function submitNewVersion() {
  if (!versionDoc.value || !validateUploadFiles(versionFiles.value)) return
  const raw = versionFiles.value[0]?.raw
  if (!raw) return
  versionSubmitting.value = true
  try {
    const fd = new FormData()
    fd.append('file', raw)
    await bDocsApi.uploadNewVersion(versionDoc.value.id, fd)
    ElMessage.success('新版本已入队解析，切换完成前旧版本继续服务')
    versionOpen.value = false
    await fetchList()
  } finally {
    versionSubmitting.value = false
  }
}

function openEditMeta(doc: DocItem) {
  editDocId.value = doc.id
  editForm.title = doc.title
  editForm.destination_id = doc.destination_id
  editForm.category = doc.category
  editForm.visibility = doc.visibility
  editForm.valid_from = doc.valid_from
  editForm.valid_to = doc.valid_to || ''
  editForm.remark = doc.remark || ''
  editOpen.value = true
}

async function submitEditMeta() {
  if (!editDocId.value || !editForm.destination_id) return
  if (editForm.valid_to && editForm.valid_to < editForm.valid_from) {
    ElMessage.warning('失效日期不能早于生效日期')
    return
  }
  editSubmitting.value = true
  try {
    await bDocsApi.updateMeta(editDocId.value, {
      title: editForm.title.trim(),
      destination_id: editForm.destination_id,
      category: editForm.category,
      visibility: editForm.visibility,
      valid_from: editForm.valid_from,
      valid_to: editForm.valid_to || null,
      remark: editForm.remark.trim() || null,
    })
    ElMessage.success('元数据已热更新并同步检索索引')
    editOpen.value = false
    await fetchList()
  } finally {
    editSubmitting.value = false
  }
}

async function handleToggle(doc: DocItem, enabled: boolean) {
  await bDocsApi.toggleStatus(doc.id, enabled)
  doc.is_enabled = enabled
  ElMessage.success(enabled ? '已启用文档' : '已停用文档')
}

async function handleRetry(doc: DocItem) {
  await bDocsApi.retry(doc.id)
  ElMessage.success('已重新派发解析任务')
  await fetchList()
}

async function handleDelete(doc: DocItem) {
  try {
    await ElMessageBox.confirm(
      `确定删除《${doc.title}》吗？将级联清理 Milvus 切片、Neo4j 图谱关系与 MinIO 图片。`,
      '级联删除确认',
      { type: 'warning', confirmButtonText: '确认删除' }
    )
    await bDocsApi.remove(doc.id)
    ElMessage.success('已删除文档')
    await fetchList()
  } catch {
    // 取消
  }
}

function handleRouteQuery() {
  if (route.query.openDocId) {
    activeDocId.value = Number(route.query.openDocId)
    drawerOpen.value = true
  }
  if (route.query.action === 'upload' && authStore.canWrite) {
    if (typeof route.query.category === 'string') {
      uploadForm.category = route.query.category as CategoryCode
    }
    if (typeof route.query.title === 'string') {
      uploadForm.title = route.query.title
    }
    uploadOpen.value = true
  }
}

watch(() => route.query, handleRouteQuery)

onMounted(async () => {
  await Promise.allSettled([
    bDictApi.getDestinationsTree().then((res) => (destinations.value = res)),
    fetchList(),
  ])
  handleRouteQuery()
})

onBeforeUnmount(stopPolling)
</script>

<template>
  <div class="b-card">
    <div class="doc-toolbar">
      <div class="doc-filters">
        <el-input
          v-model="filters.keyword"
          placeholder="搜索标题关键词"
          clearable
          style="width: 180px"
          @keyup.enter="fetchList()"
        />
        <el-cascader
          v-model="filters.destination_path"
          :options="destinations"
          :props="destPathProps"
          clearable
          placeholder="全部目的地"
          style="width: 170px"
        />
        <el-select v-model="filters.category" clearable placeholder="全部品类" style="width: 110px">
          <el-option v-for="c in CATEGORY_OPTIONS" :key="c.code" :label="c.label" :value="c.code" />
        </el-select>
        <el-select v-model="filters.visibility" clearable placeholder="可见性" style="width: 105px">
          <el-option label="公开" value="public" />
          <el-option label="内部" value="internal" />
        </el-select>
        <el-select v-model="filters.effective_status" clearable placeholder="生效状态" style="width: 120px">
          <el-option label="生效中" value="active" />
          <el-option label="7天内临期" value="expiring_soon" />
          <el-option label="已过期" value="expired" />
          <el-option label="已禁用" value="disabled" />
        </el-select>
        <el-select v-model="filters.parse_status" clearable placeholder="解析状态" style="width: 115px">
          <el-option label="排队中" value="pending" />
          <el-option label="解析中" value="processing" />
          <el-option label="已完成" value="ready" />
          <el-option label="失败" value="failed" />
        </el-select>
        <el-button type="primary" @click="fetchList()">查询</el-button>
        <el-button @click="resetFilters">重置</el-button>
      </div>
      <div class="doc-actions">
        <el-button @click="fetchList()">刷新状态</el-button>
        <el-button v-if="authStore.canWrite" type="primary" @click="uploadOpen = true">+ 上传文档</el-button>
      </div>
    </div>

    <DocumentMaintenance v-if="authStore.isAdmin" :selected="selected" @refresh="fetchList()" />
    <el-table v-loading="loading" :data="items" border stripe style="width: 100%"
      @selection-change="selected = $event">
      <el-table-column v-if="authStore.isAdmin" type="selection" width="46" />
      <el-table-column prop="title" label="文档标题" min-width="220" show-overflow-tooltip />
      <el-table-column label="目的地 / 品类" min-width="170">
        <template #default="{ row }">
          <div>{{ row.destination_path }}</div>
          <el-tag size="small" type="info">{{ CATEGORY_LABEL_MAP[row.category as CategoryCode] }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="可见性" width="85">
        <template #default="{ row }">
          <el-tag :type="row.visibility === 'internal' ? 'danger' : 'primary'" size="small">
            {{ row.visibility === 'internal' ? '内部' : '公开' }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="有效期" width="150">
        <template #default="{ row }">
          <template v-if="row.effective_status === 'expired'">
            <el-tag type="danger" size="small">已过期</el-tag>
            <div style="font-size: 11px; color: #94a3b8">{{ row.valid_to }}</div>
          </template>
          <template v-else-if="row.effective_status === 'expiring_soon'">
            <el-tag type="warning" size="small">临期(剩{{ row.days_until_expire ?? 0 }}天)</el-tag>
            <div style="font-size: 11px; color: #94a3b8">{{ row.valid_to }}</div>
          </template>
          <span v-else>{{ row.valid_to ? `至 ${row.valid_to}` : '长期有效' }}</span>
        </template>
      </el-table-column>
      <el-table-column label="版本" width="75">
        <template #default="{ row }">v{{ row.current_version }}</template>
      </el-table-column>
      <el-table-column label="解析状态" width="110">
        <template #default="{ row }">
          <el-tooltip v-if="row.parse_status === 'failed'" :content="row.error_msg || '文件格式不对，上传失败'">
            <el-tag type="danger" size="small">失败 ⓘ</el-tag>
          </el-tooltip>
          <el-tag v-else-if="row.parse_status === 'ready'" type="success" size="small">已完成</el-tag>
          <el-tag v-else type="primary" size="small">{{ row.parse_status === 'processing' ? '解析中' : '排队中' }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="启用" width="75">
        <template #default="{ row }">
          <el-switch
            :model-value="Boolean(row.is_enabled)"
            :disabled="!authStore.canWrite"
            @update:model-value="(v: string | number | boolean) => handleToggle(row, Boolean(v))"
          />
        </template>
      </el-table-column>
      <el-table-column label="操作" width="260" fixed="right">
        <template #default="{ row }">
          <el-button size="small" link type="primary" @click="((activeDocId = row.id), (drawerOpen = true))">
            详情
          </el-button>
          <el-button v-if="authStore.canWrite" size="small" link type="primary" @click="openUpdateVersion(row)">
            更新版本
          </el-button>
          <el-button v-if="authStore.canWrite" size="small" link type="primary" @click="openEditMeta(row)">
            编辑
          </el-button>
          <el-button
            v-if="authStore.canWrite && row.parse_status === 'failed'"
            size="small"
            link
            type="warning"
            @click="handleRetry(row)"
          >
            重试
          </el-button>
          <el-button v-if="authStore.canWrite" size="small" link type="danger" @click="handleDelete(row)">
            删除
          </el-button>
        </template>
      </el-table-column>
    </el-table>

    <div style="display: flex; justify-content: flex-end; margin-top: 14px">
      <el-pagination
        v-model:current-page="filters.page"
        v-model:page-size="filters.page_size"
        :total="total"
        layout="total, prev, pager, next"
        @current-change="fetchList()"
      />
    </div>

    <!-- 单文件/批量上传弹窗（多文件自动展开为逐行可编辑清单 + 文件名智能预填） -->
    <el-dialog
      v-model="uploadOpen"
      title="上传知识库文档（支持单文件与多文件独立配置）"
      :width="uploadRows.length > 1 ? '1080px' : '580px'"
    >
      <el-upload
        v-model:file-list="uploadFiles"
        :auto-upload="false"
        :show-file-list="uploadRows.length <= 1"
        multiple
        drag
        accept=".docx,.pdf,.md,.txt"
        style="width: 100%; margin-bottom: 14px"
        @change="handleUploadFilesChange"
        @remove="handleUploadFilesChange"
      >
        <div>拖拽一个或多个文件至此，或点击选择（支持 .docx / .pdf / .md / .txt，单文件 ≤ 50MB）</div>
      </el-upload>

      <!-- 单文件简洁表单 -->
      <el-form v-if="uploadRows.length <= 1" label-width="104px">
        <el-form-item label="文档标题">
          <el-input v-model="uploadForm.title" placeholder="留空默认使用文件名" />
        </el-form-item>
        <el-form-item label="目的地">
          <el-cascader
            v-model="uploadForm.destination_id"
            :options="destinations"
            :props="destIdProps"
            style="width: 100%"
            placeholder="请选择省/市/景区"
          />
        </el-form-item>
        <el-form-item label="品类与可见性">
          <div style="display: flex; gap: 10px; width: 100%">
            <el-select v-model="uploadForm.category" style="flex: 1">
              <el-option v-for="c in CATEGORY_OPTIONS" :key="c.code" :label="c.label" :value="c.code" />
            </el-select>
            <el-select v-model="uploadForm.visibility" style="flex: 1">
              <el-option label="公开 (public)" value="public" />
              <el-option label="内部 (internal)" value="internal" />
            </el-select>
          </div>
        </el-form-item>
        <el-form-item label="有效期">
          <div style="display: flex; gap: 10px; width: 100%">
            <el-date-picker v-model="uploadForm.valid_from" type="date" value-format="YYYY-MM-DD" style="flex: 1" />
            <el-date-picker
              v-model="uploadForm.valid_to"
              type="date"
              value-format="YYYY-MM-DD"
              placeholder="留空为长期有效"
              style="flex: 1"
            />
          </div>
        </el-form-item>
        <el-form-item label="备注">
          <el-input v-model="uploadForm.remark" maxlength="500" />
        </el-form-item>
      </el-form>

      <!-- 多文件逐行独立配置表 + 顶部批量默认值 -->
      <template v-else>
        <div class="batch-defaults-bar">
          <span class="batch-defaults-title">批量默认值：</span>
          <el-cascader
            v-model="uploadForm.destination_id"
            :options="destinations"
            :props="destIdProps"
            clearable
            size="small"
            placeholder="默认目的地"
            style="width: 170px"
          />
          <el-select v-model="uploadForm.category" size="small" style="width: 96px">
            <el-option v-for="c in CATEGORY_OPTIONS" :key="c.code" :label="c.label" :value="c.code" />
          </el-select>
          <el-select v-model="uploadForm.visibility" size="small" style="width: 118px">
            <el-option label="公开 (public)" value="public" />
            <el-option label="内部 (internal)" value="internal" />
          </el-select>
          <el-date-picker
            v-model="uploadForm.valid_to"
            type="date"
            size="small"
            value-format="YYYY-MM-DD"
            placeholder="默认失效日"
            style="width: 132px"
          />
          <el-button size="small" @click="applyBatchDefaults(true)">仅填充空白</el-button>
          <el-button size="small" type="primary" plain @click="applyBatchDefaults(false)">应用到全部</el-button>
        </div>

        <el-table :data="uploadRows" border size="small" max-height="360">
          <el-table-column label="文档标题 / 文件" min-width="200">
            <template #default="{ row }">
              <el-input v-model="row.title" size="small" />
              <div style="font-size: 11px; color: #94a3b8; margin-top: 2px">{{ row.fileName }}</div>
            </template>
          </el-table-column>
          <el-table-column label="目的地（必填）" width="185">
            <template #default="{ row }">
              <el-cascader
                v-model="row.destination_id"
                :options="destinations"
                :props="destIdProps"
                size="small"
                placeholder="请选择"
                style="width: 100%"
              />
            </template>
          </el-table-column>
          <el-table-column label="品类" width="100">
            <template #default="{ row }">
              <el-select v-model="row.category" size="small">
                <el-option v-for="c in CATEGORY_OPTIONS" :key="c.code" :label="c.label" :value="c.code" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="可见性" width="122">
            <template #default="{ row }">
              <el-select v-model="row.visibility" size="small">
                <el-option label="公开" value="public" />
                <el-option label="内部 (机密)" value="internal" />
              </el-select>
            </template>
          </el-table-column>
          <el-table-column label="生效 / 失效日期" width="240">
            <template #default="{ row }">
              <div style="display: flex; gap: 4px">
                <el-date-picker
                  v-model="row.valid_from"
                  type="date"
                  size="small"
                  value-format="YYYY-MM-DD"
                  style="width: 112px"
                />
                <el-date-picker
                  v-model="row.valid_to"
                  type="date"
                  size="small"
                  value-format="YYYY-MM-DD"
                  placeholder="长期"
                  style="width: 112px"
                />
              </div>
            </template>
          </el-table-column>
          <el-table-column label="状态" width="95">
            <template #default="{ row }">
              <el-tag v-if="row.status === 'ok'" type="success" size="small">已入队</el-tag>
              <el-tooltip v-else-if="row.status === 'error'" :content="row.errorMsg">
                <el-tag type="danger" size="small">失败 ⓘ</el-tag>
              </el-tooltip>
              <el-tag v-else-if="row.status === 'uploading'" type="primary" size="small">上传中</el-tag>
              <el-button v-else size="small" link type="danger" @click="removeUploadRow(row.uid)">移除</el-button>
            </template>
          </el-table-column>
        </el-table>
      </template>

      <template #footer>
        <el-button :disabled="uploadSubmitting" @click="uploadOpen = false">取消</el-button>
        <el-button type="primary" :loading="uploadSubmitting" @click="submitUpload">
          {{ uploadRows.length > 1 ? `批量提交 (${uploadRows.length} 份)` : '提交解析' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 更新版本弹窗 -->
    <el-dialog v-model="versionOpen" title="上传文档新版本（零真空原子替换）" width="480px">
      <p style="margin-top: 0; font-size: 13px; color: #475569">
        当前文档：<strong>{{ versionDoc?.title }}</strong>（当前版本 v{{ versionDoc?.current_version }}）。
        新版本解析完成后在单一事务中原子切换，旧版本切片与图谱将由后台自动清理。
      </p>
      <el-upload
        v-model:file-list="versionFiles"
        :auto-upload="false"
        :limit="1"
        drag
        accept=".docx,.pdf,.md,.txt"
      >
        <div>选择新版本文件（.docx / .pdf / .md / .txt，≤ 50MB）</div>
      </el-upload>
      <template #footer>
        <el-button :disabled="versionSubmitting" @click="versionOpen = false">取消</el-button>
        <el-button type="primary" :loading="versionSubmitting" @click="submitNewVersion">上传并替换</el-button>
      </template>
    </el-dialog>

    <!-- 编辑元数据弹窗 -->
    <el-dialog v-model="editOpen" title="编辑文档元数据（零重向量化热同步）" width="520px">
      <el-form label-width="88px">
        <el-form-item label="文档标题"><el-input v-model="editForm.title" /></el-form-item>
        <el-form-item label="目的地">
          <el-cascader
            v-model="editForm.destination_id"
            :options="destinations"
            :props="destIdProps"
            style="width: 100%"
          />
        </el-form-item>
        <el-form-item label="品类与可见性">
          <div style="display: flex; gap: 10px; width: 100%">
            <el-select v-model="editForm.category" style="flex: 1">
              <el-option v-for="c in CATEGORY_OPTIONS" :key="c.code" :label="c.label" :value="c.code" />
            </el-select>
            <el-select v-model="editForm.visibility" style="flex: 1">
              <el-option label="公开 (public)" value="public" />
              <el-option label="内部 (internal)" value="internal" />
            </el-select>
          </div>
        </el-form-item>
        <el-form-item label="有效期">
          <div style="display: flex; gap: 10px; width: 100%">
            <el-date-picker v-model="editForm.valid_from" type="date" value-format="YYYY-MM-DD" style="flex: 1" />
            <el-date-picker v-model="editForm.valid_to" type="date" value-format="YYYY-MM-DD" placeholder="长期有效" style="flex: 1" />
          </div>
        </el-form-item>
        <el-form-item label="备注"><el-input v-model="editForm.remark" maxlength="500" /></el-form-item>
      </el-form>
      <template #footer>
        <el-button :disabled="editSubmitting" @click="editOpen = false">取消</el-button>
        <el-button type="primary" :loading="editSubmitting" @click="submitEditMeta">保存热同步</el-button>
      </template>
    </el-dialog>

    <!-- 5-Tab 文档详情抽屉 -->
    <DocumentDetailDrawer v-model="drawerOpen" :doc-id="activeDocId" />
  </div>
</template>

<style scoped>
.doc-toolbar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 14px;
}
.doc-filters,
.doc-actions {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.batch-defaults-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 10px 12px;
  margin-bottom: 12px;
  border-radius: 8px;
  background: #f8fafc;
  border: 1px solid #e2e8f0;
}
.batch-defaults-title {
  font-size: 12.5px;
  font-weight: 600;
  color: #334155;
}
</style>
