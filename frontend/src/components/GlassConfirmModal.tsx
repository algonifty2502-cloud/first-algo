import { useEffect } from 'react'
import { createPortal } from 'react-dom'

export type GlassConfirmOptions = {
  eyebrow: string
  title: string
  message: string
  confirmLabel: string
  cancelLabel?: string
  tone?: 'danger' | 'warning' | 'info'
  onConfirm: () => void
}

type GlassConfirmModalProps = {
  dialog: GlassConfirmOptions | null
  busy?: boolean
  onClose: () => void
}

export function GlassConfirmModal({ dialog, busy = false, onClose }: GlassConfirmModalProps) {
  useEffect(() => {
    if (!dialog) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busy) {
        onClose()
      }
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [dialog, busy, onClose])

  if (!dialog) return null

  const tone = dialog.tone ?? 'danger'

  return createPortal(
    <div
      className="glass-modal-backdrop"
      role="presentation"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) {
          onClose()
        }
      }}
    >
      <div
        className={`glass-modal-card tone-${tone}`}
        role="alertdialog"
        aria-modal="true"
        aria-labelledby="glass-modal-title"
        aria-describedby="glass-modal-desc"
      >
        <div className="glass-modal-head">
          <div className="glass-modal-title-group">
            <span className={`glass-modal-icon tone-${tone}`} aria-hidden="true">
              {tone === 'danger' ? '!' : tone === 'warning' ? '↺' : 'i'}
            </span>
            <span className="glass-modal-eyebrow">{dialog.eyebrow}</span>
          </div>
          <button
            type="button"
            className="glass-modal-close"
            aria-label="Close confirmation dialog"
            disabled={busy}
            onClick={onClose}
          >
            ×
          </button>
        </div>

        <h3 id="glass-modal-title" className="glass-modal-title">
          {dialog.title}
        </h3>
        <p id="glass-modal-desc" className="glass-modal-message">
          {dialog.message}
        </p>

        <div className="glass-modal-actions">
          <button
            type="button"
            className="secondary-button"
            disabled={busy}
            onClick={onClose}
          >
            {dialog.cancelLabel ?? 'Cancel'}
          </button>
          <button
            type="button"
            className={tone === 'danger' ? 'danger-button' : 'primary-button'}
            disabled={busy}
            onClick={() => {
              const fn = dialog.onConfirm
              onClose()
              fn()
            }}
          >
            {dialog.confirmLabel}
          </button>
        </div>
      </div>
    </div>,
    document.body,
  )
}
