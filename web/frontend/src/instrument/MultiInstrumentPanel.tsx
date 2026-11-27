import { useEffect, useState } from 'react'
import { Activity, Power, RefreshCw, Settings2 } from 'lucide-react'
import type { DeviceSnapshot } from './useInstrumentSync'

type Props = { device: DeviceSnapshot }

async function send(path: string, method: 'POST' | 'GET', body?: Record<string, unknown>) {
  const response = await fetch(path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  const result = await response.json().catch(() => ({})) as { detail?: string; status?: string; reason?: string }
  if (!response.ok || result.status === 'refused' || result.status === 'error') {
    throw new Error(result.detail ?? result.reason ?? `Request failed (${response.status})`)
  }
  return result
}

export default function MultiInstrumentPanel({ device }: Props) {
  const [voltage, setVoltage] = useState(0)
  const [current, setCurrent] = useState(0)
  const [dmmFunction, setDmmFunction] = useState('DCV')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    setVoltage(Number(device.state.voltage_v ?? 0))
    setCurrent(Number(device.state.current_limit_a ?? 0))
    setDmmFunction(String(device.state.function ?? 'DCV'))
  }, [device.device_id, device.state])

  const run = async (operation: () => Promise<unknown>) => {
    setBusy(true)
    setError('')
    try { await operation() }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'Instrument request failed') }
    finally { setBusy(false) }
  }

  return <section className="panel-shell auxiliary-device-panel">
    <div className="aux-device-heading">
      <div><div className="eyebrow">{device.type === 'psu' ? 'DC power supply' : 'Digital multimeter'} · {device.backend}</div>
        <h2><Activity size={16} /> {device.model}</h2>
        <code>{device.device_id}</code>
      </div>
      <span className={`aux-status ${device.connected ? 'online' : 'offline'}`}><i />{device.connected ? 'ONLINE' : 'OFFLINE'}</span>
    </div>

    {device.type === 'psu' ? <div className="aux-controls">
      <label>Voltage setpoint · V<input type="number" min={0} max={Number(deviceSafety(device).max_voltage_v ?? 12)} step="0.01" value={voltage} onChange={(event) => setVoltage(Number(event.target.value))} /></label>
      <label>Current limit · A<input type="number" min={0} max={Number(deviceSafety(device).max_current_limit_a ?? 1)} step="0.01" value={current} onChange={(event) => setCurrent(Number(event.target.value))} /></label>
      <div className="aux-button-row">
        <button disabled={busy} onClick={() => void run(() => send(`/api/v1/psu/${encodeURIComponent(device.device_id)}/configure`, 'POST', { voltage_v: voltage, current_limit_a: current }))}><Settings2 size={13} /> APPLY LIMITS</button>
        <button className={device.state.output_enabled ? 'output-on' : ''} disabled={busy} onClick={() => void run(() => send(`/api/v1/psu/${encodeURIComponent(device.device_id)}/output`, 'POST', { enabled: !device.state.output_enabled }))}><Power size={13} /> OUTPUT {device.state.output_enabled ? 'ON' : 'OFF'}</button>
      </div>
      <button className="aux-refresh" disabled={busy} onClick={() => void run(() => send(`/api/v1/psu/${encodeURIComponent(device.device_id)}/measure`, 'GET'))}><RefreshCw size={12} /> READ OUTPUT</button>
      <div className="aux-readings"><span>Measured voltage <b>{number(device.state.measured_voltage_v)} V</b></span><span>Measured current <b>{number(device.state.measured_current_a)} A</b></span></div>
    </div> : <div className="aux-controls">
      <label>Measurement function<select value={dmmFunction} onChange={(event) => setDmmFunction(event.target.value)}>
        {['DCV', 'ACV', 'DCI', 'RES'].map((functionName) => <option key={functionName}>{functionName}</option>)}
      </select></label>
      <div className="aux-button-row">
        <button disabled={busy} onClick={() => void run(() => send(`/api/v1/dmm/${encodeURIComponent(device.device_id)}/configure`, 'POST', { function: dmmFunction }))}><Settings2 size={13} /> CONFIGURE</button>
        <button className="output-on" disabled={busy} onClick={() => void run(() => send(`/api/v1/dmm/${encodeURIComponent(device.device_id)}/read`, 'GET'))}><RefreshCw size={13} /> READ</button>
      </div>
      <div className="dmm-reading"><div className="eyebrow">Latest reading · {String(device.state.function ?? dmmFunction)}</div>
        <strong>{device.state.value == null ? '—' : number(device.state.value)}</strong><span>{String(device.state.unit ?? '')}</span></div>
    </div>}
    {error && <p className="aux-error" role="alert">{error}</p>}
    {busy && <p className="aux-pending">Instrument request pending…</p>}
    {device.error && <p className="aux-error" role="status">{device.error}</p>}
  </section>
}

function number(value: unknown) {
  const numeric = Number(value)
  return Number.isFinite(numeric) ? numeric.toLocaleString(undefined, { maximumFractionDigits: 6 }) : '—'
}

function deviceSafety(device: DeviceSnapshot) {
  return device.safety ?? {}
}
