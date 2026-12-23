/**
 * Support for older browsers (iPhone iOS 11-14, Chrome 61-84, old Samsung Internet).
 * The build turns newer JavaScript syntax into ES2015; this file adds the few missing functions and
 * the spacing (`gap`) that those browsers do not apply to flex rows. Current browsers skip all of it.
 */

if (!String.prototype.replaceAll) {
  Object.defineProperty(String.prototype, 'replaceAll', {
    configurable: true,
    writable: true,
    value(this: string, find: string | RegExp, to: string | ((s: string, ...args: unknown[]) => string)): string {
      if (find instanceof RegExp) return this.replace(find, to as string)
      const pattern = new RegExp(String(find).replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'g')
      return this.replace(pattern, typeof to === 'function' ? to : () => to)
    },
  })
}

if (!Promise.allSettled) {
  Promise.allSettled = ((items: Iterable<unknown>) =>
    Promise.all(
      Array.from(items, (item) =>
        Promise.resolve(item).then(
          (value) => ({ status: 'fulfilled', value }),
          (reason) => ({ status: 'rejected', reason }),
        ),
      ),
    )) as typeof Promise.allSettled
}

if (!Object.fromEntries) {
  Object.fromEntries = ((entries: Iterable<readonly [PropertyKey, unknown]>) => {
    const out: Record<PropertyKey, unknown> = {}
    Array.from(entries).forEach(([key, value]) => { out[key] = value })
    return out
  }) as typeof Object.fromEntries
}

if (typeof window.AbortController === 'undefined') {
  // Without it a slow request only stops by itself; nothing else depends on the abort.
  class NoAbort {
    signal = undefined
    abort() { /* not supported */ }
  }
  ;(window as unknown as { AbortController: unknown }).AbortController = NoAbort
}

function flexGapWorks(): boolean {
  const box = document.createElement('div')
  box.style.cssText = 'display:flex;flex-direction:column;row-gap:1px;position:absolute;visibility:hidden'
  box.appendChild(document.createElement('div'))
  box.appendChild(document.createElement('div'))
  document.body.appendChild(box)
  const works = box.scrollHeight === 1
  document.body.removeChild(box)
  return works
}

/** Give the children of every flex box with a `gap` the same distance through margins. */
function addFlexGaps(root: HTMLElement): void {
  const boxes = root.querySelectorAll<HTMLElement>('*')
  for (let i = 0; i < boxes.length; i += 1) {
    const box = boxes[i]
    if (box.children.length < 2) continue
    const style = window.getComputedStyle(box)
    if (style.display !== 'flex' && style.display !== 'inline-flex') continue
    const read = (name: string) => parseFloat(style.getPropertyValue(name) || style.getPropertyValue(`grid-${name}`)) || 0
    const row = read('row-gap')
    const column = read('column-gap')
    if (!row && !column) continue
    const vertical = style.flexDirection.indexOf('column') === 0
    const wraps = style.flexWrap !== 'nowrap'
    let first = true
    for (let k = 0; k < box.children.length; k += 1) {
      const child = box.children[k] as HTMLElement
      if (!child.style) continue
      const own = window.getComputedStyle(child)
      if (own.position === 'absolute' || own.position === 'fixed' || own.display === 'none') continue
      if (vertical) {
        if (!first && !child.style.marginTop && !(parseFloat(own.marginTop) > 0)) child.style.marginTop = `${row}px`
      } else {
        // A margin the element already has (e.g. "auto", which pushes it to the right) stays.
        if (!first && !child.style.marginLeft && !(parseFloat(own.marginLeft) > 0)) child.style.marginLeft = `${column}px`
        if (wraps && row && !child.style.marginBottom) child.style.marginBottom = `${Math.min(row, 6)}px`
      }
      first = false
    }
  }
}

export function startCompat(root: HTMLElement): void {
  if (flexGapWorks()) return
  document.documentElement.classList.add('no-flex-gap')
  let queued = false
  const run = () => {
    if (queued) return
    queued = true
    window.requestAnimationFrame(() => {
      queued = false
      addFlexGaps(root)
    })
  }
  new MutationObserver(run).observe(root, { childList: true, subtree: true })
  window.addEventListener('resize', run)
  run()
}
