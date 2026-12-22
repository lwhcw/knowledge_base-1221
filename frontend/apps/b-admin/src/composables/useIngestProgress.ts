/**
 * M11 知识库文档上传进度与后台入库状态统一轮询 Composable。
 *
 * 所属模块：M11 B 端后台（文档上传与异步解析状态管理）
 * 核心职责：
 *   - 统一计算文件大小、耗时格式化与文档真实有效状态（正确识别 `latest_version > current_version`
 *     的新版本替换任务，避免 v1 为 `ready` 时掩盖 v2 的 `pending`/`processing`/`failed`）。
 *   - 统一管理单一自适应轮询定时器：进度弹窗打开且有后台任务时 2 秒轮询，仅列表有后台任务时
 *     5 秒轮询；具备防并发重入、请求序号防旧值覆盖、页面隐藏暂停/恢复即刷新、全完成自动停止与卸载清理。
 *   - 复用列表查询结果同步批量任务状态，并在单文档/版本替换/失败场景按需拉取 `detail` 与 `versions`
 *     补全真实切片/实体/图片数与后端 `error_msg`；网络查询失败仅展示同步异常提示，绝不误判为入库失败。
 * 核心对外导出：
 *   - `formatFileSize`、`formatElapsedClock`、`formatElapsedChinese`
 *   - `resolveDocListStatus`、`hasActiveIngest`、`applyUploadProgress`、`classifyUploadError`
 *   - `buildTrackItemFromFile`、`buildTrackItemFromDoc`、`useIngestProgress`
 */

import { onBeforeUnmount, onMounted, ref, type Ref } from 'vue'
import { ErrorCode } from '@travel-kb/shared'
import { bDocsApi, type UploadProgressEvent } from '@/api/bApi'
import type {
  DocItem,
  DocVersionItem,
  IngestErrorKind,
  IngestTaskPhase,
  IngestTrackItem,
} from '@/types/admin'

/** 列表单元格统一解析状态结构（同时兼顾首次入库与新版本替换）。 */
export interface ResolvedDocListStatus {
  kind: 'pending' | 'processing' | 'ready' | 'failed'
  isReplace: boolean
  targetVersion: number
  currentVersion: number
}

