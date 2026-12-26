/** One set of line icons for the menu, instead of emoji that look different on every phone. */
const PATHS: Record<string, string[]> = {
  overview: ['M4 5h7v6H4z', 'M4 14h7v5H4z', 'M14 5h6v4h-6z', 'M14 12h6v7h-6z'],
  daily_scanner: ['M10.5 4a6.5 6.5 0 1 1 0 13 6.5 6.5 0 0 1 0-13z', 'M15.4 15.4L20 20', 'M8.5 8.5v4', 'M12.5 8v5'],
  brokers: ['M4 9l8-5 8 5', 'M5 19h14', 'M7 10v6', 'M12 10v6', 'M17 10v6'],
  strategy: ['M6 4v4', 'M6 16v4', 'M4 8h4v8H4z', 'M12 7v2', 'M12 18v2', 'M10 9h4v9h-4z', 'M18 3v2', 'M18 13v3', 'M16 5h4v8h-4z'],
  requests: ['M9 4.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7z', 'M3 19.5c0-3.3 2.7-5.5 6-5.5s6 2.2 6 5.5', 'M18.5 8v6', 'M15.5 11h6'],
  users: ['M9 4.5a3.5 3.5 0 1 1 0 7 3.5 3.5 0 0 1 0-7z', 'M3 19.5c0-3.3 2.7-5.5 6-5.5s6 2.2 6 5.5', 'M15.5 5a3.3 3.3 0 0 1 0 6.3', 'M17.5 14.4c2.1.7 3.5 2.5 3.5 5.1'],
  activity: ['M3 12h4l3-7 4 14 3-7h4'],
  system: ['M4 6h16', 'M4 12h10', 'M4 18h13'],
}

export function NavIcon({ name }: { name: string }) {
  return (
    <svg className="nav-icon" viewBox="0 0 24 24" aria-hidden="true">
      {(PATHS[name] ?? PATHS.system).map((d) => <path key={d} d={d} />)}
    </svg>
  )
}

/** Decorative candles for the sign-in page. A drawing, not market data. */
export function SceneCandles() {
  const bars: [number, number, number, number, boolean][] = [
    [30, 214, 92, 46, false], [74, 236, 70, 40, false], [118, 206, 84, 50, true], [162, 184, 78, 34, false],
    [206, 158, 96, 58, true], [250, 170, 64, 28, false], [294, 122, 98, 60, true], [338, 92, 88, 46, true],
    [382, 108, 60, 26, false], [426, 48, 104, 66, true],
  ]
  return (
    <svg className="scene-candles" viewBox="0 0 640 200" aria-hidden="true" preserveAspectRatio="xMinYMax meet">
      {bars.map(([left, high, tall, thick, up]) => [left * 1.42 - 24, high * 0.66 - 20, tall * 0.72, thick * 0.72, up] as const).map(([x, top, height, body, up], i) => (
        <g key={x} className={up ? 'up' : 'down'} style={{ animationDelay: `${i * 55}ms` }}>
          <line x1={x} x2={x} y1={top} y2={top + height} />
          <rect x={x - 13} y={top + (height - body) / 2} width="26" height={body} rx="3" />
        </g>
      ))}
    </svg>
  )
}
