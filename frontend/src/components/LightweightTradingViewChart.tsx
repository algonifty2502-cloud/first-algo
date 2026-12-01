import React, { useEffect, useRef, useState } from 'react'
import {
  createChart,
  IChartApi,
  ISeriesApi,
  IPriceLine,
  CandlestickSeries,
  HistogramSeries,
  ColorType,
  CrosshairMode,
  LineStyle,
  UTCTimestamp,
} from 'lightweight-charts'

export interface ChartCandle {
  timestamp: string | number
  open: number | string
  high: number | string
  low: number | string
  close: number | string
  volume?: number
  source?: string
}

export interface StrategyLevels {
  c1_high?: number | string | null
  c1_low?: number | string | null
  c2_high_trigger?: number | string | null
  c2_low_sl?: number | string | null
  target_level?: number | string | null
}

export interface StrategyStatusInfo {
  state?: string
  status_message?: string
}

export interface LiveTickInfo {
  ltp?: number | string | null
  best_bid?: number | string | null
  best_ask?: number | string | null
  volume?: number
  timestamp?: string | null
  is_stale?: boolean
}

export interface LightweightChartProps {
  chartId: string
  title: string
  subtitle?: string
  instrumentId: string
  candles: ChartCandle[]
  currentBar?: ChartCandle | null
  strategyLevels?: StrategyLevels
  strategyStatus?: StrategyStatusInfo
  liveTick?: LiveTickInfo
  connectionStatus: 'CONNECTING' | 'CONNECTED' | 'LIVE' | 'STALE' | 'DISCONNECTED' | 'ERROR'
  countdownSeconds?: number
  isLocked?: boolean
  height?: number
  isOption?: boolean
  onSelectOption?: () => void
}

function parseTimeToSec(t: string | number): UTCTimestamp {
  if (typeof t === 'number') {
    return (t > 1e11 ? Math.floor(t / 1000) : Math.floor(t)) as UTCTimestamp
  }
  const parsed = new Date(t).getTime()
  return (Math.floor(parsed / 1000)) as UTCTimestamp
}

function formatCountdown(sec?: number): string {
  if (sec === undefined || sec === null || isNaN(sec)) return '00:00'
  const m = Math.floor(sec / 60)
  const s = sec % 60
  return `${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`
}