/** 将字节数格式化为易读的文件大小字符串（如 12.56 MB）。 */
export function formatFileSize(bytes: number): string {
  if (!Number.isFinite(bytes) || bytes <= 0) return '0 B'
  if (bytes < 1024) return `${bytes} B`
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${(bytes / (1024 * 1024)).toFixed(2)} MB`
}

/** 将毫秒耗时格式化为时钟样式（如 00:12、01:26）。 */
export function formatElapsedClock(ms: number): string {
  const totalSec = Math.max(0, Math.floor(ms / 1000))
  const hours = Math.floor(totalSec / 3600)
  const mins = Math.floor((totalSec % 3600) / 60)
  const secs = totalSec % 60
  const pad = (n: number) => String(n).padStart(2, '0')
  return hours > 0 ? `${pad(hours)}:${pad(mins)}:${pad(secs)}` : `${pad(mins)}:${pad(secs)}`
}

/** 将毫秒耗时格式化为中文完成摘要（如 1分26秒、12秒）。 */
export function formatElapsedChinese(ms: number): string {
  const totalSec = Math.max(1, Math.floor(ms / 1000))
  const mins = Math.floor(totalSec / 60)
  const secs = totalSec % 60
  if (mins <= 0) return `${secs}秒`
  return `${mins}分${secs}秒`
}

/**
 * 综合 `current_version`、`latest_version`、`latest_version_status` 与 `parse_status`
 * 计算文档当前展示状态：当存在新版本（v2）处于 `pending`/`processing`/`failed` 时优先展示新版本状态。
 */
export function resolveDocListStatus(doc: DocItem): ResolvedDocListStatus {
  const latestVer = doc.latest_version ?? doc.current_version
  const isReplace = latestVer > doc.current_version
  if (isReplace) {
    if (doc.latest_version_status === 'pending') {
      return { kind: 'pending', isReplace: true, targetVersion: latestVer, currentVersion: doc.current_version }
    }
    if (doc.latest_version_status === 'processing') {
      return { kind: 'processing', isReplace: true, targetVersion: latestVer, currentVersion: doc.current_version }
    }
    if (doc.latest_version_status === 'failed') {
      return { kind: 'failed', isReplace: true, targetVersion: latestVer, currentVersion: doc.current_version }
    }
  }
  return {
    kind: doc.parse_status,
    isReplace: false,
    targetVersion: doc.current_version,
    currentVersion: doc.current_version,
  }
}

/** 判断文档是否存在需要持续轮询的后台入库任务。 */
export function hasActiveIngest(doc: DocItem): boolean {
  const resolved = resolveDocListStatus(doc)
  return resolved.kind === 'pending' || resolved.kind === 'processing'
}

/** 判断追踪项是否处于后台入库等待/执行阶段（可轮询）。 */
export function isTrackItemBackendActive(item: IngestTrackItem): boolean {
  return item.phase === 'pending' || item.phase === 'processing'
}

/** 判断追踪项是否仍在浏览器向服务器传输文件阶段。 */
export function isTrackItemTransferring(item: IngestTrackItem): boolean {
  return item.phase === 'validating' || item.phase === 'uploading' || item.phase === 'confirming'
}

/** 将 Axios `onUploadProgress` 事件映射到追踪项，区分传输中与等待服务器确认。 */
export function applyUploadProgress(item: IngestTrackItem, event: UploadProgressEvent): void {
  const loaded = Math.max(0, event.loaded ?? 0)
  const total = typeof event.total === 'number' && event.total > 0 ? event.total : null
  item.uploadLoaded = loaded
  item.uploadTotal = total
  if (total !== null) {
    const pct = Math.min(100, Math.round((loaded / total) * 100))
    item.uploadPercent = pct
    // 文件字节发送完毕后进入等待服务器确认，禁止直接等同于后台入库完成
    item.phase = pct >= 100 ? 'confirming' : 'uploading'
  } else {
    item.uploadPercent = 0
    item.phase = 'uploading'
  }
}

function isCanceledError(err: unknown): boolean {
  const e = err as { code?: string; name?: string } | null
  return e?.code === 'ERR_CANCELED' || e?.name === 'CanceledError' || e?.name === 'AbortError'
}

/** 区分上传阶段错误类别，保留后端真实错误文案，避免将所有异常硬编码为格式错误。 */
export function classifyUploadError(err: unknown): { errorKind: IngestErrorKind; errorMsg: string } {
  if (isCanceledError(err)) {
    return { errorKind: 'transfer', errorMsg: '已取消文件上传' }
  }
  const e = err as { code?: number; httpStatus?: number; message?: string } | null
  if (e?.code === ErrorCode.UNSUPPORTED_FILE) {
    return { errorKind: 'validation', errorMsg: e.message || '文件格式不对，上传失败' }
  }
  if (e?.code === ErrorCode.DOC_LOCKED) {
    return { errorKind: 'ingest', errorMsg: e.message || '该文档正在解析或版本替换中，请稍后再试' }
  }
  if (e?.httpStatus && e.httpStatus >= 400) {
    return {
      errorKind: e.httpStatus >= 500 ? 'transfer' : 'validation',
      errorMsg: e.message || `上传请求失败（HTTP ${e.httpStatus}）`,
    }
  }
  return {
    errorKind: 'network_unknown',
    errorMsg: e?.message || '网络连接异常，文件传输状态未知，请检查列表后重试',
  }
}

/** 由本地待上传文件构造追踪项。 */
export function buildTrackItemFromFile(params: {
  key: string
  mode: 'create' | 'replace'
  file: File
  title: string
  docId?: number | null
  currentVersion?: number | null
  initialPhase?: IngestTaskPhase
}): IngestTrackItem {
  const ext = params.file.name.split('.').pop()?.toLowerCase() ?? ''
  return {
    key: params.key,
    mode: params.mode,
    docId: params.docId ?? null,
    version: null,
    currentVersion: params.currentVersion ?? null,
    taskId: null,
    title: params.title || params.file.name.replace(/\.[^.]+$/, ''),
    fileName: params.file.name,
    fileSize: params.file.size,
    fileExt: ext,
    phase: params.initialPhase ?? 'waiting',
    uploadLoaded: 0,
    uploadTotal: params.file.size > 0 ? params.file.size : null,
    uploadPercent: 0,
    startedAt: Date.now(),
    finishedAt: null,
    chunkCount: null,
    entityCount: null,
    imageCount: null,
    errorKind: null,
    errorMsg: '',
    canRetry: false,
    stageHint: null,
  }
}

/** 由服务端列表文档记录恢复追踪项（支持页面刷新或重新打开进度详情）。 */
export function buildTrackItemFromDoc(doc: DocItem, cachedErrorMsg?: string): IngestTrackItem {
  const resolved = resolveDocListStatus(doc)
  const phase: IngestTaskPhase =
    resolved.kind === 'ready'
      ? 'completed'
      : resolved.kind === 'failed'
        ? 'failed'
        : resolved.kind
  const parsedTime = doc.updated_at ? Date.parse(doc.updated_at) : NaN
  const startedAt = Number.isFinite(parsedTime) ? parsedTime : Date.now()

  return {
    key: `doc_${doc.id}_v${resolved.targetVersion}`,
    mode: resolved.isReplace ? 'replace' : 'existing',
    docId: doc.id,
    version: resolved.targetVersion,
    currentVersion: doc.current_version,
    taskId: null,
    title: doc.title,
    fileName: doc.file_ext ? `${doc.title}.${doc.file_ext}` : doc.title,
    fileSize: doc.file_size ?? 0,
    fileExt: doc.file_ext ?? '',
    phase,
    uploadLoaded: doc.file_size ?? 0,
    uploadTotal: doc.file_size > 0 ? doc.file_size : null,
    uploadPercent: 100,
    startedAt,
    finishedAt: phase === 'completed' || phase === 'failed' ? Date.now() : null,
    chunkCount: typeof doc.chunk_count === 'number' ? doc.chunk_count : null,
    entityCount: typeof doc.entity_count === 'number' ? doc.entity_count : null,
    imageCount: typeof doc.image_count === 'number' ? doc.image_count : null,
    errorKind: phase === 'failed' ? 'ingest' : null,
    errorMsg: cachedErrorMsg || doc.error_msg || '',
    canRetry: phase === 'failed',
    stageHint: null,
  }
}

interface UseIngestProgressOptions {
  /** 当前列表页的文档数据引用，用于检测后台任务与复用列表响应。 */
  listItems: Ref<DocItem[]>
  /** 当前弹窗内展示的追踪任务列表引用。 */
  trackedItems: Ref<IngestTrackItem[]>
  /** 当前是否有任意进度弹窗处于打开状态（打开时采用 2 秒高频轮询，否则 5 秒）。 */
  isDialogOpen: Ref<boolean>
  /** 执行一次静默列表刷新的回调（返回最新列表或抛出网络异常）。 */
  fetchListSilent: () => Promise<DocItem[]>
}

/**
 * 统一后台入库状态轮询与错误原因补拉控制器。
 *
 * 设计要点（对齐需求 §12）：
 * - 全局仅维护一个定时器，禁止为每个文档创建独立定时器。
 * - 通过 `inFlight` 与 `pollSeq` 防止并发重入和旧请求覆盖新任务状态。
 * - 页面隐藏（`document.hidden`）时暂停轮询，恢复可见时立即刷新一次。
 * - 网络查询失败仅展示「任务状态同步异常，正在重新连接。」，绝不误判为入库失败。
 */
export function useIngestProgress(options: UseIngestProgressOptions) {
  const syncError = ref('')
  const errorMsgCache = ref<Record<number, string>>({})

  let timer: number | null = null
  let activeIntervalMs: number | null = null
  let inFlight = false
  let pollSeq = 0

  /** 将目标版本对象（来自 `GET /versions`）同步到追踪项。 */
  function applyVersionRecord(item: IngestTrackItem, ver: DocVersionItem) {
    if (ver.file_name) item.fileName = ver.file_name
    if (ver.status === 'pending') {
      item.phase = 'pending'
    } else if (ver.status === 'processing') {
      item.phase = 'processing'
    } else if (ver.status === 'active') {
      item.phase = 'completed'
      item.finishedAt = item.finishedAt ?? Date.now()
      item.chunkCount = ver.chunk_count
      item.entityCount = ver.entity_count
      item.imageCount = ver.image_count
      item.errorKind = null
      item.errorMsg = ''
      item.canRetry = false
    } else if (ver.status === 'failed') {
      item.phase = 'failed'
      item.finishedAt = item.finishedAt ?? Date.now()
      item.errorKind = 'ingest'
      item.errorMsg = ver.error_msg || item.errorMsg || '后台解析入库失败，请稍后重试'
      item.canRetry = true
      if (item.docId !== null && ver.error_msg) {
        errorMsgCache.value[item.docId] = ver.error_msg
      }
    }
  }

  /** 利用最新文档列表数据批量同步追踪项，减少重复单文档查询。 */
  function syncTrackedFromList(docs: DocItem[]) {
    const byId = new Map(docs.map((d) => [d.id, d]))
    for (const item of options.trackedItems.value) {
      if (item.docId === null) continue
      if (isTrackItemTransferring(item) || item.phase === 'waiting') continue
      const doc = byId.get(item.docId)
      if (!doc) continue

      item.currentVersion = doc.current_version
      const targetVer = item.version ?? doc.latest_version ?? doc.current_version

      // 新版本替换场景：比对目标版本与 current_version / latest_version
      if (item.mode === 'replace' || targetVer > doc.current_version) {
        if (doc.current_version >= targetVer && doc.parse_status === 'ready') {
          item.phase = 'completed'
          item.finishedAt = item.finishedAt ?? Date.now()
          item.chunkCount = typeof doc.chunk_count === 'number' ? doc.chunk_count : item.chunkCount
          item.entityCount = typeof doc.entity_count === 'number' ? doc.entity_count : item.entityCount
          item.imageCount = typeof doc.image_count === 'number' ? doc.image_count : item.imageCount
          item.errorKind = null
          item.errorMsg = ''
          item.canRetry = false
        } else if (doc.latest_version === targetVer && doc.latest_version_status === 'failed') {
          item.phase = 'failed'
          item.finishedAt = item.finishedAt ?? Date.now()
          item.errorKind = 'ingest'
          item.canRetry = true
          if (errorMsgCache.value[doc.id]) {
            item.errorMsg = errorMsgCache.value[doc.id]
          }
        } else if (doc.latest_version === targetVer && doc.latest_version_status === 'processing') {
          item.phase = 'processing'
        } else if (doc.latest_version === targetVer && doc.latest_version_status === 'pending') {
          item.phase = 'pending'
        }
        continue
      }

      // 首次入库或普通文档场景
      if (doc.parse_status === 'ready') {
        item.phase = 'completed'
        item.finishedAt = item.finishedAt ?? Date.now()
        item.chunkCount = typeof doc.chunk_count === 'number' ? doc.chunk_count : item.chunkCount
        item.entityCount = typeof doc.entity_count === 'number' ? doc.entity_count : item.entityCount
        item.imageCount = typeof doc.image_count === 'number' ? doc.image_count : item.imageCount
        item.errorKind = null
        item.errorMsg = ''
        item.canRetry = false
      } else if (doc.parse_status === 'failed') {
        item.phase = 'failed'
        item.finishedAt = item.finishedAt ?? Date.now()
        item.errorKind = 'ingest'
        item.canRetry = true
        if (doc.error_msg || errorMsgCache.value[doc.id]) {
          item.errorMsg = doc.error_msg || errorMsgCache.value[doc.id]
        }
      } else {
        item.phase = doc.parse_status
      }
    }
  }

  /** 拉取单文档详情及版本历史，用于精确同步目标版本状态与真实 `error_msg`。 */
  async function hydrateTrackItem(item: IngestTrackItem, expectedSeq?: number): Promise<void> {
    if (item.docId === null) return
    const [detailRes, versionsRes] = await Promise.allSettled([
      bDocsApi.detail(item.docId, { silent: true }),
      bDocsApi.getVersions(item.docId, { silent: true }),
    ])
    // 防止旧轮询响应覆盖新任务状态
    if (expectedSeq !== undefined && expectedSeq !== pollSeq) return

    if (detailRes.status === 'fulfilled') {
      const detail = detailRes.value
      item.currentVersion = detail.current_version
      if (detail.error_msg) {
        errorMsgCache.value[detail.id] = detail.error_msg
      }
      if (item.mode !== 'replace' && detail.parse_status === 'ready') {
        item.chunkCount = typeof detail.chunk_count === 'number' ? detail.chunk_count : item.chunkCount
        item.entityCount = typeof detail.entity_count === 'number' ? detail.entity_count : item.entityCount
        item.imageCount = typeof detail.image_count === 'number' ? detail.image_count : item.imageCount
      }
    }

    if (versionsRes.status === 'fulfilled' && Array.isArray(versionsRes.value)) {
      const targetVer = item.version ?? item.currentVersion
      const matched =
        versionsRes.value.find((v) => v.version === targetVer) ?? versionsRes.value[0]
      if (matched) {
        applyVersionRecord(item, matched)
      }
    } else if (detailRes.status === 'fulfilled') {
      const detail = detailRes.value
      if (detail.parse_status === 'failed') {
        item.phase = 'failed'
        item.finishedAt = item.finishedAt ?? Date.now()
        item.errorKind = 'ingest'
        item.errorMsg = detail.error_msg || item.errorMsg || '后台解析入库失败'
        item.canRetry = true
      } else if (detail.parse_status === 'ready') {
        item.phase = 'completed'
        item.finishedAt = item.finishedAt ?? Date.now()
      } else {
        item.phase = detail.parse_status
      }
    }

    if (detailRes.status === 'rejected' && versionsRes.status === 'rejected') {
      throw detailRes.reason
    }
  }

  /** 为列表失败行懒加载真实 `error_msg`（列表接口不返回 `error_msg` 时调用）。 */
  async function ensureDocErrorMsg(doc: DocItem): Promise<string> {
    if (doc.error_msg) {
      errorMsgCache.value[doc.id] = doc.error_msg
      return doc.error_msg
    }
    if (errorMsgCache.value[doc.id]) {
      return errorMsgCache.value[doc.id]
    }
    try {
      const resolved = resolveDocListStatus(doc)
      if (resolved.isReplace) {
        const versions = await bDocsApi.getVersions(doc.id, { silent: true })
        const target = versions.find((v) => v.version === resolved.targetVersion) ?? versions[0]
        const msg = target?.error_msg || '新版本解析入库失败，请重试'
        errorMsgCache.value[doc.id] = msg
        return msg
      }
      const detail = await bDocsApi.detail(doc.id, { silent: true })
      const msg = detail.error_msg || '后台解析入库失败，请查看日志或重试'
      errorMsgCache.value[doc.id] = msg
      return msg
    } catch {
      return '暂无法获取失败详情，请稍后重试'
    }
  }

  /** 计算当前应使用的轮询间隔：弹窗有活跃后台任务 2s，列表有活跃任务 5s，否则停止。 */
  function computeDesiredInterval(): number | null {
    if (typeof document !== 'undefined' && document.hidden) {
      return null
    }
    const modalHasActive =
      options.isDialogOpen.value && options.trackedItems.value.some(isTrackItemBackendActive)
    if (modalHasActive) return 2000

    const listHasActive = options.listItems.value.some(hasActiveIngest)
    const trackedHasActive = options.trackedItems.value.some(isTrackItemBackendActive)
    if (listHasActive || trackedHasActive) return 5000
    return null
  }

  function stopPolling() {
    if (timer !== null) {
      window.clearInterval(timer)
      timer = null
      activeIntervalMs = null
    }
  }

  /** 执行单次防重入轮询，同时更新列表与进度弹窗中的追踪项。 */
  async function pollOnce() {
    if (inFlight) return
    inFlight = true
    const seq = ++pollSeq
    try {
      const latestDocs = await options.fetchListSilent()
      if (seq !== pollSeq) return
      syncTrackedFromList(latestDocs)

      // 弹窗打开时，对单文件/版本替换或尚未拿到错误原因的失败项补查详情与版本历史
      const needHydrate = options.trackedItems.value.filter(
        (item) =>
          item.docId !== null &&
          ((options.isDialogOpen.value &&
            options.trackedItems.value.length === 1 &&
            (isTrackItemBackendActive(item) ||
              (item.phase === 'completed' && item.chunkCount === null))) ||
            (item.phase === 'failed' && !item.errorMsg))
      )
      for (const item of needHydrate) {
        await hydrateTrackItem(item, seq)
      }
      // 网络恢复，清空同步异常提示
      syncError.value = ''
    } catch {
      // 网络查询异常仅提示正在重连，严禁把任务直接判定为入库失败
      syncError.value = '任务状态同步异常，正在重新连接。'
    } finally {
      inFlight = false
      syncPolling()
    }
  }

  /** 根据当前活跃任务与弹窗开关动态启停或切换轮询周期（2s / 5s / 停止）。 */
  function syncPolling() {
    const desired = computeDesiredInterval()
    if (desired === null) {
      stopPolling()
      return
    }
    if (timer !== null && activeIntervalMs === desired) {
      return
    }
    stopPolling()
    activeIntervalMs = desired
    timer = window.setInterval(() => {
      void pollOnce()
    }, desired)
  }

  /** 重置轮询序号，防止切换新任务后被上一轮飞行中请求覆盖状态。 */
  function bumpPollGeneration() {
    pollSeq += 1
    syncError.value = ''
  }

  function handleVisibilityChange() {
    if (document.hidden) {
      stopPolling()
    } else if (computeDesiredInterval() !== null) {
      void pollOnce()
      syncPolling()
    }
  }

  onMounted(() => {
    document.addEventListener('visibilitychange', handleVisibilityChange)
  })

  onBeforeUnmount(() => {
    stopPolling()
    document.removeEventListener('visibilitychange', handleVisibilityChange)
  })

  return {
    syncError,
    errorMsgCache,
    pollOnce,
    syncPolling,
    stopPolling,
    hydrateTrackItem,
    ensureDocErrorMsg,
    syncTrackedFromList,
    bumpPollGeneration,
  }
}
