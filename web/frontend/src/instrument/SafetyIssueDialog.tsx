import { useEffect, useState } from 'react'
import { ShieldAlert } from 'lucide-react'

export type FailedRequest = { method: 'POST' | 'GET'; path: string; body?: Record<string, unknown> }
export type Remedy = { label: string; action: () => Promise<unknown> }
export type SafetyIssue = { id: number; message: string; request?: FailedRequest }

// Refusal wording from safety/validator.py names the field; a few names differ from the request body key.
const BODY_KEY: Record<string, string> = {
  range: 'range_value', null_offset_v: 'null_offset', 'probe attenuation': 'probe',
  'trigger sweep': 'sweep', 'DMM function': 'function',
}

export type ParsedRefusal =
  | { field: string; key: string; min: number; max: number; units: string; requested: number }
  | { field: string; key: string; choices: string[] }

export function parseRefusal(message: string): ParsedRefusal | null {
  const range = /Requested ([\w ]+?)=([^;]+); allowed range from limits\.yaml is (-?[\d.e+-]+) to (-?[\d.e+-]+)(?: ([\w%/]+))?/.exec(message)
  if (range) {
    const [, field, requested, min, max, units = ''] = range
    return { field, key: BODY_KEY[field] ?? field, min: Number(min), max: Number(max), units, requested: Number(requested) }
  }
  const list = /Requested ([\w ]+?)=[^;]+; allowed [\w ]+ from limits\.yaml: \[([^\]]*)\]/.exec(message)
  if (list) {
    const [, field, items] = list
    const choices = items.split(',').map((item) => item.trim().replace(/^['"]|['"]$/g, '')).filter(Boolean)
    return { field, key: BODY_KEY[field] ?? field, choices }
  }
  return null
}

// Interlock remedies that need nothing from the panel; panels can pass their own (for example Turn OVP on).
export function interlockRemedy(message: string): Remedy | null {
  if (/configured for resistance/i.test(message)) {
    return { label: 'Switch DMM to DCV', action: () => postJson('/api/v1/dmm/dmm/configure', { function: 'DCV', range_value: 'AUTO' }) }
  }
  if (/while source output/i.test(message)) {
    return { label: 'Turn all source outputs off', action: () => postJson('/api/v1/bench/all_off', {}) }
  }
  return null
}

async function postJson(path: string, body: Record<string, unknown>) {
  const response = await fetch(path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  const result = await response.json().catch(() => ({})) as Record<string, unknown>
  if (!response.ok || result.status === 'refused' || result.status === 'error') {
    throw new Error(String(result.detail ?? result.reason ?? `Request failed (${response.status})`))
  }
  return result
}

type Props = {
  issue: SafetyIssue
  remedy?: Remedy | null
  onSend: (request: FailedRequest) => Promise<unknown>
  onClose: () => void
}

export default function SafetyIssueDialog({ issue, remedy, onSend, onClose }: Props) {
  const [message, setMessage] = useState(issue.message)
  const [request, setRequest] = useState(issue.request)
  const [busy, setBusy] = useState(false)
  const parsed = parseRefusal(message)
  const editable = parsed && request?.body && parsed.key in request.body ? parsed : null
  const [value, setValue] = useState('')

  useEffect(() => {
    if (!editable) return
    if ('choices' in editable) setValue(editable.choices[0] ?? '')
    else setValue(String(Math.min(Math.max(editable.requested, editable.min), editable.max)))
  }, [message]) // reset the suggested value only when a new refusal arrives

  useEffect(() => {
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape' && !busy) onClose() }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [busy, onClose])

  const numeric = Number(value)
  const inRange = editable && !('choices' in editable)
    ? value.trim() !== '' && Number.isFinite(numeric) && numeric >= editable.min && numeric <= editable.max
    : true
  const activeRemedy = remedy ?? interlockRemedy(message)

  // Send, and if the server refuses again (another rule), show that rule in the same dialog.
  const attempt = async (step: () => Promise<FailedRequest | undefined>) => {
    setBusy(true)
    try {
      const next = await step()
      if (next) await onSend(next)
      onClose()
    } catch (reason) {
      setMessage(reason instanceof Error ? reason.message : 'Request failed')
    } finally { setBusy(false) }
  }

  const applyValue = () => attempt(async () => {
    if (!editable || !request?.body) return undefined
    const original = request.body[editable.key]
    const replacement = 'choices' in editable
      ? (typeof original === 'number' ? Number(value) : value)
      : numeric
    const next = { ...request, body: { ...request.body, [editable.key]: replacement } }
    setRequest(next)
    return next
  })
  const applyRemedy = () => attempt(async () => {
    await activeRemedy?.action()
    return request
  })

  return <div className="image-overlay" onClick={() => { if (!busy) onClose() }}>
    <div className="safety-dialog" role="alertdialog" aria-modal="true" aria-labelledby="safety-dialog-title" aria-describedby="safety-dialog-message" onClick={(event) => event.stopPropagation()}>
      <div className="safety-dialog-heading"><ShieldAlert size={18} /><div><div className="eyebrow">Safety rule</div><h3 id="safety-dialog-title">Request refused</h3></div></div>
      <p id="safety-dialog-message" className="safety-dialog-message">{message}</p>
      {editable && <div className="safety-dialog-fix">
        {'choices' in editable
          ? <label className="instrument-field">{editable.field} · allowed values
              <select autoFocus value={value} onChange={(event) => setValue(event.target.value)}>
                {editable.choices.map((choice) => <option key={choice} value={choice}>{choice}</option>)}
              </select></label>
          : <label className="instrument-field">{editable.field} · allowed {editable.min} to {editable.max} {editable.units}
              <input autoFocus type="number" step="any" min={editable.min} max={editable.max} value={value} aria-invalid={!inRange}
                onChange={(event) => setValue(event.target.value)}
                onKeyDown={(event) => { if (event.key === 'Enter' && inRange && !busy) void applyValue() }} /></label>}
        {!inRange && !('choices' in editable) && <span className="safety-dialog-hint">Enter a value from {editable.min} to {editable.max}.</span>}
        <button type="button" className="instrument-action accent-action" disabled={busy || !inRange} onClick={() => void applyValue()}>Apply {editable.field}</button>
      </div>}
      {activeRemedy && <button type="button" className="instrument-action warning-action" disabled={busy} onClick={() => void applyRemedy()}>
        {request ? `${activeRemedy.label}, then retry` : activeRemedy.label}</button>}
      <button type="button" className="instrument-action" disabled={busy} onClick={onClose}>Cancel</button>
    </div>
  </div>
}
