import { useRef, useState } from 'react'

type Props = {
  label: string
  value: number
  min: number
  max: number
  step: number
  accent?: string
  format?: (value: number) => string
  onChange: (value: number, continuous: boolean) => void
  /** Let the operator click the readout and type an exact value (SI prefixes allowed). */
  editable?: boolean
}

const SI_PREFIX: Record<string, number> = { p: 1e-12, n: 1e-9, u: 1e-6, 'µ': 1e-6, 'μ': 1e-6, m: 1e-3, k: 1e3, K: 1e3, M: 1e6, G: 1e9 }

/** Parse "12.5k", "500m", "2u", "1e-3", "1.2 MHz" or "0.5 V" into a number. */
export function parseEngineeringValue(text: string): number | null {
  // Case-sensitive on purpose: m = milli, M = mega. Any unit after the prefix
  // ("Hz", "V", "s") is ignored.
  const match = /^\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)\s*([pnuµμmkKMG]?)/.exec(text)
  if (!match) return null
  const base = Number(match[1])
  const scale = match[2] ? SI_PREFIX[match[2]] : 1
  if (!Number.isFinite(base) || scale === undefined) return null
  return base * scale
}

/** Accessible panel knob: drag vertically, wheel to step, use the fine step buttons, or type a value. */
export default function RotaryKnob({ label, value, min, max, step, accent = '#cbd5e1', format, onChange, editable = false }: Props) {
  const drag = useRef<{ y: number; value: number } | null>(null)
  const [draft, setDraft] = useState<string | null>(null)
  const [invalid, setInvalid] = useState(false)
  const bounded = Math.min(max, Math.max(min, Number.isFinite(value) ? value : min))
  const digits = Math.min(8, Math.max(0, (String(step).split('.')[1] ?? '').length))
  const update = (next: number, continuous: boolean) => onChange(Number(Math.min(max, Math.max(min, next)).toFixed(digits)), continuous)
  const nudge = (amount: number) => update(bounded + amount * step, false)
  const formatValue = format ?? ((number: number) => number.toLocaleString(undefined, { maximumFractionDigits: 5 }))
  const commitDraft = () => {
    if (draft === null) return
    const parsed = parseEngineeringValue(draft)
    if (parsed === null || parsed < min || parsed > max) {
      setInvalid(true)
      return
    }
    setDraft(null)
    setInvalid(false)
    // Typed values are applied exactly (only limited to 9 significant digits),
    // not rounded to the knob's step size.
    onChange(Number(parsed.toPrecision(9)), false)
  }

  return <div className="rotary-control" style={{ '--knob-accent': accent } as React.CSSProperties}>
    <span className="rotary-label">{label}</span>
    <div className="rotary-line">
      <button className="knob-step" type="button" aria-label={`Decrease ${label}`} onClick={() => nudge(-1)}>−</button>
      <button
        className="rotary-knob" type="button" role="slider" aria-label={label}
        aria-valuemin={min} aria-valuemax={max} aria-valuenow={bounded} aria-valuetext={formatValue(bounded)}
        onPointerDown={(event) => { event.currentTarget.setPointerCapture(event.pointerId); drag.current = { y: event.clientY, value: bounded } }}
        onPointerMove={(event) => {
          if (!drag.current || (event.buttons & 1) !== 1) return
          const delta = drag.current.y - event.clientY
          const count = Math.trunc(delta / 3)
          if (count) { update(drag.current.value + count * step, true); drag.current = { y: event.clientY, value: drag.current.value + count * step } }
        }}
        onPointerUp={() => { drag.current = null; update(bounded, false) }}
        onPointerCancel={() => { drag.current = null }}
        onWheel={(event) => { event.preventDefault(); nudge(event.deltaY < 0 ? 1 : -1) }}
        onKeyDown={(event) => {
          if (event.key === 'ArrowUp' || event.key === 'ArrowRight') { event.preventDefault(); nudge(1) }
          if (event.key === 'ArrowDown' || event.key === 'ArrowLeft') { event.preventDefault(); nudge(-1) }
          if (event.key === 'Home') { event.preventDefault(); update(min, false) }
          if (event.key === 'End') { event.preventDefault(); update(max, false) }
        }}
      ><span className="knob-pointer" /></button>
      <button className="knob-step" type="button" aria-label={`Increase ${label}`} onClick={() => nudge(1)}>+</button>
    </div>
    {editable && draft !== null
      ? <input
          className={`rotary-entry ${invalid ? 'invalid' : ''}`} aria-label={`${label} value`} autoFocus value={draft}
          title={`Type a value between ${formatValue(min)} and ${formatValue(max)}; k, M, m, u and n prefixes are accepted. Enter applies, Esc cancels.`}
          onChange={(event) => { setDraft(event.target.value); setInvalid(false) }}
          onKeyDown={(event) => {
            if (event.key === 'Enter') { event.preventDefault(); commitDraft() }
            if (event.key === 'Escape') { event.preventDefault(); setDraft(null); setInvalid(false) }
          }}
          onBlur={() => { setDraft(null); setInvalid(false) }}
        />
      : editable
        ? <button type="button" className="rotary-readout rotary-readout-editable" aria-label={`Type ${label}`}
            title="Click to type an exact value" onClick={() => setDraft(String(Number(bounded.toPrecision(9))))}>{formatValue(bounded)}</button>
        : <output className="rotary-readout">{formatValue(bounded)}</output>}
  </div>
}
