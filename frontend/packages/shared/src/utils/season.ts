/**
 * 四季当季氛围主题元信息模块（按系统月份自动同步）。
 *
 * 所属模块：Phase 4 共享包（@travel-kb/shared）
 * 核心职责：
 *   - 根据当前月份自动判定春（3-5 月）/夏（6-8 月）/秋（9-11 月）/冬（12-2 月），
 *     输出统一的中文当季标题、副标题、推荐提问与粒子配色配置，供 C 端代码渲染的
 *     单层轻量粒子特效与 B 端顶栏/侧边栏当季徽章共享。
 * 核心对外导出：
 *   - `SeasonKey`、`SeasonThemeInfo`、`getCurrentSeasonInfo`
 */

export type SeasonKey = 'spring' | 'summer' | 'autumn' | 'winter'

export interface SeasonThemeInfo {
  key: SeasonKey
  month: number
  emoji: string
  name: string
  badgeText: string
  bannerTitle: string
  bannerSubtitle: string
  recommendQuery: string
  particleColors: string[]
  particleKind: 'petal' | 'sparkle' | 'leaf' | 'snow'
}

/**
 * 按系统当前时间计算当季氛围主题配置。
 */
export function getCurrentSeasonInfo(now: Date = new Date()): SeasonThemeInfo {
  const month = now.getMonth() + 1
  if (month >= 3 && month <= 5) {
    return {
      key: 'spring',
      month,
      emoji: '🌸',
      name: '春意盎然',
      badgeText: `🌸 ${month}月 · 春意盎然`,
      bannerTitle: `🌸 ${month}月当季 · 春意盎然`,
      bannerSubtitle: '踏青赏花、古镇漫游与春日美食攻略',
      recommendQuery: '春季有哪些适合踏青赏花的旅游线路和景点推荐？',
      particleColors: ['#f9a8d4', '#fbcfe8', '#86efac', '#fda4af'],
      particleKind: 'petal',
    }
  }
  if (month >= 6 && month <= 8) {
    return {
      key: 'summer',
      month,
      emoji: '☀️',
      name: '明媚天空',
      badgeText: `☀️ ${month}月 · 明媚天空`,
      bannerTitle: `☀️ ${month}月当季 · 明媚天空`,
      bannerSubtitle: '避暑山林、海滨亲水与清凉夜游指南',
      recommendQuery: '夏天有哪些气候凉爽的避暑旅游目的地和酒店推荐？',
      particleColors: ['#7dd3fc', '#bae6fd', '#fde047', '#38bdf8'],
      particleKind: 'sparkle',
    }
  }
  if (month >= 9 && month <= 11) {
    return {
      key: 'autumn',
      month,
      emoji: '🍁',
      name: '秋风枫叶',
      badgeText: `🍁 ${month}月 · 秋风枫叶`,
      bannerTitle: `🍁 ${month}月当季 · 秋风枫叶`,
      bannerSubtitle: '彩林红叶、金秋摄影与丰收特色美食',
      recommendQuery: '秋季赏红叶彩林最推荐哪些景区和经典线路？',
      particleColors: ['#fb923c', '#f59e0b', '#ef4444', '#fcd34d'],
      particleKind: 'leaf',
    }
  }
  return {
    key: 'winter',
    month,
    emoji: '❄️',
    name: '白雪皑皑',
    badgeText: `❄️ ${month}月 · 白雪皑皑`,
    bannerTitle: `❄️ ${month}月当季 · 白雪皑皑`,
    bannerSubtitle: '雪山观景、温泉度假与暖冬美食指南',
    recommendQuery: '冬季看雪山、泡温泉有哪些值得去的旅游景点和特色美食？',
    particleColors: ['#ffffff', '#e0f2fe', '#bae6fd', '#cbd5e1'],
    particleKind: 'snow',
  }
}
