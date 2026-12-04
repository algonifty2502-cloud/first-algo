import { CSSProperties, KeyboardEvent, useCallback, useEffect, useId, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

export type GlassSelectOption = {
  value: string | number
  label: string
  badge?: string
}

type GlassSelectProps = {
  value: string | number
  onChange: (value: string) => void
  options: GlassSelectOption[]
  ariaLabel?: string
  placeholder?: string
  disabled?: boolean
  size?: 'sm' | 'md' | 'lg'
  className?: string
  triggerStyle?: CSSProperties
  minMenuWidth?: number
}

type MenuPosition = {
  top: number
  left: number
  width: number
  maxHeight: number
  placement: 'bottom' | 'top'
}

export function GlassSelect({
  value,
  onChange,
  options,
  ariaLabel,
  placeholder = 'Select…',
  disabled = false,
  size = 'lg',
  className = '',
  triggerStyle,
  minMenuWidth,
}: GlassSelectProps) {
  const [open, setOpen] = useState(false)
  const [highlightedIndex, setHighlightedIndex] = useState(-1)
  const [position, setPosition] = useState<MenuPosition | null>(null)

  const triggerRef = useRef<HTMLButtonElement>(null)
  const menuRef = useRef<HTMLDivElement>(null)
  const optionRefs = useRef<Array<HTMLButtonElement | null>>([])
  const listboxId = useId()

  const stringValue = String(value ?? '')
  const selectedIndex = useMemo(
    () => options.findIndex((opt) => String(opt.value) === stringValue),
    [options, stringValue],
  )
  const selectedOption = selectedIndex >= 0 ? options[selectedIndex] : null

  const updatePosition = useCallback(() => {
    const trigger = triggerRef.current
    if (!trigger) return
    const rect = trigger.getBoundingClientRect()
    const viewportW = window.innerWidth
    const viewportH = window.innerHeight
    const gap = 6
    const margin = 12
    const desiredMax = 280
    const spaceBelow = viewportH - rect.bottom - gap - margin
    const spaceAbove = rect.top - gap - margin

    const placement: 'bottom' | 'top' = spaceBelow < 180 && spaceAbove > spaceBelow ? 'top' : 'bottom'
    const availableSpace = placement === 'bottom' ? spaceBelow : spaceAbove
    const maxHeight = Math.max(120, Math.min(desiredMax, availableSpace))

    const width = Math.min(Math.max(rect.width, minMenuWidth ?? rect.width), viewportW - margin * 2)
    const left = Math.max(margin, Math.min(rect.left, viewportW - width - margin))
    const top = placement === 'bottom' ? rect.bottom + gap : Math.max(margin, rect.top - gap)

    setPosition({ top, left, width, maxHeight, placement })
  }, [minMenuWidth])

  useEffect(() => {
    if (!open) return
    updatePosition()
    setHighlightedIndex(selectedIndex >= 0 ? selectedIndex : 0)

    const onDocMouseDown = (event: MouseEvent) => {
      const target = event.target as Node | null
      if (triggerRef.current?.contains(target) || menuRef.current?.contains(target)) {
        return
      }
      setOpen(false)
    }

    const onWindowReposition = () => updatePosition()

    document.addEventListener('mousedown', onDocMouseDown)
    window.addEventListener('resize', onWindowReposition)
    window.addEventListener('scroll', onWindowReposition, true)
    return () => {
      document.removeEventListener('mousedown', onDocMouseDown)
      window.removeEventListener('resize', onWindowReposition)
      window.removeEventListener('scroll', onWindowReposition, true)
    }
  }, [open, selectedIndex, updatePosition])

  useEffect(() => {
    if (!open || highlightedIndex < 0) return
    const targetEl = optionRefs.current[highlightedIndex]
    targetEl?.scrollIntoView({ block: 'nearest' })
  }, [open, highlightedIndex])

  const handleSelect = (opt: GlassSelectOption) => {
    onChange(String(opt.value))
    setOpen(false)
    triggerRef.current?.focus()
  }

  const handleKeyDown = (event: KeyboardEvent<HTMLButtonElement>) => {
    if (disabled) return

    if (event.key === 'Escape') {
      if (open) {
        event.preventDefault()
        setOpen(false)
      }
      return
    }

    if (event.key === 'ArrowDown') {
      event.preventDefault()
      if (!open) {
        setOpen(true)
        return
      }
      setHighlightedIndex((prev) => (options.length ? (prev + 1) % options.length : -1))
      return
    }

    if (event.key === 'ArrowUp') {
      event.preventDefault()
      if (!open) {
        setOpen(true)
        return
      }
      setHighlightedIndex((prev) => (options.length ? (prev - 1 + options.length) % options.length : -1))
      return
    }

    if (event.key === 'Enter' || event.key === ' ') {
      if (open && highlightedIndex >= 0 && options[highlightedIndex]) {
        event.preventDefault()
        handleSelect(options[highlightedIndex])
      }
    }
  }

  return (
    <>
      <button
        ref={triggerRef}
        type="button"
        role="combobox"
        aria-expanded={open}
        aria-haspopup="listbox"
        aria-controls={open ? listboxId : undefined}
        aria-label={ariaLabel}
        disabled={disabled}
        className={`glass-dropdown-trigger glass-dropdown-${size} ${open ? 'is-open' : ''} ${disabled ? 'is-disabled' : ''} ${className}`.trim()}
        style={triggerStyle}
        onClick={() => {
          if (!disabled) setOpen((prev) => !prev)
        }}
        onKeyDown={handleKeyDown}
      >
        <span className="glass-dropdown-value">
          {selectedOption ? selectedOption.label : placeholder}
        </span>
        <svg
          className={`glass-dropdown-chevron ${open ? 'is-open' : ''}`}
          width="14"
          height="14"
          viewBox="0 0 16 16"
          fill="none"
          aria-hidden="true"
        >
          <path
            d="M4 6L8 10L12 6"
            stroke="currentColor"
            strokeWidth="1.65"
            strokeLinecap="round"
            strokeLinejoin="round"
          />
        </svg>
      </button>

      {open &&
        position &&
        createPortal(
          <div
            ref={menuRef}
            id={listboxId}
            role="listbox"
            aria-label={ariaLabel}
            className={`glass-dropdown-menu placement-${position.placement}`}
            style={{
              position: 'fixed',
              top: position.top,
              left: position.left,
              width: position.width,
              maxHeight: position.maxHeight,
              transform: position.placement === 'top' ? 'translateY(-100%)' : undefined,
            }}
          >
            {options.length > 0 ? (
              options.map((opt, idx) => {
                const isSelected = String(opt.value) === stringValue
                const isHighlighted = idx === highlightedIndex
                return (
                  <button
                    key={String(opt.value)}
                    ref={(el) => {
                      optionRefs.current[idx] = el
                    }}
                    type="button"
                    role="option"
                    aria-selected={isSelected}
                    className={`glass-dropdown-option ${isSelected ? 'is-selected' : ''} ${isHighlighted ? 'is-highlighted' : ''}`.trim()}
                    onMouseEnter={() => setHighlightedIndex(idx)}
                    onClick={() => handleSelect(opt)}
                  >
                    <span className="glass-dropdown-option-label">{opt.label}</span>
                    <span className="glass-dropdown-option-right">
                      {opt.badge && <span className="glass-dropdown-badge">{opt.badge}</span>}
                      {isSelected && (
                        <svg width="13" height="13" viewBox="0 0 16 16" fill="none" aria-hidden="true">
                          <path
                            d="M3.5 8.5L6.5 11.5L12.5 4.5"
                            stroke="currentColor"
                            strokeWidth="1.8"
                            strokeLinecap="round"
                            strokeLinejoin="round"
                          />
                        </svg>
                      )}
                    </span>
                  </button>
                )
              })
            ) : (
              <div className="glass-dropdown-empty">No options available</div>
            )}
          </div>,
          document.body,
        )}
    </>
  )
}
