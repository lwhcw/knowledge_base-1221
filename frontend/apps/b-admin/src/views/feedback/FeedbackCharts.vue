<!--
  M11 反馈原因分布与知识缺口 Top-N 本地 ECharts 5 图表组件（FeedbackCharts.vue）。

  所属模块：M11 B 端后台（对应 docs/specs/M11 §3.4）
  核心职责：
    - 使用本地打包的 ECharts 5（零外链 CDN，内网离线可用）渲染点踩原因环形饼图与高频缺口横向柱状图。
    - 通过 ResizeObserver 响应窗口尺寸变化；点击知识缺口柱条派发 `gap-click` 事件，一键跳转新建补充文档。
-->
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import * as echarts from 'echarts'
import type { FeedbackStatsResp } from '@/types/admin'

const props = defineProps<{
  stats: FeedbackStatsResp | null
}>()

const emit = defineEmits<{
  (e: 'gap-click', topic: string): void
}>()

const pieRef = ref<HTMLElement | null>(null)
const barRef = ref<HTMLElement | null>(null)
let pieChart: echarts.ECharts | null = null
let barChart: echarts.ECharts | null = null
let ro: ResizeObserver | null = null

function renderCharts() {
  if (!props.stats) return

  if (pieRef.value) {
    pieChart = pieChart ?? echarts.init(pieRef.value)
    pieChart.setOption({
      tooltip: { trigger: 'item', formatter: '{b}: {c} ({d}%)' },
      legend: { orient: 'vertical', right: 8, top: 'center', textStyle: { fontSize: 12 } },
      color: ['#f59e0b', '#2563eb', '#ef4444', '#8b5cf6', '#94a3b8'],
      series: [
        {
          type: 'pie',
          radius: ['48%', '74%'],
          center: ['36%', '50%'],
          label: { show: false },
          data: props.stats.reason_distribution.map((r) => ({ name: r.label, value: r.count })),
        },
      ],
    })
  }

  if (barRef.value) {
    barChart = barChart ?? echarts.init(barRef.value)
    const gaps = [...(props.stats.knowledge_gaps ?? [])].reverse()
    barChart.setOption({
      tooltip: { trigger: 'axis', axisPointer: { type: 'shadow' } },
      grid: { left: 140, right: 24, top: 12, bottom: 24 },
      xAxis: { type: 'value', minInterval: 1 },
      yAxis: {
        type: 'category',
        data: gaps.map((g) => g.topic_query),
        axisLabel: { width: 125, overflow: 'truncate' },
      },
      series: [
        {
          name: '未命中/触发联网次数',
          type: 'bar',
          barMaxWidth: 20,
          itemStyle: { color: '#2563eb', borderRadius: [0, 5, 5, 0] },
          data: gaps.map((g) => g.hit_count),
        },
      ],
    })
    barChart.off('click')
    barChart.on('click', (params) => {
      if (typeof params.name === 'string' && params.name) {
        emit('gap-click', params.name)
      }
    })
  }
}

onMounted(() => {
  renderCharts()
  ro = new ResizeObserver(() => {
    pieChart?.resize()
    barChart?.resize()
  })
  if (pieRef.value) ro.observe(pieRef.value)
  if (barRef.value) ro.observe(barRef.value)
})

watch(() => props.stats, renderCharts, { deep: true })

onBeforeUnmount(() => {
  ro?.disconnect()
  pieChart?.dispose()
  barChart?.dispose()
})
</script>

<template>
  <div class="charts-grid">
    <div class="b-card">
      <div class="chart-title">点踩原因分布</div>
      <div ref="pieRef" class="chart-box" />
    </div>
    <div class="b-card">
      <div class="chart-title">
        高频联网 / 知识缺口 Top-N
        <small style="color: #64748b; font-weight: 400">（点击柱条可一键新建补充文档）</small>
      </div>
      <div ref="barRef" class="chart-box" />
    </div>
  </div>
</template>

<style scoped>
.charts-grid {
  display: grid;
  grid-template-columns: 10fr 14fr;
  gap: 14px;
  margin-bottom: 14px;
}
.chart-title {
  font-size: 14px;
  font-weight: 600;
  color: #0f172a;
  margin-bottom: 10px;
}
.chart-box {
  width: 100%;
  height: 260px;
}
</style>
