<!--
  M11 文档详情 5-Tab 抽屉组件（DocumentDetailDrawer.vue）。

  所属模块：M11 B 端后台（对应 docs/specs/M11 §3.3 & D4 admin_preview 图片签名）
  核心职责：
    - 懒加载 5 个 Tab：标准 Markdown 预览（支持源码切换 + admin_preview 短时签名）、
      切片列表、内嵌图片网格（admin_preview）、抽取图谱三元组、版本历史。
    - 提供原文件与标准 MD 流式下载。
-->
<script setup lang="ts">
import { ref, watch } from 'vue'
import { ElImageViewer } from 'element-plus'
import {
  CATEGORY_LABEL_MAP,
  MarkdownRenderer,
  extractImageKeysFromMarkdown,
} from '@travel-kb/shared'
import { bDocsApi, signBImages } from '@/api/bApi'
import type {
  DocChunkItem,
  DocGraphTriple,
  DocImageItem,
  DocItem,
  DocVersionItem,
} from '@/types/admin'

const props = defineProps<{
  modelValue: boolean
  docId: number | null
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', val: boolean): void
}>()

const activeTab = ref('md')
const loading = ref(false)
const doc = ref<DocItem | null>(null)
const markdownText = ref('')
const showRawMd = ref(false)
const adminImageUrlMap = ref<Record<string, string>>({})
const chunks = ref<DocChunkItem[]>([])
const images = ref<DocImageItem[]>([])
const graphTriples = ref<DocGraphTriple[]>([])
const versions = ref<DocVersionItem[]>([])

const previewVisible = ref(false)
const previewImages = ref<string[]>([])
const previewIndex = ref(0)

async function loadTabData(tab: string) {
  if (!props.docId) return
  loading.value = true
  try {
    if (tab === 'md') {
      const res = await bDocsApi.getMarkdown(props.docId)
      markdownText.value = res?.content || ''
      if (res?.image_url_map) {
        adminImageUrlMap.value = { ...adminImageUrlMap.value, ...res.image_url_map }
      }
      const missingKeys = extractImageKeysFromMarkdown(markdownText.value).filter(
        (k) => !adminImageUrlMap.value[k]
      )
      if (missingKeys.length > 0) {
        const signed = await signBImages(missingKeys, 'admin_preview')
        adminImageUrlMap.value = { ...adminImageUrlMap.value, ...signed }
      }
    } else if (tab === 'chunks') {
      const page = await bDocsApi.getChunks(props.docId, 1, 100)
      chunks.value = page.items ?? []
    } else if (tab === 'images') {
      const list = await bDocsApi.getImages(props.docId)
      images.value = Array.isArray(list) ? list : []
      for (const img of images.value as Array<DocImageItem & { url?: string }>) {
        if (img.url) adminImageUrlMap.value[img.image_key] = img.url
      }
      const missingKeys = images.value.map((i) => i.image_key).filter((k) => !adminImageUrlMap.value[k])
      if (missingKeys.length > 0) {
        const signed = await signBImages(missingKeys, 'admin_preview')
        adminImageUrlMap.value = { ...adminImageUrlMap.value, ...signed }
      }
    } else if (tab === 'graph') {
      const res = await bDocsApi.getGraph(props.docId)
      const nodeMap = new Map((res?.nodes ?? []).map((n) => [n.uid, n]))
      graphTriples.value = (res?.edges ?? []).map((e) => ({
        source_name: nodeMap.get(e.source)?.name || e.source,
        source_type: nodeMap.get(e.source)?.label,
        rel_type: e.desc ? `${e.type} · ${e.desc}` : e.type,
        target_name: nodeMap.get(e.target)?.name || e.target,
        target_type: nodeMap.get(e.target)?.label,
      }))
    } else if (tab === 'versions') {
      const list = await bDocsApi.getVersions(props.docId)
      versions.value = Array.isArray(list) ? list : []
    }
  } finally {
    loading.value = false
  }
}

watch(
  () => [props.modelValue, props.docId] as const,
  async ([open, id]) => {
    if (open && id) {
      activeTab.value = 'md'
      showRawMd.value = false
      doc.value = await bDocsApi.detail(id)
      await loadTabData('md')
    }
  }
)

function openPreview(url: string, allUrls: string[]) {
  previewImages.value = allUrls.length > 0 ? allUrls : [url]
  previewIndex.value = Math.max(0, previewImages.value.indexOf(url))
  previewVisible.value = true
}
</script>

