import { useEffect, useRef, useState } from 'react'

export type ToastTone = 'success' | 'error' | 'info'

export type ToastItem = {
  id: string
  message: string
  tone: ToastTone
  durationMs: number
  dedupeKey?: string
}

/**
 * Calculates toast visibility duration proportionally from sentence length,
 * bounded strictly between 3 seconds (minimum) and 10 seconds (maximum).
 */
export function getToastDurationMs(message: string): number {
  const len = message.trim().length
  if (len === 0) return 3000
  const computed = 3000 + Math.max(0, len - 25) * 55
  return Math.min(10000, Math.max(3000, computed))
}

function GlassToastCard({ toast, onDismiss }: { toast: ToastItem; onDismiss: (id: string) => void }) {
  const [paused, setPaused] = useState(false)
  const remainingRef = useRef(toast.durationMs)
  const startedAtRef = useRef(Date.now())

  useEffect(() => {
    if (paused) return
    startedAtRef.current = Date.now()
    const timer = window.setTimeout(() => {
      onDismiss(toast.id)
    }, remainingRef.current)
    return () => {
      window.clearTimeout(timer)
      const elapsed = Date.now() - startedAtRef.current
      remainingRef.current = Math.max(250, remainingRef.current - elapsed)
    }
  }, [paused, toast.id, onDismiss])

  const icon = toast.tone === 'error' ? '!' : toast.tone === 'success' ? '✓' : 'i'

  return (
    <div
      className={`glass-toast is-${toast.tone}`}
      role={toast.tone === 'error' ? 'alert' : 'status'}
      onMouseEnter={() => setPaused(true)}
      onMouseLeave={() => setPaused(false)}
    >
      <span className="glass-toast-icon" aria-hidden="true">{icon}</span>
      <p className="glass-toast-body">{toast.message}</p>
      <button
        type="button"
        className="glass-toast-close"
        onClick={() => onDismiss(toast.id)}
        aria-label="Dismiss notification"
      >
        ×
      </button>
      <span
        className="glass-toast-progress"
        style={{
          animationDuration: `${toast.durationMs}ms`,
          animationPlayState: paused ? 'paused' : 'running',
        }}
      />
    </div>
  )
}

export function GlassToastViewport({
  toasts,
  onDismiss,
}: {
  toasts: ToastItem[]
  onDismiss: (id: string) => void
}) {
  if (toasts.length === 0) return null
  return (
    <div className="glass-toast-viewport" aria-live="polite" aria-label="Notifications">
      {toasts.map((toast) => (
        <GlassToastCard key={toast.id} toast={toast} onDismiss={onDismiss} />
      ))}
    </div>
  )
}
