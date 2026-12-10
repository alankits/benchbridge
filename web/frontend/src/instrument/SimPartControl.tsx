import { useEffect, useState } from 'react'
import { Eye, EyeOff, FlaskConical, X } from 'lucide-react'

// Admin-only control for the simulator: which part sits on the simulated PSU.
// The server answers 404 on the hardware backend and 403 for students, so the
// button only appears where it means something. The answer is hidden until
// "Reveal" is pressed, so it can stay on screen during a demo.

type Choice = { name: string; description: string }
type PartState = { part: string; requested: string; description: string; kind: string; choices: Choice[] }

export default function SimPartControl() {
  const [state, setState] = useState<PartState | null>(null)
  const [open, setOpen] = useState(false)
  const [reveal, setReveal] = useState(false)
  const [selected, setSelected] = useState('mystery')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')

  async function load() {
    try {
      const response = await fetch('/api/v1/sim/part')
      if (!response.ok) { setState(null); return }
      const body = (await response.json()) as PartState
      setState(body)
      setSelected(body.requested === 'mystery' ? 'mystery' : body.part)
    } catch {
      setState(null)
    }
  }

  useEffect(() => { void load() }, [])

  async function apply() {
    setBusy(true)
    setMessage('')
    try {
      const response = await fetch('/api/v1/sim/part', {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ part: selected }),
      })
      const body = await response.json().catch(() => ({}))
      if (!response.ok) {
        setMessage(typeof body.detail === 'string' ? body.detail : 'Could not change the part.')
      } else {
        setState(body as PartState)
        setReveal(false)
        setMessage(selected === 'mystery' ? 'A new hidden part is on the PSU. All outputs were switched off.'
          : 'Part changed. All outputs were switched off.')
      }
    } catch {
      setMessage('The bench server is not answering.')
    } finally {
      setBusy(false)
    }
  }

  if (!state) return null
  return (
    <div className="sim-part">
      <button className="reset-button" onClick={() => { setOpen(!open); setMessage('') }} title="Simulator: choose or reveal the part on the PSU (admin)">
        <FlaskConical size={14} /><span className="hidden sm:inline">Sim part</span>
      </button>
      {open && (
        <div className="sim-part-popover" role="dialog" aria-label="Simulated part">
          <div className="sim-part-head">
            <b>Simulated part</b>
            <button className="sim-part-close" onClick={() => setOpen(false)} aria-label="Close"><X size={14} /></button>
          </div>
          <div className="sim-part-row">
            <span>On the PSU now:</span>
            {reveal
              ? <span className="sim-part-answer">{state.part === 'none' ? 'nothing' : state.part} <small>({state.description})</small></span>
              : <span className="sim-part-hidden">hidden{state.requested === 'mystery' ? ' (mystery)' : ''}</span>}
            <button className="sim-part-reveal" onClick={() => setReveal(!reveal)}>
              {reveal ? <><EyeOff size={12} /> Hide</> : <><Eye size={12} /> Reveal</>}
            </button>
          </div>
          <label className="sim-part-row">
            <span>Put on the PSU:</span>
            <select value={selected} onChange={(event) => setSelected(event.target.value)}>
              {state.choices.map((choice) => (
                <option key={choice.name} value={choice.name}>{choice.name}: {choice.description}</option>
              ))}
            </select>
          </label>
          <button className="instrument-action" disabled={busy} onClick={() => void apply()}>
            {busy ? 'Changing…' : 'Apply (switches all outputs off)'}
          </button>
          {message && <p className="sim-part-message">{message}</p>}
          <p className="sim-part-note">Only admins see this. Sofie cannot read it; every change is recorded in the ground-truth table.</p>
        </div>
      )}
    </div>
  )
}
