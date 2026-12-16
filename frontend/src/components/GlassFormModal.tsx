import { ReactNode, useEffect } from 'react'
import { createPortal } from 'react-dom'

type GlassFormModalProps = {
  open: boolean
  eyebrow: string
  title: string
  busy?: boolean
  onClose: () => void
  children: ReactNode
  /** Extra class on the card, e.g. to make it wider. */
  className?: string
}

/** Centered pop-up for short forms (e.g. broker sign-in), drawn over the page instead of inside a card. */
export function GlassFormModal({ open, eyebrow, title, busy = false, onClose, children, className = '' }: GlassFormModalProps) {
  useEffect(() => {
    if (!open) return
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && !busy) onClose()
    }
    document.addEventListener('keydown', onKeyDown)
    return () => document.removeEventListener('keydown', onKeyDown)
  }, [open, busy, onClose])

  if (!open) return null

  return createPortal(
    <div
      className="glass-modal-backdrop"
      role="presentation"
      onMouseDown={(e) => {
        if (e.target === e.currentTarget && !busy) onClose()
      }}
    >
      <div className={`glass-modal-card tone-info glass-form-modal ${className}`.trim()} role="dialog" aria-modal="true" aria-labelledby="glass-form-modal-title">
        <div className="glass-modal-head">
          <div className="glass-modal-title-group">
            <span className="glass-modal-icon tone-info" aria-hidden="true">i</span>
            <span className="glass-modal-eyebrow">{eyebrow}</span>
          </div>
          <button type="button" className="glass-modal-close" aria-label="Close" disabled={busy} onClick={onClose}>
            ×
          </button>
        </div>
        <h3 id="glass-form-modal-title" className="glass-modal-title">
          {title}
        </h3>
        {children}
      </div>
    </div>,
    document.body,
  )
}
