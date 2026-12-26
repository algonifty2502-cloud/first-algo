import { FormEvent, useState } from 'react'

type StrategyLockProps = {
  /** Sends the PIN to the server; rejects with the reason when it is not accepted. */
  onUnlock: (pin: string) => Promise<void>
}

/** Shown instead of the Strategy page until the owner's PIN is entered. The server checks it. */
export function StrategyLock({ onUnlock }: StrategyLockProps) {
  const [pin, setPin] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (!pin.trim() || busy) return
    setBusy(true)
    setError('')
    try {
      await onUnlock(pin)
    } catch (reason) {
      setPin('')
      setError(reason instanceof Error ? reason.message : 'The PIN could not be checked. Try again.')
      setBusy(false)
    }
  }

  return (
    <section className="panel full-panel strategy-lock">
      <form onSubmit={submit}>
        <svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 10.5h12v9H6zM8.5 10.5V8a3.5 3.5 0 0 1 7 0v2.5M12 14v2.5" /></svg>
        <h2>Strategy is locked</h2>
        <p>Enter the PIN to see it. The algo keeps working while this page is locked.</p>
        <label className="field">
          <span>PIN</span>
          <input
            type="password"
            value={pin}
            onChange={(e) => setPin(e.target.value)}
            autoComplete="off"
            maxLength={64}
            autoFocus
            aria-invalid={!!error}
            aria-describedby={error ? 'strategy-lock-error' : undefined}
          />
        </label>
        {error && <p id="strategy-lock-error" role="alert" className="strategy-lock-error">{error}</p>}
        <button className="primary-button" disabled={busy || !pin.trim()}>{busy ? 'Checking…' : 'Unlock'}</button>
      </form>
    </section>
  )
}
