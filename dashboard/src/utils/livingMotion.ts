import { getCurrentScope, onBeforeUnmount, onScopeDispose, readonly, ref, watch, type Ref, type WatchSource } from 'vue'

// Shared by both entrypoints. No page-wide observers or idle frame loops.
const reduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches
const cleanups = new WeakMap<HTMLElement, () => void>()
export const slide = {
  mounted(el: HTMLElement, binding?: { value?: unknown; modifiers?: Record<string, boolean> }) {
    el.style.position = 'relative'
    let frame = 0
    let readyFrame1 = 0
    let readyFrame2 = 0
    const prefersRail = () =>
      binding?.value === 'rail' ||
      Boolean(binding?.modifiers?.rail) ||
      el.matches('.rk-nav,.config-workspace__nav,.settings-nav')
    const sync = () => {
      frame = 0
      const active = el.querySelector<HTMLElement>(
        ':scope > .is-active, :scope > .active, :scope > [class*="--active"]',
      )
      if (!active || !active.offsetWidth) {
        cancelAnimationFrame(readyFrame1)
        cancelAnimationFrame(readyFrame2)
        readyFrame1 = 0
        readyFrame2 = 0
        el.removeAttribute('data-slide')
        el.removeAttribute('data-slide-ready')
        return
      }
      const width = active.offsetWidth, height = active.offsetHeight
      const isRowWrap = getComputedStyle(el).flexDirection === 'row'
      const rail = prefersRail() && !isRowWrap
      const x = active.offsetLeft, y = active.offsetTop
      el.style.setProperty('--slide-x', x + 'px')
      el.style.setProperty('--slide-y', (y + (rail ? 6 : 0)) + 'px')
      el.style.setProperty('--slide-w', (rail ? 3 : width) + 'px')
      el.style.setProperty('--slide-h', (height - (rail ? 12 : 0)) + 'px')
      el.dataset.slide = rail ? 'rail' : 'pill'
      if (!el.dataset.slideReady && !readyFrame1 && !readyFrame2) {
        readyFrame1 = requestAnimationFrame(() => {
          readyFrame1 = 0
          readyFrame2 = requestAnimationFrame(() => {
            readyFrame2 = 0
            if (el.dataset.slide) el.dataset.slideReady = '1'
          })
        })
      }
    }
    const queue = () => { if (!frame) frame = requestAnimationFrame(sync) }
    const sizes = new ResizeObserver(queue)
    const observe = () => {
      sizes.disconnect()
      sizes.observe(el)
      Array.from(el.children).forEach(node => sizes.observe(node))
      sync()
    }
    const classes = new MutationObserver(records => {
      if (records.some(r => r.type === 'childList' && r.target === el)) observe()
      else if (records.some(r => r.type === 'attributes' && r.target.parentNode === el)) queue()
    })
    classes.observe(el, { attributes: true, attributeFilter: ['class'], childList: true, subtree: true })
    observe()
    cleanups.set(el, () => {
      sizes.disconnect()
      classes.disconnect()
      cancelAnimationFrame(frame)
      cancelAnimationFrame(readyFrame1)
      cancelAnimationFrame(readyFrame2)
    })
  },
  unmounted(el: HTMLElement) { cleanups.get(el)?.(); cleanups.delete(el) }
}

export function useDelayedLoading(
  source: WatchSource<boolean>,
  delayMs = 200,
): Readonly<Ref<boolean>> {
  const visible = ref(false)
  let timer: ReturnType<typeof setTimeout> | null = null

  const clear = () => {
    if (timer !== null) {
      clearTimeout(timer)
      timer = null
    }
  }

  watch(
    source,
    (active) => {
      clear()
      if (!active) {
        visible.value = false
        return
      }
      timer = setTimeout(() => {
        timer = null
        visible.value = true
      }, delayMs)
    },
    { immediate: true },
  )

  if (getCurrentScope()) {
    onScopeDispose(() => {
      clear()
      visible.value = false
    })
  }

  return readonly(visible)
}

const frames = new WeakMap<HTMLElement, number>()
export const count = {
  updated(el: HTMLElement, binding: {value: unknown; oldValue: unknown}) {
    const target = String(binding.value ?? '')
    if (target === String(binding.oldValue)) return
    cancelAnimationFrame(frames.get(el) || 0)
    const pattern = /^([\d,]+(?:\.\d+)?)(%|\s*[KMGTP]i?B)?$/i
    const prev = pattern.exec(String(binding.oldValue)), next = pattern.exec(target)
    el.textContent = target
    if (reduced() || !prev || !next || prev[2] !== next[2]) return
    const a = Number(prev[1].replace(/,/g, '')), b = Number(next[1].replace(/,/g, ''))
    if (!Number.isFinite(a+b) || a === b) return
    const digits = next[1].split('.')[1]?.length || 0
    if (digits > 100) return
    // Reuse one formatter across the entire roll, including the first paint.
    const grouped = next[1].includes(',') ? new Intl.NumberFormat('en-US', {
      minimumFractionDigits: digits, maximumFractionDigits: digits,
    }) : null
    const format = (value: number) => (grouped ? grouped.format(value) : value.toFixed(digits)) + (next[2] || '')
    el.textContent = format(a)
    const start = performance.now()
    const draw = (time: number) => {
      const t = Math.min(1, Math.max(0,(time-start)/220))
      if (t >= 1 || reduced()) { el.textContent = target; frames.delete(el); return }
      el.textContent = format(a + (b - a) * (1 - (1 - t) ** 3))
      frames.set(el, requestAnimationFrame(draw))
    }
    frames.set(el, requestAnimationFrame(draw))
  },
  unmounted(el: HTMLElement) { cancelAnimationFrame(frames.get(el) || 0); frames.delete(el) }
}

let themeFrame = 0
export function changeTheme(apply: () => void) {
  const root = document.documentElement
  if (reduced() || !document.getElementById('app')?.childElementCount) { apply(); return }
  let inSubframe = false
  try {
    inSubframe = window.self !== window.top
  } catch {
    inSubframe = true
  }
  const doc = document as Document & { startViewTransition?: (cb: () => void) => {ready: Promise<void>} }
  if (!inSubframe && doc.startViewTransition) {
    doc.startViewTransition(apply).ready.catch(() => {})
    return
  }
  root.classList.add('theme-switching')
  apply()
  void root.offsetHeight
  cancelAnimationFrame(themeFrame)
  themeFrame = requestAnimationFrame(() => {
    root.classList.remove('theme-switching')
    themeFrame = 0
  })
}

export function useReceipt(duration = 1200) {
  const done = ref('')
  let timer = 0
  let active = true
  const reset = () => { clearTimeout(timer); done.value = '' }
  onBeforeUnmount(() => { active = false; reset() })
  function confirm(key = 'ok') {
    if (!active) return
    reset()
    done.value = key
    timer = window.setTimeout(reset, duration)
  }
  return { done, confirm, reset }
}

export function useCopyFeedback() {
  const { done, confirm, reset } = useReceipt(1400)
  let sequence = 0
  async function copy(value: string, key = value) {
    const id = ++sequence
    reset()
    try {
      await navigator.clipboard.writeText(value)
      if (id === sequence) confirm(key)
      return true
    } catch {
      if (id === sequence) confirm('error:' + key)
      return false
    }
  }
  return { copied: done, copy }
}
