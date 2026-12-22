<!--
  M11 知识库文档管理主页面（DocumentListPage.vue）。

  所属模块：M11 B 端后台（对应 docs/specs/M11 §3.3）
  核心职责：
    - 提供全量多维筛选（关键词 / 目的地级联 / 品类 / 可见性 / 生效态 / 解析状态）与自适应后台任务轮询
      （进度弹窗打开 2 秒、后台列表 5 秒、页面隐藏暂停、全部完成自动停止）。
    - 完整支持单文件/批量上传实时传输进度（Axios `onUploadProgress`）与两阶段后台入库进度展示、
      新版本原子替换进度（区分 `current_version` 与 `latest_version`）、失败精准重试与转入后台运行。
    - 完整保留编辑元数据、启停开关、级联删除、管理员维护栏、5-Tab 详情抽屉与路由联动。
-->
<script setup lang="ts">
import { computed, onMounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox, type UploadUserFile } from 'element-plus'
import {
  CircleCheckFilled,
  CircleCloseFilled,
  Clock,
  RefreshRight,
} from '@element-plus/icons-vue'
import {
  CATEGORY_LABEL_MAP,
  CATEGORY_OPTIONS,
  type CategoryCode,
  type DestinationNode,
  type Visibility,
} from '@travel-kb/shared'
import { bDictApi, bDocsApi } from '@/api/bApi'
import {
  applyUploadProgress,
  buildTrackItemFromDoc,
  buildTrackItemFromFile,
  classifyUploadError,
  isTrackItemTransferring,
  resolveDocListStatus,
  useIngestProgress,
} from '@/composables/useIngestProgress'
import { useAuthStore } from '@/stores/auth'
import type { DocItem, IngestTrackItem } from '@/types/admin'
import DocumentDetailDrawer from './DocumentDetailDrawer.vue'
import DocumentMaintenance from './DocumentMaintenance.vue'
import DocumentUploadProgress from './DocumentUploadProgress.vue'

const route = useRoute()
const authStore = useAuthStore()

const loading = ref(false)
const items = ref<DocItem[]>([])
const selected = ref<DocItem[]>([])
const total = ref(0)
const destinations = ref<DestinationNode[]>([])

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

// 上传弹窗（表单配置态 <-> 真实进度展示态）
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
const uploadView = ref<'form' | 'progress'>('form')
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

// 更新版本弹窗（选择文件态 <-> 替换进度展示态）
const versionOpen = ref(false)
const versionView = ref<'form' | 'progress'>('form')
const versionDoc = ref<DocItem | null>(null)
const versionFiles = ref<UploadUserFile[]>([])
const versionSubmitting = ref(false)

// 列表点击查看后台进度的独立弹窗
const progressModalOpen = ref(false)

// 当前进度组件正在展示的任务列表（单文件、批量或新版本共用）
const trackedItems = ref<IngestTrackItem[]>([])
let activeAbortController: AbortController | null = null

const isAnyProgressDialogOpen = computed(
  () =>
    progressModalOpen.value ||
    (uploadOpen.value && uploadView.value === 'progress') ||
    (versionOpen.value && versionView.value === 'progress')
)

const isTransferring = computed(
  () =>
    uploadSubmitting.value ||
    versionSubmitting.value ||
    trackedItems.value.some(isTrackItemTransferring)
)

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

function buildListParams(): Record<string, unknown> {
  const params: Record<string, unknown> = { page: filters.page, page_size: filters.page_size }
  if (filters.keyword.trim()) params.keyword = filters.keyword.trim()
  if (filters.destination_path) params.destination_path = filters.destination_path
  if (filters.category) params.category = filters.category
  if (filters.visibility) params.visibility = filters.visibility
  if (filters.effective_status) params.effective_status = filters.effective_status
  if (filters.parse_status) params.parse_status = filters.parse_status
  return params
}

async function fetchListSilent(): Promise<DocItem[]> {
  const page = await bDocsApi.list(buildListParams(), { silent: true })
  items.value = page.items ?? []
  total.value = page.total ?? 0
  return items.value
}

const {
  syncError,
  errorMsgCache,
  syncPolling,
  hydrateTrackItem,
  ensureDocErrorMsg,
  syncTrackedFromList,
  bumpPollGeneration,
} = useIngestProgress({
  listItems: items,
  trackedItems,
  isDialogOpen: isAnyProgressDialogOpen,
  fetchListSilent,
})

