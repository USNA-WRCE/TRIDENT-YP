const W = 300;
const H = 210;
const CX = 130;
const CY = 112;
const PX_PER_DEG = 3.2;
const ALT_PX_PER_M = 5;
const HDG_PX_PER_DEG = 3.5;
const CARDINALS: Record<number, string> = { 0: "N", 45: "NE", 90: "E", 135: "SE", 180: "S", 225: "SW", 270: "W", 315: "NW" };

type AttitudeHudProps = { roll: number; pitch: number; heading?: number; altitude?: number; transparentBackground?: boolean };

/** SVG attitude indicator with heading tape (top) and altitude tape (right). */
export function AttitudeHud({ roll, pitch, heading, altitude, transparentBackground = false }: AttitudeHudProps) {
  const pitchOffset = pitch * PX_PER_DEG;
  const ladder = [];
  for (let deg = -30; deg <= 30; deg += 5) {
    if (deg === 0) continue;
    const major = deg % 10 === 0;
    const half = major ? 24 : 12;
    const y = -deg * PX_PER_DEG;
    ladder.push(
      <g key={deg}>
        <line x1={-half} x2={half} y1={y} y2={y} stroke="#fff" strokeWidth={1.5} />
        {major && <text x={-half - 4} y={y + 3} textAnchor="end" fill="#fff" fontSize={9}>{Math.abs(deg)}</text>}
        {major && <text x={half + 4} y={y + 3} textAnchor="start" fill="#fff" fontSize={9}>{Math.abs(deg)}</text>}
      </g>,
    );
  }

  const rollTicks = [-60, -45, -30, -20, -10, 0, 10, 20, 30, 45, 60].map((deg) => {
    const long = deg % 30 === 0 || Math.abs(deg) === 45;
    return <line key={deg} x1={0} x2={0} y1={-72} y2={long ? -64 : -68} stroke="#fff" strokeWidth={1.5} transform={`rotate(${deg})`} />;
  });

  const altTicks = [];
  if (altitude != null) {
    const base = Math.round(altitude / 5) * 5;
    for (let a = base - 25; a <= base + 25; a += 5) {
      const y = CY - (a - altitude) * ALT_PX_PER_M;
      if (y < 24 || y > H - 4) continue;
      altTicks.push(
        <g key={a}>
          <line x1={W - 52} x2={W - (a % 10 === 0 ? 42 : 46)} y1={y} y2={y} stroke="#fff" strokeWidth={1.2} />
          {a % 10 === 0 && <text x={W - 40} y={y + 3} fill="#fff" fontSize={9}>{a}</text>}
        </g>,
      );
    }
  }

  const hdgTicks = [];
  if (heading != null) {
    const base = Math.round(heading / 5) * 5;
    for (let h = base - 30; h <= base + 30; h += 5) {
      const norm = ((h % 360) + 360) % 360;
      const x = CX + (h - heading) * HDG_PX_PER_DEG;
      if (x < 8 || x > CX * 2 - 8) continue;
      const label = CARDINALS[norm] ?? (norm % 15 === 0 ? String(norm) : "");
      hdgTicks.push(
        <g key={h}>
          <line x1={x} x2={x} y1={20} y2={norm % 10 === 0 ? 14 : 17} stroke="#fff" strokeWidth={1.2} />
          {label && <text x={x} y={11} textAnchor="middle" fill="#fff" fontSize={9}>{label}</text>}
        </g>,
      );
    }
  }

  return (
    <svg viewBox={`0 0 ${W} ${H}`} width="100%" height="100%" style={{ display: "block", minHeight: 0, background: transparentBackground ? "transparent" : "#0f172a" }} role="img" aria-label="Attitude indicator">
      <defs>
        <clipPath id="hud-clip"><rect x={0} y={22} width={W - 54} height={H - 22} /></clipPath>
      </defs>
      <g clipPath="url(#hud-clip)">
        <g transform={`translate(${CX} ${CY}) rotate(${-roll})`}>
          <g transform={`translate(0 ${pitchOffset})`}>
            {!transparentBackground && <rect x={-400} y={-400} width={800} height={400} fill="#3b82c4" />}
            {!transparentBackground && <rect x={-400} y={0} width={800} height={400} fill="#7a6a2f" />}
            <line x1={-400} x2={400} y1={0} y2={0} stroke="#fff" strokeWidth={1.5} />
            {ladder}
          </g>
          {rollTicks}
        </g>
        <polygon points={`${CX},${CY - 72} ${CX - 5},${CY - 80} ${CX + 5},${CY - 80}`} fill="#ef4444" />
        <path d={`M ${CX - 45} ${CY} h 28 l 0 6 M ${CX + 45} ${CY} h -28 l 0 6`} stroke="#f97316" strokeWidth={3} fill="none" />
        <circle cx={CX} cy={CY} r={3} fill="#f97316" />
      </g>

      <rect x={0} y={0} width={W - 54} height={22} fill="#1e293b" />
      {hdgTicks}
      {heading != null && (
        <>
          <rect x={CX - 16} y={0} width={32} height={13} fill="#0f172a" stroke="#fff" />
          <text x={CX} y={10} textAnchor="middle" fill="#fff" fontSize={10} fontWeight={700}>{Math.round(((heading % 360) + 360) % 360)}</text>
        </>
      )}

      <rect x={W - 54} y={22} width={54} height={H - 22} fill="#1e293b" />
      {altitude != null && (
        <>
          {altTicks}
          <polygon points={`${W - 54},${CY} ${W - 48},${CY - 8} ${W},${CY - 8} ${W},${CY + 8} ${W - 48},${CY + 8}`} fill="#000" stroke="#fff" />
          <text x={W - 24} y={CY + 4} textAnchor="middle" fill="#fff" fontSize={11} fontWeight={700}>{altitude.toFixed(1)}</text>
          <text x={W - 27} y={32} textAnchor="middle" fill="#94a3b8" fontSize={9}>ALT m</text>
        </>
      )}
      <text x={6} y={H - 6} fill="#fff" fontSize={10}>R {roll.toFixed(0)}°  P {pitch.toFixed(0)}°</text>
    </svg>
  );
}
