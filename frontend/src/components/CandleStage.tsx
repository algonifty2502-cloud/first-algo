import { useState } from 'react'

/**
 * The live 3-candle setup of one leg, drawn from the strategy's own candles and levels.
 * Only real numbers get a price: candles that have not formed yet are dashed outlines without one.
 */

type Candle = { open: string; high: string; low: string; close: string; timestamp?: string }

export type StageSetup = {
  state: string
  status_message: string
  candle_1: Candle | null
  candle_2: Candle | null
  candle_3?: { current_live_price: string | null }
  position?: { live_option_premium: string | null; actual_entry_avg_fill?: string | null }
  levels?: { c2_high_trigger: string | null; c2_low_sl: string | null; target_level?: string | null }
}

type Side = 'CE' | 'PE'
type LevelKind = 'target' | 'trigger' | 'entry' | 'stop' | 'live' | 'ref'
type Level = { kind: LevelKind; label: string; price: number; top: number; labelTop: number }

const PLOT_HEIGHT = 232
const LABEL_GAP = 21
const POSITION_STATES = ['POSITION_OPEN', 'STOP_LOSS_TRIGGERED', 'TARGET_TRIGGERED', 'OTHER_EXIT', 'EXIT_ORDER_PENDING']
const OVER_STATES = ['INVALIDATED', 'EXPIRED', 'POSITION_CLOSED']