<template>
  <el-drawer
    :model-value="modelValue"
    size="72%"
    :title="doc?.title || '文档详情'"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div v-if="doc" class="dd-head-bar">
      <div class="dd-badges">
        <el-tag :type="doc.visibility === 'internal' ? 'danger' : 'primary'">
          {{ doc.visibility === 'internal' ? '内部资料' : '公开资料' }}
        </el-tag>
        <el-tag type="info">{{ doc.destination_path }}</el-tag>
        <el-tag type="info">{{ CATEGORY_LABEL_MAP[doc.category] }}</el-tag>
        <el-tag type="success">当前版本 v{{ doc.current_version }}</el-tag>
      </div>
      <div class="dd-downloads">
        <el-button size="small" @click="bDocsApi.downloadFile(doc.id, 'raw', `${doc.title}.${doc.file_ext}`)">
          下载原文件
        </el-button>
        <el-button size="small" type="primary" plain @click="bDocsApi.downloadFile(doc.id, 'md', `${doc.title}.md`)">
          下载标准 MD
        </el-button>
      </div>
    </div>

    <el-tabs v-model="activeTab" @tab-change="(name: string | number) => loadTabData(String(name))">
      <el-tab-pane label="标准 Markdown 预览" name="md">
        <div style="display: flex; justify-content: space-between; margin-bottom: 10px">
          <span style="font-size: 12px; color: #64748b">图片已启用 <code>admin_preview</code> 短时签名预览</span>
          <el-button size="small" @click="showRawMd = !showRawMd">
            {{ showRawMd ? '切换渲染视图' : '查看 Markdown 源码' }}
          </el-button>
        </div>
        <div v-loading="loading">
          <pre v-if="showRawMd" class="dd-raw-md">{{ markdownText }}</pre>
          <div v-else class="b-card">
            <MarkdownRenderer
              :content="markdownText"
              :image-url-map="adminImageUrlMap"
              @image-click="openPreview"
            />
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="切片列表" name="chunks">
        <div v-loading="loading" style="display: flex; flex-direction: column; gap: 10px">
          <el-empty v-if="chunks.length === 0" description="暂无切片数据" />
          <div v-for="c in chunks" :key="c.chunk_id" class="b-card">
            <div style="display: flex; justify-content: space-between; margin-bottom: 6px">
              <el-tag size="small">{{ c.chunk_id }}</el-tag>
              <span style="font-size: 12px; color: #64748b">
                {{ c.section_title || '正文' }} · 附图 {{ c.image_keys?.length ?? 0 }} 张
              </span>
            </div>
            <div style="font-size: 13px; color: #334155; white-space: pre-wrap; line-height: 1.65">
              {{ c.content }}
            </div>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="内嵌图片网格" name="images">
        <div v-loading="loading">
          <el-empty v-if="images.length === 0" description="该文档未抽取到内嵌图片" />
          <div v-else class="dd-img-grid">
            <div v-for="img in images" :key="img.image_key" class="dd-img-card">
              <img
                :src="adminImageUrlMap[img.image_key]"
                :alt="img.caption_hint || img.image_key"
                @click="
                  openPreview(
                    adminImageUrlMap[img.image_key],
                    images.map((i) => adminImageUrlMap[i.image_key]).filter(Boolean)
                  )
                "
              />
              <div class="dd-img-meta">
                <strong>{{ img.image_key }}</strong>
                <span>{{ img.caption_hint || '无说明' }}</span>
              </div>
            </div>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="抽取图谱三元组" name="graph">
        <div v-loading="loading">
          <el-empty v-if="graphTriples.length === 0" description="暂无抽取的景区/特产美食关系" />
          <div v-for="(t, idx) in graphTriples" :key="idx" class="dd-triple">
            <el-tag>{{ t.source_name }}</el-tag>
            <span class="dd-rel">—[ {{ t.rel_type }} ]→</span>
            <el-tag type="success">{{ t.target_name }}</el-tag>
          </div>
        </div>
      </el-tab-pane>

      <el-tab-pane label="版本历史" name="versions">
        <el-table v-loading="loading" :data="versions" border>
          <el-table-column prop="version" label="版本" width="80">
            <template #default="{ row }">v{{ row.version }}</template>
          </el-table-column>
          <el-table-column prop="status" label="状态" width="120" />
          <el-table-column label="切片 / 实体 / 图片" width="160">
            <template #default="{ row }">
              {{ row.chunk_count }} / {{ row.entity_count }} / {{ row.image_count }}
            </template>
          </el-table-column>
          <el-table-column prop="error_msg" label="备注 / 错误" />
          <el-table-column prop="created_at" label="创建时间" width="180" />
        </el-table>
      </el-tab-pane>
    </el-tabs>

    <ElImageViewer
      v-if="previewVisible"
      :url-list="previewImages"
      :initial-index="previewIndex"
      @close="previewVisible = false"
    />
  </el-drawer>
</template>

<style scoped>
.dd-head-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 14px;
}
.dd-badges,
.dd-downloads {
  display: flex;
  gap: 8px;
  flex-wrap: wrap;
}
.dd-raw-md {
  background: #0f172a;
  color: #e2e8f0;
  padding: 14px;
  border-radius: 10px;
  overflow: auto;
  font-size: 12.5px;
  line-height: 1.65;
}
.dd-img-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(210px, 1fr));
  gap: 12px;
}
.dd-img-card {
  border: 1px solid #e2e8f0;
  border-radius: 10px;
  overflow: hidden;
  background: #ffffff;
}
.dd-img-card img {
  width: 100%;
  height: 140px;
  object-fit: cover;
  display: block;
  cursor: zoom-in;
}
.dd-img-meta {
  padding: 8px 10px;
  font-size: 12px;
  display: flex;
  flex-direction: column;
  gap: 3px;
  color: #475569;
}
.dd-triple {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 8px 12px;
  border: 1px solid #e2e8f0;
  border-radius: 8px;
  background: #f8fafc;
  margin-bottom: 8px;
}
.dd-rel {
  font-size: 12px;
  color: #64748b;
}
</style>