watch(isAnyProgressDialogOpen, () => {
  syncPolling()
})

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

  const visibility: Visibility = /内部|机密|底价|SOP|结算|赔付/i.test(baseName)
    ? 'internal'
    : uploadForm.visibility

  let category: CategoryCode = uploadForm.category
  if (/交通|机票|高铁|大巴|接驳|航线|车站|机场/.test(baseName)) category = 'traffic'
  else if (/酒店|住宿|民宿|客栈/.test(baseName)) category = 'hotel'
  else if (/美食|小吃|餐厅|菜/.test(baseName)) category = 'food'
  else if (/线路|行程|几日游|多日游/.test(baseName)) category = 'route'
  else if (/景点|景区|博物院|古城|公园|寺|山|湖/.test(baseName)) category = 'scenic'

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

async function fetchList(silent = false) {
  if (!silent) loading.value = true
  try {
    const page = await bDocsApi.list(buildListParams(), { silent })
    items.value = page.items ?? []
    total.value = page.total ?? 0
    syncTrackedFromList(items.value)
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

function openUploadDialog() {
  uploadView.value = 'form'
  uploadFiles.value = []
  uploadRows.value = []
  uploadForm.title = ''
  uploadOpen.value = true
}

function validateFileBasic(file: File): string | null {
  const ext = file.name.split('.').pop()?.toLowerCase() ?? ''
  if (!ALLOWED_EXTS.includes(ext)) {
    return '文件格式不对，上传失败（仅支持 .docx / .pdf / .md / .txt）'
  }
  if (file.size === 0) {
    return '文件内容为空，无法上传'
  }
  if (file.size > MAX_FILE_BYTES) {
    return `文件超过 50MB 大小限制`
  }
  return null
}

/** 构造单文件 FormData，供首次上传与批量单项重试共用。 */
function buildSingleUploadFormData(row: UploadRowItem): FormData {
  const fd = new FormData()
  fd.append('file', row.raw)
  if (row.title.trim()) fd.append('title', row.title.trim())
  fd.append('destination_id', String(row.destination_id))
  fd.append('category', row.category)
  fd.append('visibility', row.visibility)
  fd.append('valid_from', row.valid_from)
  if (row.valid_to) fd.append('valid_to', row.valid_to)
  if (row.remark.trim()) fd.append('remark', row.remark.trim())
  return fd
}

/** 执行单个文件上传，实时更新该项的传输进度并衔接到后台解析状态。 */
async function uploadOneRow(row: UploadRowItem, trackItem: IngestTrackItem): Promise<void> {
  const basicErr = validateFileBasic(row.raw)
  if (basicErr) {
    row.status = 'error'
    row.errorMsg = basicErr
    trackItem.phase = 'failed'
    trackItem.errorKind = 'validation'
    trackItem.errorMsg = basicErr
    trackItem.finishedAt = Date.now()
    trackItem.canRetry = false
    return
  }

  row.status = 'uploading'
  row.errorMsg = ''
  trackItem.phase = 'uploading'
  trackItem.uploadLoaded = 0
  trackItem.uploadTotal = row.raw.size > 0 ? row.raw.size : null
  trackItem.uploadPercent = 0
  trackItem.startedAt = Date.now()
  trackItem.finishedAt = null
  trackItem.errorKind = null
  trackItem.errorMsg = ''
  trackItem.canRetry = false

  const controller = new AbortController()
  activeAbortController = controller
  try {
    const resp = await bDocsApi.uploadSingle(buildSingleUploadFormData(row), {
      silentError: true,
      signal: controller.signal,
      onUploadProgress: (evt) => applyUploadProgress(trackItem, evt),
    })
    row.status = 'ok'
    trackItem.docId = resp.id
    trackItem.version = resp.current_version
    trackItem.currentVersion = resp.current_version
    trackItem.taskId = resp.task_id
    trackItem.uploadPercent = 100
    trackItem.phase = resp.parse_status === 'ready' ? 'completed' : resp.parse_status
    if (trackItem.phase === 'completed') {
      trackItem.finishedAt = Date.now()
    }
  } catch (err: unknown) {
    const { errorKind, errorMsg } = classifyUploadError(err)
    row.status = 'error'
    row.errorMsg = errorMsg
    trackItem.phase = 'failed'
    trackItem.errorKind = errorKind
    trackItem.errorMsg = errorMsg
    trackItem.finishedAt = Date.now()
    trackItem.canRetry = errorKind !== 'validation'
  } finally {
    if (activeAbortController === controller) {
      activeAbortController = null
    }
  }
}

async function submitUpload() {
  // 防止重复提交
  if (uploadSubmitting.value) return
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

  // 单文件先做格式/大小阻断提示；多文件允许单项失败不阻断其他文件
  if (uploadRows.value.length === 1) {
    const basicErr = validateFileBasic(uploadRows.value[0].raw)
    if (basicErr) {
      ElMessage.error(basicErr)
      return
    }
  }

  // 元数据必填项校验（目的地与有效期顺序）
  for (const row of uploadRows.value) {
    if (!row.destination_id) {
      ElMessage.warning(`请为《${row.fileName}》选择目的地`)
      return
    }
    if (row.valid_to && row.valid_to < row.valid_from) {
      ElMessage.warning(`《${row.fileName}》失效日期不能早于生效日期`)
      return
    }
  }

  bumpPollGeneration()
  const nextTracked: IngestTrackItem[] = uploadRows.value.map((row) =>
    buildTrackItemFromFile({
      key: String(row.uid),
      mode: 'create',
      file: row.raw,
      title: row.title,
      initialPhase: 'waiting',
    })
  )
  trackedItems.value = nextTracked
  uploadView.value = 'progress'
  uploadSubmitting.value = true

  let cancelled = false
  try {
    for (let i = 0; i < uploadRows.value.length; i += 1) {
      const row = uploadRows.value[i]
      const trackItem = nextTracked[i]
      // 严禁重复上传已成功入队的文件
      if (row.status === 'ok' && trackItem.docId !== null) continue
      if (cancelled) {
        trackItem.phase = 'failed'
        trackItem.errorKind = 'transfer'
        trackItem.errorMsg = '已取消文件上传'
        trackItem.finishedAt = Date.now()
        trackItem.canRetry = true
        continue
      }
      await uploadOneRow(row, trackItem)
      if (trackItem.errorKind === 'transfer' && trackItem.errorMsg === '已取消文件上传') {
        cancelled = true
      }
    }
    await fetchList(true)
    syncPolling()
  } finally {
    uploadSubmitting.value = false
  }
}

function openUpdateVersion(doc: DocItem) {
  versionDoc.value = doc
  versionFiles.value = []
  versionView.value = 'form'
  versionOpen.value = true
}

async function submitNewVersion() {
  if (versionSubmitting.value || !versionDoc.value) return
  const raw = versionFiles.value[0]?.raw
  if (!raw) {
    ElMessage.warning('请先选择新版本文件')
    return
  }
  const basicErr = validateFileBasic(raw)
  if (basicErr) {
    ElMessage.error(basicErr)
    return
  }

  bumpPollGeneration()
  const trackItem = buildTrackItemFromFile({
    key: `replace_${versionDoc.value.id}_${Date.now()}`,
    mode: 'replace',
    file: raw,
    title: versionDoc.value.title,
    docId: versionDoc.value.id,
    currentVersion: versionDoc.value.current_version,
    initialPhase: 'uploading',
  })
  trackedItems.value = [trackItem]
  versionView.value = 'progress'
  versionSubmitting.value = true

  const controller = new AbortController()
  activeAbortController = controller
  try {
    const fd = new FormData()
    fd.append('file', raw)
    const resp = await bDocsApi.uploadNewVersion(versionDoc.value.id, fd, {
      silentError: true,
      signal: controller.signal,
      onUploadProgress: (evt) => applyUploadProgress(trackItem, evt),
    })
    trackItem.version = resp.version
    trackItem.taskId = resp.task_id ?? null
    trackItem.uploadPercent = 100
    if (resp.status === 'active') {
      trackItem.phase = 'completed'
      trackItem.chunkCount = resp.chunk_count
      trackItem.entityCount = resp.entity_count
      trackItem.imageCount = resp.image_count
      trackItem.finishedAt = Date.now()
    } else if (resp.status === 'failed') {
      trackItem.phase = 'failed'
      trackItem.errorKind = 'ingest'
      trackItem.errorMsg = resp.error_msg || '新版本解析入库失败'
      trackItem.finishedAt = Date.now()
      trackItem.canRetry = true
    } else {
      trackItem.phase = resp.status === 'processing' ? 'processing' : 'pending'
    }
    await fetchList(true)
    syncPolling()
  } catch (err: unknown) {
    const { errorKind, errorMsg } = classifyUploadError(err)
    trackItem.phase = 'failed'
    trackItem.errorKind = errorKind
    trackItem.errorMsg = errorMsg
    trackItem.finishedAt = Date.now()
    trackItem.canRetry = errorKind !== 'validation'
  } finally {
    if (activeAbortController === controller) {
      activeAbortController = null
    }
    versionSubmitting.value = false
  }
}

/** 从列表点击处理中/等待中/失败状态打开进度详情弹窗（支持刷新后恢复真实状态）。 */
async function openDocProgressModal(doc: DocItem) {
  bumpPollGeneration()
  const item = buildTrackItemFromDoc(doc, errorMsgCache.value[doc.id])
  trackedItems.value = [item]
  progressModalOpen.value = true
  try {
    await hydrateTrackItem(item)
  } catch {
    syncError.value = '任务状态同步异常，正在重新连接。'
  }
  syncPolling()
}

/** 在进度面板中触发单项重试：已登记文档复用 retry 接口（传目标版本），未登记文件重新上传。 */
async function handleProgressRetry(item: IngestTrackItem) {
  if (isTransferring.value) return
  if (item.docId !== null) {
    try {
      const resp = await bDocsApi.retry(item.docId, item.version ?? undefined, { silent: true })
      item.version = resp.version
      item.taskId = resp.task_id ?? null
      item.phase = resp.status === 'processing' ? 'processing' : 'pending'
      item.errorKind = null
      item.errorMsg = ''
      item.finishedAt = null
      item.canRetry = false
      item.startedAt = Date.now()
      ElMessage.success(`已重新派发 v${resp.version} 解析任务`)
      await fetchList(true)
      syncPolling()
    } catch (err: unknown) {
      const { errorMsg } = classifyUploadError(err)
      ElMessage.error(errorMsg)
    }
    return
  }

  // 未登记到后端的批量/单文件项：仅重传该单个文件
  const row = uploadRows.value.find((r) => String(r.uid) === item.key)
  if (!row) return
  uploadSubmitting.value = true
  try {
    await uploadOneRow(row, item)
    await fetchList(true)
    syncPolling()
  } finally {
    uploadSubmitting.value = false
  }
}

function handleCancelUpload() {
  if (activeAbortController) {
    activeAbortController.abort()
  }
}

function handleSendToBackground() {
  uploadOpen.value = false
  versionOpen.value = false
  progressModalOpen.value = false
  ElMessage.info('已转入后台运行，可在文档列表实时查看解析进度')
  syncPolling()
}

function handleProgressDone() {
  uploadOpen.value = false
  versionOpen.value = false
  progressModalOpen.value = false
  uploadView.value = 'form'
  versionView.value = 'form'
  uploadFiles.value = []
  uploadRows.value = []
  versionFiles.value = []
  uploadForm.title = ''
  void fetchList(true)
}

function handleViewDocFromProgress(docId: number) {
  uploadOpen.value = false
  versionOpen.value = false
  progressModalOpen.value = false
  activeDocId.value = docId
  drawerOpen.value = true
}

function handleGuardDialogBeforeClose(done: () => void) {
  if (isTransferring.value) {
    ElMessage.warning('文件正在传输中，如需中止请点击「取消上传」')
    return
  }
  done()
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
  const resolved = resolveDocListStatus(doc)
  const targetVer = resolved.isReplace ? resolved.targetVersion : undefined
  await bDocsApi.retry(doc.id, targetVer)
  ElMessage.success(`已重新派发 v${resolved.targetVersion} 解析任务`)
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
    openUploadDialog()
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
        <el-button v-if="authStore.canWrite" type="primary" @click="openUploadDialog">+ 上传文档</el-button>
      </div>
    </div>

    <!-- 后台列表轮询同步异常提示 -->
    <el-alert
      v-if="syncError && !isAnyProgressDialogOpen"
      :title="syncError"
      type="warning"
      show-icon
      :closable="false"
      style="margin-bottom: 12px"
    />

    <DocumentMaintenance v-if="authStore.isAdmin" :selected="selected" @refresh="fetchList()" />
    <el-table
      v-loading="loading"
      :data="items"
      border
      stripe
      style="width: 100%"
      @selection-change="selected = $event"
    >
      <el-table-column v-if="authStore.isAdmin" type="selection" width="46" />
      <el-table-column prop="title" label="文档标题" min-width="210" show-overflow-tooltip />
      <el-table-column label="目的地 / 品类" min-width="165">
        <template #default="{ row }">
          <div>{{ row.destination_path }}</div>
          <el-tag size="small" type="info">{{ CATEGORY_LABEL_MAP[row.category as CategoryCode] }}</el-tag>
        </template>
      </el-table-column>
      <el-table-column label="可见性" width="82">
        <template #default="{ row }">
          <el-tag :type="row.visibility === 'internal' ? 'danger' : 'primary'" size="small">
            {{ row.visibility === 'internal' ? '内部' : '公开' }}
          </el-tag>
        </template>
      </el-table-column>
      <el-table-column label="有效期" width="145">
        <template #default="{ row }">
          <template v-if="row.effective_status === 'expired'">
            <el-tag type="danger" size="small">已过期</el-tag>
            <div style="font-size: 11px; color: #94a3b8">{{ row.valid_to }}</div>
          </template>
          <template v-else-if="row.expiring_soon || row.effective_status === 'expiring_soon'">
            <el-tag type="warning" size="small">
              临期(剩{{ row.days_to_expire ?? row.days_until_expire ?? 0 }}天)
            </el-tag>
            <div style="font-size: 11px; color: #94a3b8">{{ row.valid_to }}</div>
          </template>
          <span v-else>{{ row.valid_to ? `至 ${row.valid_to}` : '长期有效' }}</span>
        </template>
      </el-table-column>
      <el-table-column label="版本" width="96">
        <template #default="{ row }">
          <div class="ver-cell">
            <span>v{{ row.current_version }}</span>
            <el-tag
              v-if="row.latest_version && row.latest_version > row.current_version && row.latest_version_status !== 'archived'"
              size="small"
              :type="row.latest_version_status === 'failed' ? 'danger' : 'primary'"
              effect="plain"
            >
              → v{{ row.latest_version }}
            </el-tag>
          </div>
        </template>
      </el-table-column>
      <el-table-column label="解析状态" width="196">
        <template #default="{ row }">
          <template v-if="resolveDocListStatus(row).kind === 'pending'">
            <div class="status-cell status-clickable is-pending" @click="openDocProgressModal(row)">
              <el-icon><Clock /></el-icon>
              <span>
                {{
                  resolveDocListStatus(row).isReplace
                    ? `v${resolveDocListStatus(row).targetVersion} 等待处理`
                    : '等待处理'
                }}
              </span>
            </div>
          </template>

          <template v-else-if="resolveDocListStatus(row).kind === 'processing'">
            <div class="status-processing-wrap status-clickable" @click="openDocProgressModal(row)">
              <el-progress :percentage="50" :indeterminate="true" :duration="2.2" :stroke-width="4" :show-text="false" />
              <div class="status-processing-label">
                {{
                  resolveDocListStatus(row).isReplace
                    ? `正在解析 v${resolveDocListStatus(row).targetVersion}（v${row.current_version} 服务中）`
                    : '正在解析入库'
                }}
              </div>
            </div>
          </template>

          <template v-else-if="resolveDocListStatus(row).kind === 'ready'">
            <div class="status-cell is-ready">
              <el-icon><CircleCheckFilled /></el-icon>
              <span>已完成</span>
            </div>
          </template>

          <template v-else>
            <div class="status-failed-wrap" @mouseenter="ensureDocErrorMsg(row)">
              <el-tooltip
                :content="errorMsgCache[row.id] || row.error_msg || '点击查看失败详情或重新入库'"
                placement="top"
              >
                <div class="status-cell status-clickable is-failed" @click="openDocProgressModal(row)">
                  <el-icon><CircleCloseFilled /></el-icon>
                  <span>
                    {{
                      resolveDocListStatus(row).isReplace
                        ? `v${resolveDocListStatus(row).targetVersion} 入库失败`
                        : '入库失败'
                    }}
                  </span>
                </div>
              </el-tooltip>
              <el-button
                v-if="authStore.canWrite"
                size="small"
                link
                type="warning"
                :icon="RefreshRight"
                @click="handleRetry(row)"
              >
                重新入库
              </el-button>
            </div>
          </template>
        </template>
      </el-table-column>
      <el-table-column label="启用" width="72">
        <template #default="{ row }">
          <el-switch
            :model-value="Boolean(row.is_enabled)"
            :disabled="!authStore.canWrite"
            @update:model-value="(v: string | number | boolean) => handleToggle(row, Boolean(v))"
          />
        </template>
      </el-table-column>
      <el-table-column label="操作" width="245" fixed="right">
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
            v-if="authStore.canWrite && resolveDocListStatus(row).kind === 'failed'"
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

    <!-- 单文件/批量上传弹窗（配置态 <-> 真实上传与入库进度态） -->
    <el-dialog
      v-model="uploadOpen"
      :title="uploadView === 'progress' ? '文档上传与解析进度' : '上传知识库文档（支持单文件与多文件独立配置）'"
      :width="uploadView === 'progress' ? (trackedItems.length > 1 ? '760px' : '560px') : uploadRows.length > 1 ? '1080px' : '580px'"
      :close-on-click-modal="!isTransferring"
      :close-on-press-escape="!isTransferring"
      :before-close="handleGuardDialogBeforeClose"
    >
      <template v-if="uploadView === 'form'">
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
                  <el-tag type="danger" size="small">失败</el-tag>
                </el-tooltip>
                <el-tag v-else-if="row.status === 'uploading'" type="primary" size="small">上传中</el-tag>
                <el-button v-else size="small" link type="danger" @click="removeUploadRow(row.uid)">移除</el-button>
              </template>
            </el-table-column>
          </el-table>
        </template>
      </template>

      <DocumentUploadProgress
        v-else
        :items="trackedItems"
        :sync-error="syncError"
        :is-transferring="isTransferring"
        @retry="handleProgressRetry"
        @view-doc="handleViewDocFromProgress"
        @background="handleSendToBackground"
        @done="handleProgressDone"
        @cancel-upload="handleCancelUpload"
      />

      <template v-if="uploadView === 'form'" #footer>
        <el-button :disabled="uploadSubmitting" @click="uploadOpen = false">取消</el-button>
        <el-button type="primary" :loading="uploadSubmitting" @click="submitUpload">
          {{ uploadRows.length > 1 ? `批量提交 (${uploadRows.length} 份)` : '提交解析' }}
        </el-button>
      </template>
    </el-dialog>

    <!-- 更新版本弹窗（复用同一套上传与替换进度组件） -->
    <el-dialog
      v-model="versionOpen"
      :title="versionView === 'progress' ? '新版本上传与替换进度' : '上传文档新版本（零真空原子替换）'"
      :width="versionView === 'progress' ? '560px' : '480px'"
      :close-on-click-modal="!isTransferring"
      :close-on-press-escape="!isTransferring"
      :before-close="handleGuardDialogBeforeClose"
    >
      <template v-if="versionView === 'form'">
        <p style="margin-top: 0; font-size: 13px; color: #475569">
          当前文档：<strong>{{ versionDoc?.title }}</strong>（当前生效版本 v{{ versionDoc?.current_version }}）。
          新版本解析完成后在单一事务中原子切换，切换完成前旧版本继续提供服务。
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
      </template>

      <DocumentUploadProgress
        v-else
        :items="trackedItems"
        :sync-error="syncError"
        :is-transferring="isTransferring"
        @retry="handleProgressRetry"
        @view-doc="handleViewDocFromProgress"
        @background="handleSendToBackground"
        @done="handleProgressDone"
        @cancel-upload="handleCancelUpload"
      />

      <template v-if="versionView === 'form'" #footer>
        <el-button :disabled="versionSubmitting" @click="versionOpen = false">取消</el-button>
        <el-button type="primary" :loading="versionSubmitting" @click="submitNewVersion">上传并替换</el-button>
      </template>
    </el-dialog>

    <!-- 列表点击重新打开的后台任务进度详情弹窗 -->
    <el-dialog v-model="progressModalOpen" title="后台任务进度详情" width="560px">
      <DocumentUploadProgress
        :items="trackedItems"
        :sync-error="syncError"
        :is-transferring="false"
        @retry="handleProgressRetry"
        @view-doc="handleViewDocFromProgress"
        @background="handleSendToBackground"
        @done="handleProgressDone"
      />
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
.ver-cell {
  display: flex;
  align-items: center;
  gap: 4px;
  flex-wrap: wrap;
}
.status-cell {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  font-size: 12.5px;
  font-weight: 500;
}
.status-clickable {
  cursor: pointer;
}
.status-clickable:hover {
  opacity: 0.85;
}
.status-cell.is-pending {
  color: #64748b;
}
.status-cell.is-ready {
  color: #16a34a;
}
.status-cell.is-failed {
  color: #dc2626;
}
.status-processing-wrap {
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 2px 0;
}
.status-processing-label {
  font-size: 12px;
  color: #2563eb;
  line-height: 1.3;
}
.status-failed-wrap {
  display: flex;
  align-items: center;
  gap: 8px;
  flex-wrap: wrap;
}
</style>