export const LightweightTradingViewChart: React.FC<LightweightChartProps> = ({
  chartId,
  title,
  subtitle,
  instrumentId,
  candles,
  currentBar,
  strategyLevels,
  strategyStatus,
  liveTick,
  connectionStatus,
  countdownSeconds,
  isLocked = false,
  height = 380,
  isOption = false,
}) => {
  const containerRef = useRef<HTMLDivElement>(null)
  const chartRef = useRef<IChartApi | null>(null)
  const candleSeriesRef = useRef<ISeriesApi<'Candlestick'> | null>(null)
  const volumeSeriesRef = useRef<ISeriesApi<'Histogram'> | null>(null)
  const priceLinesRef = useRef<IPriceLine[]>([])

  const [hoveredOhlc, setHoveredOhlc] = useState<{
    open: number
    high: number
    low: number
    close: number
    volume?: number
    time: string
  } | null>(null)

  // Initialize TradingView Lightweight Chart
  useEffect(() => {
    if (!containerRef.current) return

    const container = containerRef.current
    const chart = createChart(container, {
      width: container.clientWidth || 600,
      height,
      layout: {
        background: { type: ColorType.Solid, color: '#0c121d' },
        textColor: '#8b9bb4',
        fontSize: 11,
        fontFamily: "'DM Mono', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif",
      },
      grid: {
        vertLines: { color: 'rgba(36, 48, 66, 0.45)', style: LineStyle.Dotted },
        horzLines: { color: 'rgba(36, 48, 66, 0.45)', style: LineStyle.Dotted },
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: {
          color: '#526685',
          width: 1,
          style: LineStyle.Dashed,
          labelBackgroundColor: '#1d2839',
        },
        horzLine: {
          color: '#526685',
          width: 1,
          style: LineStyle.Dashed,
          labelBackgroundColor: '#1d2839',
        },
      },
      rightPriceScale: {
        borderColor: '#1e293b',
        autoScale: true,
        scaleMargins: {
          top: 0.1,
          bottom: 0.22, // Reserve lower 22% for volume histogram
        },
      },
      timeScale: {
        borderColor: '#1e293b',
        timeVisible: true,
        secondsVisible: false,
        barSpacing: 8,
        minBarSpacing: 3,
        rightOffset: 6,
      },
      localization: {
        priceFormatter: (price: number) => {
          return isOption
            ? `₹${price.toFixed(2)}`
            : price > 1000
            ? price.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
            : price.toFixed(2)
        },
        timeFormatter: (timestamp: number) => {
          const d = new Date(timestamp * 1000)
          return d.toLocaleTimeString('en-IN', {
            timeZone: 'Asia/Kolkata',
            hour: '2-digit',
            minute: '2-digit',
            hour12: false,
          }) + ' IST'
        },
        dateFormat: 'dd MMM yyyy',
      },
    })

    // Candlestick Series: Green #10b981 (Up) / Red #ef4444 (Down)
    const candleSeries = chart.addSeries(CandlestickSeries, {
      upColor: '#10b981',
      downColor: '#ef4444',
      borderVisible: true,
      borderUpColor: '#10b981',
      borderDownColor: '#ef4444',
      wickUpColor: '#10b981',
      wickDownColor: '#ef4444',
      priceFormat: {
        type: 'price',
        precision: 2,
        minMove: 0.05,
      },
    })

    // Volume Series overlayed at the bottom
    const volumeSeries = chart.addSeries(HistogramSeries, {
      color: '#3b82f6',
      priceFormat: { type: 'volume' },
      priceScaleId: '', // Separate price scale overlay
    })
    volumeSeries.priceScale().applyOptions({
      scaleMargins: {
        top: 0.8,
        bottom: 0,
      },
    })

    // Crosshair move handler to update HUD with hovered OHLC
    chart.subscribeCrosshairMove((param) => {
      if (!param.time || !param.seriesData) {
        setHoveredOhlc(null)
        return
      }
      const data = param.seriesData.get(candleSeries) as {
        open?: number
        high?: number
        low?: number
        close?: number
      } | undefined
      const volData = param.seriesData.get(volumeSeries) as { value?: number } | undefined
      if (data && data.open !== undefined && data.close !== undefined) {
        const timeStr = typeof param.time === 'number'
          ? new Date(param.time * 1000).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', hour12: false })
          : String(param.time)
        setHoveredOhlc({
          open: data.open,
          high: data.high ?? data.open,
          low: data.low ?? data.open,
          close: data.close,
          volume: volData?.value,
          time: timeStr,
        })
      } else {
        setHoveredOhlc(null)
      }
    })

    chartRef.current = chart
    candleSeriesRef.current = candleSeries
    volumeSeriesRef.current = volumeSeries

    // Responsive resize observer
    const resizeObserver = new ResizeObserver((entries) => {
      for (const entry of entries) {
        if (entry.contentRect && chartRef.current) {
          chartRef.current.applyOptions({
            width: entry.contentRect.width,
          })
        }
      }
    })
    resizeObserver.observe(container)

    return () => {
      resizeObserver.disconnect()
      chart.remove()
      chartRef.current = null
      candleSeriesRef.current = null
      volumeSeriesRef.current = null
    }
  }, [chartId, height, isOption])

  // Feed historical & completed candles to the chart
  useEffect(() => {
    if (!candleSeriesRef.current || !volumeSeriesRef.current) return

    const sorted = [...candles].sort(
      (a, b) => new Date(a.timestamp).getTime() - new Date(b.timestamp).getTime()
    )

    // Deduplicate on 5m timestamp
    const seenTimes = new Set<number>()
    const formattedCandles: Array<{
      time: UTCTimestamp
      open: number
      high: number
      low: number
      close: number
    }> = []

    const formattedVolume: Array<{
      time: UTCTimestamp
      value: number
      color: string
    }> = []

    for (const c of sorted) {
      const t = parseTimeToSec(c.timestamp)
      if (seenTimes.has(t)) continue
      seenTimes.add(t)

      const op = Number(c.open)
      const hi = Number(c.high)
      const lo = Number(c.low)
      const cl = Number(c.close)
      const vol = Number(c.volume || 0)

      formattedCandles.push({ time: t, open: op, high: hi, low: lo, close: cl })
      formattedVolume.push({
        time: t,
        value: vol,
        color: cl >= op ? 'rgba(16, 185, 129, 0.35)' : 'rgba(239, 68, 68, 0.35)',
      })
    }

    if (formattedCandles.length > 0) {
      candleSeriesRef.current.setData(formattedCandles)
      volumeSeriesRef.current.setData(formattedVolume)
    }
  }, [candles])

  // Incrementally update current incomplete 5m candle without full re-render
  useEffect(() => {
    if (!candleSeriesRef.current || !volumeSeriesRef.current || !currentBar) return

    const t = parseTimeToSec(currentBar.timestamp)
    const op = Number(currentBar.open)
    const hi = Number(currentBar.high)
    const lo = Number(currentBar.low)
    const cl = Number(currentBar.close)
    const vol = Number(currentBar.volume || 0)

    try {
      candleSeriesRef.current.update({ time: t, open: op, high: hi, low: lo, close: cl })
      volumeSeriesRef.current.update({
        time: t,
        value: vol,
        color: cl >= op ? 'rgba(16, 185, 129, 0.45)' : 'rgba(239, 68, 68, 0.45)',
      })
    } catch {
      // Catch edge case if timestamp is older than last loaded bar
    }
  }, [currentBar])

  // Draw Strategy Reference Lines (NIFTY Chart exclusively)
  useEffect(() => {
    const candleSeries = candleSeriesRef.current
    if (!candleSeries) return

    // Clear previous price lines
    for (const pl of priceLinesRef.current) {
      try {
        candleSeries.removePriceLine(pl)
      } catch {
        // Ignored
      }
    }
    priceLinesRef.current = []

    if (!strategyLevels) return

    // 1. C2 High Breakout Entry Trigger Line (Green)
    if (strategyLevels.c2_high_trigger) {
      const p = Number(strategyLevels.c2_high_trigger)
      if (!isNaN(p) && p > 0) {
        const line = candleSeries.createPriceLine({
          price: p,
          color: '#10b981',
          lineWidth: 2,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: 'C2 HIGH · BREAKOUT ENTRY',
        })
        priceLinesRef.current.push(line)
      }
    }

    // 2. C2 Low Stop Loss Line (Red)
    if (strategyLevels.c2_low_sl) {
      const p = Number(strategyLevels.c2_low_sl)
      if (!isNaN(p) && p > 0) {
        const line = candleSeries.createPriceLine({
          price: p,
          color: '#ef4444',
          lineWidth: 2,
          lineStyle: LineStyle.Dashed,
          axisLabelVisible: true,
          title: 'C2 LOW · STOP LOSS',
        })
        priceLinesRef.current.push(line)
      }
    }

    // 3. Profit Target Line (Cyan)
    if (strategyLevels.target_level) {
      const p = Number(strategyLevels.target_level)
      if (!isNaN(p) && p > 0) {
        const line = candleSeries.createPriceLine({
          price: p,
          color: '#06b6d4',
          lineWidth: 1,
          lineStyle: LineStyle.Dotted,
          axisLabelVisible: true,
          title: 'TARGET (80% C2)',
        })
        priceLinesRef.current.push(line)
      }
    }

    // 4. C1 High Invalidation Line (Amber)
    if (strategyLevels.c1_high) {
      const p = Number(strategyLevels.c1_high)
      if (!isNaN(p) && p > 0) {
        const line = candleSeries.createPriceLine({
          price: p,
          color: '#f59e0b',
          lineWidth: 1,
          lineStyle: LineStyle.Dotted,
          axisLabelVisible: true,
          title: 'C1 HIGH · INVALIDATION REF',
        })
        priceLinesRef.current.push(line)
      }
    }
  }, [strategyLevels])

  // Derive display values
  const lastCandle = currentBar ?? candles[candles.length - 1]
  const displayedLtp = liveTick?.ltp ? Number(liveTick.ltp) : (lastCandle ? Number(lastCandle.close) : null)
  const displayedOpen = hoveredOhlc ? hoveredOhlc.open : (lastCandle ? Number(lastCandle.open) : null)
  const displayedHigh = hoveredOhlc ? hoveredOhlc.high : (lastCandle ? Number(lastCandle.high) : null)
  const displayedLow = hoveredOhlc ? hoveredOhlc.low : (lastCandle ? Number(lastCandle.low) : null)
  const displayedClose = hoveredOhlc ? hoveredOhlc.close : (displayedLtp ?? null)
  const displayedVolume = hoveredOhlc ? hoveredOhlc.volume : (lastCandle?.volume ?? liveTick?.volume)

  const isPositive = displayedClose !== null && displayedOpen !== null ? displayedClose >= displayedOpen : true
  const priceColor = isPositive ? '#10b981' : '#ef4444'

  return (
    <article
      className="panel"
      style={{
        display: 'flex',
        flexDirection: 'column',
        position: 'relative',
        background: '#0d131d',
        border: '1px solid #1e293b',
        borderRadius: '6px',
        overflow: 'hidden',
        boxShadow: '0 4px 20px rgba(0, 0, 0, 0.4)',
      }}
    >
      {/* Top Header Bar */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          padding: '12px 16px',
          background: '#111824',
          borderBottom: '1px solid #1e293b',
          flexWrap: 'wrap',
          gap: '10px',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
          <div>
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
              <span
                style={{
                  fontSize: '11px',
                  fontWeight: 700,
                  color: isOption ? '#38bdf8' : '#a3e635',
                  letterSpacing: '0.06em',
                  textTransform: 'uppercase',
                }}
              >
                {title}
              </span>
              <span
                style={{
                  fontSize: '9px',
                  padding: '2px 6px',
                  borderRadius: '3px',
                  background: isOption ? 'rgba(56, 189, 248, 0.15)' : 'rgba(163, 230, 53, 0.15)',
                  color: isOption ? '#38bdf8' : '#a3e635',
                  fontFamily: "'DM Mono', monospace",
                  fontWeight: 600,
                }}
              >
                5M
              </span>
              {isLocked && (
                <span
                  style={{
                    fontSize: '9px',
                    padding: '2px 6px',
                    borderRadius: '3px',
                    background: 'rgba(239, 68, 68, 0.15)',
                    color: '#f87171',
                    fontWeight: 600,
                  }}
                  title="Contract is locked while algorithmic execution is running."
                >
                  🔒 LOCKED
                </span>
              )}
            </div>
            <p style={{ margin: '2px 0 0', fontSize: '11px', color: '#64748b', fontFamily: "'DM Mono', monospace" }}>
              {instrumentId} {subtitle ? `· ${subtitle}` : ''}
            </p>
          </div>
        </div>

        {/* Live LTP & OHLC Header HUD */}
        <div style={{ display: 'flex', alignItems: 'center', gap: '16px' }}>
          {displayedLtp !== null && (
            <div style={{ textAlign: 'right' }}>
              <div
                style={{
                  fontSize: '18px',
                  fontWeight: 700,
                  color: priceColor,
                  fontFamily: "'DM Mono', monospace",
                  lineHeight: 1.1,
                }}
              >
                {isOption ? `₹${displayedLtp.toFixed(2)}` : displayedLtp.toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}
              </div>
              <div style={{ fontSize: '9px', color: '#64748b', marginTop: '2px' }}>
                {liveTick?.timestamp ? `Tick: ${new Date(liveTick.timestamp).toLocaleTimeString('en-IN', { timeZone: 'Asia/Kolkata', hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false })}` : 'Live LTP'}
              </div>
            </div>
          )}

          {/* Candle Countdown Badge */}
          <div
            style={{
              padding: '6px 10px',
              borderRadius: '4px',
              background: '#16202e',
              border: '1px solid #28374d',
              textAlign: 'center',
            }}
            title="Remaining time before this 5-minute candle closes"
          >
            <div style={{ fontSize: '8px', color: '#94a3b8', textTransform: 'uppercase', letterSpacing: '0.04em' }}>
              Bar Close
            </div>
            <div style={{ fontSize: '12px', fontWeight: 700, color: '#f8fafc', fontFamily: "'DM Mono', monospace" }}>
              ⏳ {formatCountdown(countdownSeconds)}
            </div>
          </div>

          {/* Connection Status Indicator */}
          <div
            style={{
              display: 'flex',
              alignItems: 'center',
              gap: '6px',
              padding: '5px 9px',
              borderRadius: '4px',
              background:
                connectionStatus === 'LIVE' || connectionStatus === 'CONNECTED'
                  ? 'rgba(16, 185, 129, 0.12)'
                  : connectionStatus === 'STALE'
                  ? 'rgba(245, 158, 11, 0.15)'
                  : 'rgba(239, 68, 68, 0.15)',
              border: `1px solid ${
                connectionStatus === 'LIVE' || connectionStatus === 'CONNECTED'
                  ? 'rgba(16, 185, 129, 0.3)'
                  : connectionStatus === 'STALE'
                  ? 'rgba(245, 158, 11, 0.3)'
                  : 'rgba(239, 68, 68, 0.3)'
              }`,
            }}
          >
            <span
              style={{
                display: 'inline-block',
                width: '7px',
                height: '7px',
                borderRadius: '50%',
                background:
                  connectionStatus === 'LIVE' || connectionStatus === 'CONNECTED'
                    ? '#10b981'
                    : connectionStatus === 'STALE'
                    ? '#f59e0b'
                    : '#ef4444',
                boxShadow:
                  connectionStatus === 'LIVE' ? '0 0 8px #10b981' : 'none',
              }}
            />
            <span
              style={{
                fontSize: '9px',
                fontWeight: 600,
                color:
                  connectionStatus === 'LIVE' || connectionStatus === 'CONNECTED'
                    ? '#34d399'
                    : connectionStatus === 'STALE'
                    ? '#fbbf24'
                    : '#f87171',
                textTransform: 'uppercase',
              }}
            >
              {connectionStatus === 'LIVE'
                ? 'ANGEL ONE FEED'
                : connectionStatus === 'CONNECTED'
                ? 'PAPER FEED'
                : connectionStatus}
            </span>
          </div>
        </div>
      </div>

      {/* Sub-HUD for OHLC & Strategy Status */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          padding: '6px 16px',
          background: 'rgba(12, 18, 29, 0.95)',
          borderBottom: '1px solid #1a2332',
          fontSize: '11px',
          fontFamily: "'DM Mono', monospace",
          color: '#94a3b8',
          flexWrap: 'wrap',
          gap: '8px',
        }}
      >
        <div style={{ display: 'flex', gap: '12px' }}>
          <span>
            O: <strong style={{ color: '#f8fafc' }}>{displayedOpen ? displayedOpen.toFixed(2) : '—'}</strong>
          </span>
          <span>
            H: <strong style={{ color: '#10b981' }}>{displayedHigh ? displayedHigh.toFixed(2) : '—'}</strong>
          </span>
          <span>
            L: <strong style={{ color: '#ef4444' }}>{displayedLow ? displayedLow.toFixed(2) : '—'}</strong>
          </span>
          <span>
            C: <strong style={{ color: priceColor }}>{displayedClose ? displayedClose.toFixed(2) : '—'}</strong>
          </span>
          {displayedVolume !== undefined && (
            <span>
              Vol: <strong style={{ color: '#60a5fa' }}>{displayedVolume.toLocaleString()}</strong>
            </span>
          )}
          {isOption && liveTick?.best_bid && liveTick?.best_ask && (
            <span style={{ color: '#cbd5e1' }}>
              Bid: <span style={{ color: '#10b981' }}>₹{Number(liveTick.best_bid).toFixed(2)}</span> · Ask:{' '}
              <span style={{ color: '#ef4444' }}>₹{Number(liveTick.best_ask).toFixed(2)}</span>
            </span>
          )}
        </div>

        {/* Strategy State Banner (NIFTY chart) */}
        {!isOption && strategyStatus && (
          <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
            <span style={{ color: '#64748b', fontSize: '10px' }}>Setup:</span>
            <span
              style={{
                fontSize: '10px',
                fontWeight: 600,
                padding: '2px 8px',
                borderRadius: '3px',
                background:
                  strategyStatus.state === 'ENTRY_TRIGGERED' || strategyStatus.state === 'POSITION_OPEN'
                    ? 'rgba(16, 185, 129, 0.2)'
                    : strategyStatus.state === 'WAITING_FOR_THIRD_CANDLE_BREAKOUT'
                    ? 'rgba(56, 189, 248, 0.2)'
                    : strategyStatus.state === 'STOP_LOSS_TRIGGERED' || strategyStatus.state === 'INVALIDATED'
                    ? 'rgba(239, 68, 68, 0.2)'
                    : 'rgba(148, 163, 184, 0.1)',
                color:
                  strategyStatus.state === 'ENTRY_TRIGGERED' || strategyStatus.state === 'POSITION_OPEN'
                    ? '#34d399'
                    : strategyStatus.state === 'WAITING_FOR_THIRD_CANDLE_BREAKOUT'
                    ? '#38bdf8'
                    : strategyStatus.state === 'STOP_LOSS_TRIGGERED' || strategyStatus.state === 'INVALIDATED'
                    ? '#f87171'
                    : '#cbd5e1',
              }}
            >
              {strategyStatus.status_message || strategyStatus.state || 'IDLE'}
            </span>
          </div>
        )}
      </div>

      {/* TradingView Canvas Container */}
      <div
        ref={containerRef}
        style={{
          width: '100%',
          height: `${height}px`,
          position: 'relative',
        }}
      />
    </article>
  )
}