const num = (value: string | null | undefined): number | null => {
  const n = value == null || value === '' ? NaN : Number(value)
  return isNaN(n) || n <= 0 ? null : n
}
const price = (n: number) => `₹${n.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const clock = (iso?: string) => (iso ? new Date(iso).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit', timeZone: 'Asia/Kolkata' }) : '')

function progress(setup?: StageSetup): number {
  if (!setup || OVER_STATES.indexOf(setup.state) >= 0) return 0
  if (POSITION_STATES.indexOf(setup.state) >= 0) return 4
  if (setup.state === 'ENTRY_TRIGGERED' || setup.state === 'ORDER_PENDING') return 3
  return setup.candle_2 ? 2 : setup.candle_1 ? 1 : 0
}

/** Move labels apart so that two close prices never print over each other. */
function spreadLabels(levels: Level[]): Level[] {
  const sorted = levels.slice().sort((a, b) => a.top - b.top)
  sorted.forEach((level, i) => {
    level.labelTop = i ? Math.max(level.top, sorted[i - 1].labelTop + LABEL_GAP) : Math.max(level.top, 10)
  })
  let floor = PLOT_HEIGHT - 10
  for (let i = sorted.length - 1; i >= 0; i -= 1) {
    sorted[i].labelTop = Math.min(sorted[i].labelTop, floor)
    floor = sorted[i].labelTop - LABEL_GAP
  }
  return sorted
}

function DrawnCandle({ name, candle, y }: { name: string; candle: Candle; y: (p: number) => number }) {
  const [o, h, l, c] = [candle.open, candle.high, candle.low, candle.close].map(Number)
  const up = c >= o
  const top = y(h)
  const bodyTop = y(Math.max(o, c)) - top
  const bodyHeight = Math.max(3, Math.abs(y(o) - y(c)))
  return (
    <div className={`stage-candle ${up ? 'is-up' : 'is-down'}`} style={{ top, height: Math.max(4, y(l) - top) }} tabIndex={0}
      aria-label={`${name}: open ${price(o)}, high ${price(h)}, low ${price(l)}, close ${price(c)}`}>
      <i className="stage-wick" />
      <i className="stage-body" style={{ top: bodyTop, height: bodyHeight }} />
      <span className="stage-tip" role="tooltip">
        <b>{name}{clock(candle.timestamp) ? ` · ${clock(candle.timestamp)}` : ''}</b>
        <span>Open {price(o)}</span><span>High {price(h)}</span><span>Low {price(l)}</span><span>Close {price(c)}</span>
      </span>
    </div>
  )
}

/** Outline of a candle that is still to come: a shape to expect, not data. */
function GhostCandle({ kind }: { kind: 1 | 2 | 3 }) {
  const shape = { 1: [16, 128, 26, 68], 2: [72, 128, 30, 62], 3: [30, 96, 22, 50] }[kind]
  return (
    <div className="stage-candle is-ghost" style={{ top: shape[0], height: shape[1] }} aria-hidden="true">
      <i className="stage-wick" />
      <i className="stage-body" style={{ top: shape[2], height: shape[3] }} />
    </div>
  )
}

export function CandleStage({ ce, pe, ceName, peName, legsOn, onOpen }: {
  ce?: StageSetup
  pe?: StageSetup
  ceName: string
  peName: string
  legsOn: Record<Side, boolean>
  onOpen?: () => void
}) {
  const [picked, setPicked] = useState<Side | null>(null)
  const furthest: Side = legsOn.PE && (!legsOn.CE || progress(pe) > progress(ce)) ? 'PE' : 'CE'
  const side = picked ?? furthest
  const setup = side === 'CE' ? ce : pe
  const step = progress(setup)
  const inPosition = step === 4
  const c1 = setup?.candle_1 ?? null
  const c2 = setup?.candle_2 ?? null
  const live = num(setup?.candle_3?.current_live_price) ?? num(setup?.position?.live_option_premium)

  const raw: { kind: LevelKind; label: string; price: number | null }[] = c2
    ? [
        { kind: 'target', label: 'Target', price: num(setup?.levels?.target_level) },
        inPosition
          ? { kind: 'entry', label: 'Bought', price: num(setup?.position?.actual_entry_avg_fill) }
          : { kind: 'trigger', label: 'Buy above', price: num(setup?.levels?.c2_high_trigger) },
        { kind: 'stop', label: 'Stop loss', price: num(setup?.levels?.c2_low_sl) },
      ]
    : c1
      ? [
          { kind: 'ref', label: 'C1 high', price: num(c1.high) },
          { kind: 'ref', label: 'C1 low', price: num(c1.low) },
        ]
      : []
  const drawn = Boolean(c1)
  if (drawn) raw.push({ kind: 'live', label: 'Now', price: live })

  const prices: number[] = []
  ;[c1, c2].forEach((c) => { if (c) prices.push(Number(c.high), Number(c.low)) })
  raw.forEach((r) => { if (r.price != null) prices.push(r.price) })
  const max = prices.length ? Math.max(...prices) : 1
  const min = prices.length ? Math.min(...prices) : 0
  const pad = (max - min || max * 0.02 || 1) * 0.08
  const y = (p: number) => ((max + pad - p) / (max - min + pad * 2)) * PLOT_HEIGHT
  const levels = spreadLabels(
    raw.filter((r) => r.price != null).map((r) => ({ kind: r.kind, label: r.label, price: r.price as number, top: y(r.price as number), labelTop: 0 })),
  )
  const liveLevel = levels.filter((l) => l.kind === 'live')[0]

  const over = setup ? OVER_STATES.indexOf(setup.state) >= 0 : false
  const steps = [
    { n: 1, title: 'Red candle', text: 'Sets the range' },
    { n: 2, title: 'Green reversal', text: 'Breaks the low, closes green' },
    { n: 3, title: inPosition ? 'Bought' : 'Breakout', text: inPosition ? 'Stop loss and target active' : 'Buys above the green high' },
  ]

  return (
    <section className={`candle-stage ${inPosition ? 'is-open' : ''}`} aria-label={`Live setup of NIFTY ${side}`}>
      <header className="stage-head">
        <div className="stage-title">
          <h2>Live setup</h2>
          <span>{side === 'CE' ? ceName : peName}</span>
        </div>
        <div className="stage-tabs" role="group" aria-label="Choose leg">
          {(['CE', 'PE'] as Side[]).map((s) => (
            <button key={s} type="button" aria-pressed={side === s} className={side === s ? `active leg-${s.toLowerCase()}` : ''} onClick={() => setPicked(s)}>
              {s}{!legsOn[s] && <small>off</small>}
            </button>
          ))}
        </div>
      </header>

      <div className="stage-plot" style={{ height: PLOT_HEIGHT }}>
        {levels.map((l) => <i key={`${l.kind}-${l.label}`} className={`stage-line is-${l.kind}`} style={{ top: l.top }} />)}
        <div className="stage-col">{c1 ? <DrawnCandle name="Candle 1" candle={c1} y={y} /> : <GhostCandle kind={1} />}</div>
        <div className="stage-col">
          {c2 ? <DrawnCandle name="Candle 2" candle={c2} y={y} /> : !drawn && <GhostCandle kind={2} />}
          {!c2 && liveLevel && <i className="stage-now" style={{ top: liveLevel.top }} />}
        </div>
        <div className="stage-col">
          {!drawn && <GhostCandle kind={3} />}
          {c2 && liveLevel && <i className="stage-now" style={{ top: liveLevel.top }} />}
        </div>
        <div className="stage-labels">
          {levels.map((l) => (
            <span key={`${l.kind}-${l.label}`} className={`stage-label is-${l.kind}`} style={{ top: l.labelTop }}>
              <em>{l.label}</em><b>{price(l.price)}</b>
            </span>
          ))}
          {!drawn && (
            <span className="stage-wait">{live != null ? <><em>Now</em><b>{price(live)}</b></> : <em>No live price yet</em>}</span>
          )}
        </div>
      </div>

      <ol className="stage-steps">
        {steps.map((s) => (
          <li key={s.n} className={step >= s.n || (s.n === 3 && inPosition) ? 'done' : !over && step === s.n - 1 ? 'current' : ''}>
            <b>{s.title}</b><span>{s.text}</span>
          </li>
        ))}
      </ol>

      <footer className="stage-foot">
        <p aria-live="polite">{legsOn[side] ? setup?.status_message ?? 'Waiting for the strategy status' : `NIFTY ${side} is switched off, so the algo skips it.`}</p>
        {onOpen && <button type="button" className="text-action" onClick={onOpen}>Strategy details</button>}
      </footer>
    </section>
  )
}
