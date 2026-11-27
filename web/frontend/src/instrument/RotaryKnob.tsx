import { useRef } from 'react'

type Props = {
  label: string
  value: number
  min: number
  max: number
  step: number
  accent?: string
  format?: (value: number) => string
  onChange: (value: number, continuous: boolean) => void
}

/** Accessible panel knob: drag vertically, wheel to step, or use the fine step buttons. */
export default function RotaryKnob({ label, value, min, max, step, accent = '#cbd5e1', format, onChange }: Props) {
  const drag = useRef<{ y: number; value: number } | null>(null)
  const bounded = Math.min(max, Math.max(min, Number.isFinite(value) ? value : min))
  const digits = Math.min(8, Math.max(0, (String(step).split('.')[1] ?? '').length))
  const update = (next: number, continuous: boolean) => onChange(Number(Math.min(max, Math.max(min, next)).toFixed(digits)), continuous)
  const nudge = (amount: number) => update(bounded + amount * step, false)
  const formatValue = format ?? ((number: number) => number.toLocaleString(undefined, { maximumFractionDigits: 5 }))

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
    <output className="rotary-readout">{formatValue(bounded)}</output>
  </div>
}
