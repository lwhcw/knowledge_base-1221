<!--
  四季代码渲染轻量粒子特效组件（SeasonCanvas.vue）。

  所属模块：M10 C 端前台（视觉氛围层）
  核心职责：
    - 使用单层 HTML5 Canvas + requestAnimationFrame 纯代码绘制四季飘落粒子：
      春（樱花花瓣）、夏（明媚光斑）、秋（红枫落叶）、冬（六角雪花）。
    - 自动尊重系统 `prefers-reduced-motion: reduce` 无障碍偏好，并支持用户随时开关，
      组件销毁时自动取消动画帧与 resize 监听，零内存泄漏。
-->
<script setup lang="ts">
import { onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { SeasonThemeInfo } from '@travel-kb/shared'

const props = defineProps<{
  season: SeasonThemeInfo
  enabled: boolean
}>()

const canvasRef = ref<HTMLCanvasElement | null>(null)
let rafId = 0
let resizeObserver: ResizeObserver | null = null

interface Particle {
  x: number
  y: number
  size: number
  vx: number
  vy: number
  angle: number
  spin: number
  opacity: number
  color: string
}

let particles: Particle[] = []

function createParticles(width: number, height: number): Particle[] {
  const count = Math.min(36, Math.max(18, Math.floor(width / 42)))
  const colors = props.season.particleColors
  return Array.from({ length: count }, () => ({
    x: Math.random() * width,
    y: Math.random() * height,
    size: props.season.particleKind === 'snow' ? 2.5 + Math.random() * 4 : 4 + Math.random() * 5,
    vx: (Math.random() - 0.5) * 0.65,
    vy: 0.45 + Math.random() * 0.95,
    angle: Math.random() * Math.PI * 2,
    spin: (Math.random() - 0.5) * 0.025,
    opacity: 0.35 + Math.random() * 0.45,
    color: colors[Math.floor(Math.random() * colors.length)] || '#ffffff',
  }))
}

function drawParticle(ctx: CanvasRenderingContext2D, p: Particle) {
  ctx.save()
  ctx.translate(p.x, p.y)
  ctx.rotate(p.angle)
  ctx.globalAlpha = p.opacity
  ctx.fillStyle = p.color

  if (props.season.particleKind === 'snow') {
    ctx.beginPath()
    ctx.arc(0, 0, p.size, 0, Math.PI * 2)
    ctx.fill()
  } else if (props.season.particleKind === 'sparkle') {
    ctx.beginPath()
    for (let i = 0; i < 4; i++) {
      const a = (i * Math.PI) / 2
      ctx.lineTo(Math.cos(a) * p.size, Math.sin(a) * p.size)
      ctx.lineTo(Math.cos(a + Math.PI / 4) * (p.size * 0.35), Math.sin(a + Math.PI / 4) * (p.size * 0.35))
    }
    ctx.closePath()
    ctx.fill()
  } else {
    // 花瓣或枫叶的椭圆流体形态
    ctx.beginPath()
    ctx.ellipse(0, 0, p.size, p.size * 0.52, 0, 0, Math.PI * 2)
    ctx.fill()
  }
  ctx.restore()
}

function stopLoop() {
  if (rafId) {
    cancelAnimationFrame(rafId)
    rafId = 0
  }
}

function startLoop() {
  stopLoop()
  const canvas = canvasRef.value
  if (!canvas || !props.enabled) return
  if (window.matchMedia?.('(prefers-reduced-motion: reduce)').matches) return

  const ctx = canvas.getContext('2d')
  if (!ctx) return

  const resize = () => {
    const parent = canvas.parentElement
    const w = parent ? parent.clientWidth : window.innerWidth
    const h = parent ? parent.clientHeight : window.innerHeight
    canvas.width = w
    canvas.height = h
    particles = createParticles(w, h)
  }

  resize()
  if (resizeObserver) resizeObserver.disconnect()
  resizeObserver = new ResizeObserver(resize)
  if (canvas.parentElement) resizeObserver.observe(canvas.parentElement)

  const tick = () => {
    ctx.clearRect(0, 0, canvas.width, canvas.height)
    for (const p of particles) {
      p.x += p.vx + Math.sin(p.angle) * 0.25
      p.y += p.vy
      p.angle += p.spin
      if (p.y > canvas.height + 12) {
        p.y = -12
        p.x = Math.random() * canvas.width
      }
      if (p.x < -16) p.x = canvas.width + 16
      if (p.x > canvas.width + 16) p.x = -16
      drawParticle(ctx, p)
    }
    rafId = requestAnimationFrame(tick)
  }
  rafId = requestAnimationFrame(tick)
}

onMounted(startLoop)
watch(() => props.enabled, (val) => (val ? startLoop() : stopLoop()))
onBeforeUnmount(() => {
  stopLoop()
  resizeObserver?.disconnect()
})
</script>

<template>
  <canvas v-show="enabled" ref="canvasRef" class="c-season-canvas" aria-hidden="true" />
</template>

<style scoped>
.c-season-canvas {
  position: fixed;
  inset: 0;
  width: 100%;
  height: 100%;
  pointer-events: none;
  z-index: 1;
}
</style>
