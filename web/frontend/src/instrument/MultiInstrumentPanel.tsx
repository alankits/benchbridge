import { useEffect, useMemo, useState } from 'react'
import type { ReactNode } from 'react'
import { Activity, Power, RefreshCw, Settings2, ShieldAlert, Zap } from 'lucide-react'
import RotaryKnob from './RotaryKnob'
import type { DeviceSnapshot } from './useInstrumentSync'
import SafetyIssueDialog, { interlockRemedy, type FailedRequest, type SafetyIssue } from './SafetyIssueDialog'

type Props = { device: DeviceSnapshot }
type Payload = Record<string, unknown>
type FgenFunction = 'SIN' | 'SQU' | 'RAMP' | 'PULS' | 'NOIS' | 'DC'

async function send(path: string, method: 'POST' | 'GET', body?: Payload): Promise<Payload> {
  const response = await fetch(path, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  })
  const result = await response.json().catch(() => ({})) as Payload
  if (!response.ok || result.status === 'refused' || result.status === 'error') {
    const error = new Error(String(result.detail ?? result.reason ?? `Request failed (${response.status})`))
    // A safety refusal (HTTP 400) carries its request so the pop-up can resend it corrected.
    const refused = response.status === 400 || result.status === 'refused'
    throw Object.assign(error, refused ? { request: { path, method, body } as FailedRequest } : {})
  }
  return result
}

export default function MultiInstrumentPanel({ device }: Props) {
  const [voltage, setVoltage] = useState(0)
  const [current, setCurrent] = useState(0)
  const [ovpEnabled, setOvpEnabled] = useState(true)
  const [ovpLevel, setOvpLevel] = useState(12)
  const [ocpEnabled, setOcpEnabled] = useState(true)
  const [dmmFunction, setDmmFunction] = useState<'DCV' | 'RES'>('DCV')
  const [dmmRange, setDmmRange] = useState<string>('AUTO')
  const [nplc, setNplc] = useState(1)
  const [autoZero, setAutoZero] = useState(true)
  const [nullEnabled, setNullEnabled] = useState(false)
  const [nullOffset, setNullOffset] = useState(0)
  const [triggerMode, setTriggerMode] = useState<'AUTO' | 'SINGLE' | 'HOLD'>('AUTO')
  // Continuous readings run in the backend (dmm_run), so BenchChat and this
  // button control the same switch and it survives a page reload.
  const dmmRunning = device.state.running === true
  const [dmmValue, setDmmValue] = useState<number | null>(null)
  const [dmmOverload, setDmmOverload] = useState(false)
  const [history, setHistory] = useState<Array<{ value: number; time: string }>>([])
  const [fgenFunction, setFgenFunction] = useState<FgenFunction>('SIN')
  const [fgenChannel, setFgenChannel] = useState<1 | 2>(1)
  const [frequency, setFrequency] = useState(1000)
  const [amplitude, setAmplitude] = useState(1)
  const [offset, setOffset] = useState(0)
  const [phase, setPhase] = useState(0)
  const [duty, setDuty] = useState(50)
  const [load, setLoad] = useState('INF')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [issue, setIssue] = useState<SafetyIssue | null>(null)
  const [settingsDirty, setSettingsDirty] = useState(false)

  useEffect(() => { setSettingsDirty(false); setError(''); setIssue(null) }, [device.device_id])

  const api = `/api/v1/${device.type}/${encodeURIComponent(device.device_id)}`
  // Bench limits for the PSU. Front-panel settings can sit above them (for
  // example a 22 V OVP on a 12 V bench); the form is filled with in-limit
  // values so APPLY brings the instrument back within the limits instead of
  // re-sending the out-of-limit value and being refused.
  const limit = (key: string, fallback: number) => {
    const value = Number(device.safety?.[key])
    return Number.isFinite(value) ? value : fallback
  }
  const maxVoltage = limit('max_voltage_v', 12)
  const maxCurrent = limit('max_current_limit_a', 1)
  const maxOvp = limit('max_ovp_v', 12)
  const hardwareCurrent = Number(device.state.current_limit_a ?? 0)
  const hardwareOvp = Number(device.state.ovp_level_v ?? maxOvp)
  const hardwareVoltage = Number(device.state.voltage_v ?? 0)
  const psuOverLimits = [
    hardwareVoltage > maxVoltage ? `voltage ${number(hardwareVoltage)} V > ${number(maxVoltage)} V` : '',
    hardwareCurrent > maxCurrent ? `current limit ${number(hardwareCurrent)} A > ${number(maxCurrent)} A` : '',
    hardwareOvp > maxOvp ? `OVP ${number(hardwareOvp)} V > ${number(maxOvp)} V` : '',
  ].filter(Boolean)
  useEffect(() => {
    if (settingsDirty) return
    setVoltage(Math.min(Number(device.state.voltage_v ?? 0), maxVoltage))
    setCurrent(Math.min(Number(device.state.current_limit_a ?? 0), maxCurrent))
    setOvpEnabled(Boolean(device.state.ovp_enabled ?? true))
    setOvpLevel(Math.min(Number(device.state.ovp_level_v ?? maxOvp), maxOvp))
    setOcpEnabled(Boolean(device.state.ocp_enabled ?? true))
    setDmmFunction(device.state.function === 'RES' ? 'RES' : 'DCV')
    setDmmRange(String(device.state.range ?? 'AUTO'))
    setNplc(Number(device.state.nplc ?? 1))
    setAutoZero(Boolean(device.state.auto_zero ?? true))
    setNullEnabled(Boolean(device.state.null_enabled ?? false))
    setNullOffset(Number(device.state.null_offset ?? 0))
    setTriggerMode(device.state.trigger_mode === 'SINGLE' || device.state.trigger_mode === 'HOLD' ? device.state.trigger_mode : 'AUTO')
    setDmmValue(typeof device.state.value === 'number' ? device.state.value : null)
    setFgenFunction((device.state.function as FgenFunction) ?? 'SIN')
    // DC and Noise report 0 Hz; keep the last real frequency so switching back
    // to a periodic waveform does not send 0 Hz.
    if (Number(device.state.freq_hz) > 0) setFrequency(Number(device.state.freq_hz))
    setAmplitude(Number(device.state.vpp ?? 1))
    setOffset(Number(device.state.offset_v ?? 0))
    setPhase(Number(device.state.phase_deg ?? 0))
    setDuty(Number(device.state.duty_cycle ?? 50))
    setLoad(String(device.state.load ?? 'INF'))
    // Keep fgenChannel as operator-owned UI state. device.state.channel is only
    // the last channel read by the backend; mirroring it here makes each read
    // switch the selection and trigger another read.
  }, [device.device_id, device.state, settingsDirty, maxVoltage, maxCurrent, maxOvp])

  const run = async (operation: () => Promise<Payload>, onSuccess?: (result: Payload) => void) => {
    setBusy(true)
    setError('')
    try {
      const result = await operation()
      onSuccess?.(result)
      return result
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : 'Instrument request failed'
      const request = (reason as { request?: FailedRequest }).request
      if (request) setIssue({ id: Date.now(), message, request })
      else setError(message)
      return null
    } finally { setBusy(false) }
  }

  // Turn OVP on needs this panel's OVP level; the other interlock fixes are shared.
  const remedy = issue && /overvoltage protection must be enabled/i.test(issue.message)
    ? { label: 'Turn OVP on', action: async () => {
        const result = await send(`${api}/protection`, 'POST', { ovp_enabled: true, ovp_level_v: Math.min(ovpLevel, maxOvp), ocp_enabled: ocpEnabled })
        setOvpEnabled(true)
        return result
      } }
    : issue && interlockRemedy(issue.message)
  const issueDialog = issue && <SafetyIssueDialog key={issue.id} issue={issue} remedy={remedy}
    onSend={(request) => send(request.path, request.method, request.body).then(() => setSettingsDirty(false))}
    onClose={() => setIssue(null)} />

  const editNumber = (setter: (value: number) => void) => (value: number) => {
    setter(value)
    setSettingsDirty(true)
  }

  const waveformPath = useMemo(
    () => waveformPoints(fgenFunction, duty, frequency, amplitude, offset, phase),
    [fgenFunction, duty, frequency, amplitude, offset, phase],
  )

  useEffect(() => {
    if (device.type !== 'fgen') return
    let active = true
    void send(`${api}/state?channel=${fgenChannel}`, 'GET').then((response) => {
      if (!active) return
      const state = (response.data && typeof response.data === 'object' ? response.data : response) as Payload
      setFgenFunction((state.function as FgenFunction) ?? 'SIN')
      if (Number(state.freq_hz) > 0) setFrequency(Number(state.freq_hz))
      setAmplitude(Number(state.vpp ?? 1))
      setOffset(Number(state.offset_v ?? 0))
      setPhase(Number(state.phase_deg ?? 0))
      setDuty(Number(state.duty_cycle ?? 50))
      setLoad(String(state.load ?? 'INF'))
    }).catch(() => undefined)
    return () => { active = false }
  }, [device.type, device.device_id, fgenChannel, api])

  const readDmm = async () => {
    await run(() => send(`${api}/read`, 'GET'), (result) => {
      const value = typeof result.value === 'number' ? result.value : null
      setDmmValue(value)
      setDmmOverload(result.overload === true)
      if (value != null) setHistory((previous) => [{ value, time: new Date().toLocaleTimeString() }, ...previous].slice(0, 24))
    })
  }

  // Readings taken by the backend loop arrive as device state updates.
  const liveValue = device.type === 'dmm' ? device.state.value : undefined
  const liveOverload = device.type === 'dmm' ? device.state.overload === true : false
  const liveReadAt = device.type === 'dmm' ? device.state.read_at : undefined
  useEffect(() => {
    if (device.type !== 'dmm' || !dmmRunning || liveReadAt === undefined) return
    const value = typeof liveValue === 'number' ? liveValue : null
    setDmmValue(value)
    setDmmOverload(liveOverload)
    if (value != null) setHistory((previous) => [{ value, time: new Date().toLocaleTimeString() }, ...previous].slice(0, 24))
  }, [device.type, dmmRunning, liveValue, liveOverload, liveReadAt])

  if (device.type === 'matrix') {
    const relays = device.state.relays
    return <InstrumentChassis device={device} error="">
      <StatusLine label="Last relay readback (K1 first)" value={typeof relays === 'string' ? relays : 'Pending'} />
    </InstrumentChassis>
  }

  if (device.type === 'fgen') {
    const activeChannel = (device.state.channels as Record<string, Payload> | undefined)?.[String(fgenChannel)]
    const outputOn = Boolean(activeChannel?.channel_output_enabled ?? device.state.channel_output_enabled ?? device.state.output_enabled)
    const applyFgen = () => run(() => send(`${api}/configure`, 'POST', {
      channel: fgenChannel, function: fgenFunction, freq_hz: frequency, vpp: amplitude,
      offset_v: offset, phase_deg: phase, duty_cycle: duty, load,
    }), () => setSettingsDirty(false))
    return <InstrumentChassis device={device} error={error} dialog={issueDialog}>
      <div className="instrument-display fgen-display">
        <div className="device-screen-heading"><span>33522B · TRUEFORM</span><span>{`CH${fgenChannel}`} · {fgenFunction}</span><span className={outputOn ? 'screen-on' : 'screen-off'}>OUTPUT {outputOn ? 'ON' : 'OFF'}</span></div>
        <svg className="fgen-waveform" viewBox="0 0 900 260" role="img" aria-label={`${fgenFunction} waveform preview`}>
          <defs><pattern id="fgen-grid" width="90" height="43.33" patternUnits="userSpaceOnUse"><path d="M 90 0 L 0 0 0 43.33" fill="none" stroke="#344254" strokeWidth="1" /></pattern><filter id="trace-glow"><feGaussianBlur stdDeviation="3" result="blur" /><feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge></filter></defs>
          <rect width="900" height="260" fill="url(#fgen-grid)" />
          <path d={waveformPath} fill="none" stroke="#56e2ad" strokeWidth="3" filter="url(#trace-glow)" />
          <line x1="0" x2="900" y1="130" y2="130" stroke="#6a788c" strokeOpacity=".5" strokeDasharray="5 7" />
        </svg>
        <div className="fgen-screen-readouts">
          <ScreenReadout label="Frequency" value={fgenFunction === 'DC' || fgenFunction === 'NOIS' ? '—' : `${number(frequency)} Hz`} />
          <ScreenReadout label="Amplitude" value={`${number(amplitude)} Vpp`} />
          <ScreenReadout label="DC Offset" value={`${number(offset)} V`} />
          <ScreenReadout label="Phase / Duty" value={`${number(phase)}° / ${number(duty)}%`} />
        </div>
        <div className="device-screen-footer"><span>REMOTE</span><span>LOAD · {load === 'INF' ? 'HIGH-Z' : '50 Ω'}</span><span>CH1 + CH2 OUTPUTS</span></div>
      </div>
      <div className="device-control-grid fgen-control-grid">
        <section className="device-control-section fgen-main-settings">
          <SectionHeading title="Waveform & Output" tag="DUAL CHANNEL" />
          <div className="device-toolbar-row">
            <ChoiceGroup label="Channel" value={String(fgenChannel)} choices={['1', '2']} onChange={(value) => setFgenChannel(Number(value) as 1 | 2)} />
            <button className={`illuminated-control ${outputOn ? 'active-green' : ''}`} disabled={busy} onClick={() => void run(() => send(`${api}/output`, 'POST', { channel: fgenChannel, enabled: !outputOn }))}><Power size={15} /> OUTPUT {outputOn ? 'ON' : 'OFF'}</button>
            <label className="instrument-field">Waveform<select value={fgenFunction} onChange={(event) => { setFgenFunction(event.target.value as FgenFunction); setSettingsDirty(true) }}>
              <option value="SIN">Sine</option><option value="SQU">Square</option><option value="RAMP">Ramp</option><option value="PULS">Pulse</option><option value="NOIS">Noise</option><option value="DC">DC</option>
            </select></label>
          </div>
          <div className="instrument-knob-row">
            <RotaryKnob editable label="Frequency" value={frequency} min={0.1} max={20_000_000} step={10} accent="#56e2ad" format={(value) => `${number(value)} Hz`} onChange={editNumber(setFrequency)} />
            <RotaryKnob editable label="Amplitude · Vpp" value={amplitude} min={0.02} max={5} step={0.01} accent="#8bd5ff" format={(value) => `${number(value)} Vpp`} onChange={editNumber(setAmplitude)} />
            <RotaryKnob editable label="DC Offset" value={offset} min={-2.5} max={2.5} step={0.01} accent="#ffc777" format={(value) => `${number(value)} V`} onChange={editNumber(setOffset)} />
            <RotaryKnob editable label="Phase" value={phase} min={0} max={360} step={1} accent="#c7a6ff" format={(value) => `${number(value)}°`} onChange={editNumber(setPhase)} />
            <RotaryKnob editable label={fgenFunction === 'RAMP' ? 'Symmetry' : 'Duty Cycle'} value={duty} min={1} max={99} step={1} accent="#ff8bac" format={(value) => `${number(value)}%`} onChange={editNumber(setDuty)} />
          </div>
          <div className="device-toolbar-row device-settings-footer">
            <label className="instrument-field">Load<select value={load} onChange={(event) => { setLoad(event.target.value); setSettingsDirty(true) }}><option value="INF">High-Z / INF</option><option value="50">50 Ω</option></select></label>
            <button className="instrument-action accent-action" disabled={busy} onClick={() => void applyFgen()}><Settings2 size={14} /> APPLY SETTINGS</button>
            <button className="instrument-action" disabled={busy} onClick={() => void run(() => send(`${api}/state?channel=${fgenChannel}`, 'GET'), () => setSettingsDirty(false))}><RefreshCw size={14} /> SYNC</button>
          </div>
        </section>
        <section className="device-control-section instrument-details">
          <SectionHeading title="Channel State" tag={`CH${fgenChannel}`} />
          <div className="hardware-status-list"><StatusLine label="Function" value={String(device.state.function ?? fgenFunction)} /><StatusLine label="Output" value={outputOn ? 'ON' : 'OFF'} tone={outputOn ? 'ok' : undefined} /><StatusLine label="Load" value={load === 'INF' ? 'High-Z' : '50 Ω'} /><StatusLine label="Remote" value="REMOTE" /></div>
          <p className="instrument-hint">Settings are applied with the channel output disabled. Enable output only after verifying the connected load.</p>
        </section>
      </div>
    </InstrumentChassis>
  }

  if (device.type === 'psu') {
    const output = Boolean(device.state.output_enabled)
    const measuredVoltage = Number(device.state.measured_voltage_v ?? 0)
    const measuredCurrent = Number(device.state.measured_current_a ?? 0)
    return <InstrumentChassis device={device} error={error} dialog={issueDialog}>
      <div className="instrument-display psu-display">
        <div className="device-screen-heading"><span>E36103B · DC POWER</span><span className={output ? 'screen-on' : 'screen-off'}>OUTPUT {output ? 'ON' : 'OFF'}</span><span>{String(device.state.regulation ?? 'CV')}</span></div>
        <div className="psu-screen-measurements"><div><span>VOLTAGE</span><strong>{output ? number(measuredVoltage) : '0.000'}</strong><i>V</i></div><div><span>CURRENT</span><strong>{output ? number(measuredCurrent) : '0.000'}</strong><i>A</i></div><div><span>POWER</span><strong>{output ? number(Number(device.state.power_w ?? measuredVoltage * measuredCurrent)) : '0.000'}</strong><i>W</i></div></div>
        <div className="psu-setline">SET: <b>{number(voltage)} V</b><span>:</span><b>{number(current)} A</b></div>
        <div className="psu-status-indicators"><span className={String(device.state.regulation ?? 'CV') === 'CV' ? 'indicator-lit' : ''}>CV</span><span className={String(device.state.regulation) === 'CC' ? 'indicator-lit' : ''}>CC</span><span className={ovpEnabled ? 'indicator-lit' : ''}>OVP</span><span className={ocpEnabled ? 'indicator-lit' : ''}>OCP</span><span className={device.state.remote ? 'indicator-lit' : ''}>RMT</span><span className={device.state.locked ? 'indicator-lit' : ''}>LCK</span><span className={device.state.error_active ? 'indicator-error' : ''}>ERR</span></div>
        <div className="device-screen-footer"><span>OUTPUT {output ? 'ENABLED' : 'DISABLED'}</span><span>{String(device.state.terminal ?? 'FRONT')} TERMINALS</span><span>+ RED · − BLACK · +S / −S SENSE</span></div>
      </div>
      <div className="device-control-grid psu-control-grid">
        <section className="device-control-section psu-setpoints">
          <SectionHeading title="Output & Setpoints" tag="E36103B" />
          <div className="device-toolbar-row"><button className={`illuminated-control ${output ? 'active-green' : ''}`} disabled={busy} onClick={() => void run(() => send(`${api}/output`, 'POST', { enabled: !output }))}><Power size={15} /> OUTPUT {output ? 'ON' : 'OFF'}</button><button className="instrument-action" disabled={busy} onClick={() => void run(() => send(`${api}/measure`, 'GET'))}><RefreshCw size={14} /> MEASURE</button><span className="terminal-reference"><i className="terminal-red" /> + <i className="terminal-black" /> − <b>+S</b> / <b>−S</b></span></div>
          <div className="instrument-knob-row psu-knobs">
            <RotaryKnob editable label="Voltage Setpoint" value={voltage} min={0} max={12} step={0.01} accent="#ffca6b" format={(value) => `${number(value)} V`} onChange={editNumber(setVoltage)} />
            <RotaryKnob editable label="Current Limit" value={current} min={0} max={1} step={0.01} accent="#79cfff" format={(value) => `${number(value)} A`} onChange={editNumber(setCurrent)} />
          </div>
          <div className="device-toolbar-row psu-numeric-settings"><label className="instrument-field">Voltage numeric setpoint · V<input type="number" min="0" max="12" step="0.01" value={voltage} onChange={(event) => { setVoltage(Number(event.target.value)); setSettingsDirty(true) }} /></label><label className="instrument-field">Current limit numeric · A<input type="number" min="0" max="1" step="0.01" value={current} onChange={(event) => { setCurrent(Number(event.target.value)); setSettingsDirty(true) }} /></label></div>
          {psuOverLimits.length > 0 && <p className="instrument-hint">Instrument settings are above the bench limits ({psuOverLimits.join(', ')}). The form shows in-limit values: press APPLY OUTPUT SETTINGS before turning the output on.</p>}
          <div className="device-toolbar-row device-settings-footer"><button className="instrument-action accent-action" disabled={busy} onClick={() => void run(() => send(`${api}/configure`, 'POST', { voltage_v: voltage, current_limit_a: current, ovp_enabled: ovpEnabled, ovp_level_v: ovpLevel, ocp_enabled: ocpEnabled }), () => setSettingsDirty(false))}><Settings2 size={14} /> APPLY OUTPUT SETTINGS</button><button className="instrument-action" disabled={busy} onClick={() => void run(() => send(`${api}/state`, 'GET'), () => setSettingsDirty(false))}><RefreshCw size={14} /> SYNC</button></div>
        </section>
        <section className="device-control-section protection-panel">
          <SectionHeading title="Protection" tag="SAFETY" />
          <label className="toggle-setting"><span>OVP · limit {number(ovpLevel)} V</span><input type="checkbox" checked={ovpEnabled} onChange={(event) => { setOvpEnabled(event.target.checked); setSettingsDirty(true) }} /><i /></label>
          <label className="instrument-field">OVP Threshold · V<input type="number" min="0.1" max="12" step="0.1" value={ovpLevel} onChange={(event) => { setOvpLevel(Number(event.target.value)); setSettingsDirty(true) }} /></label>
          <label className="toggle-setting"><span>OCP Protection</span><input type="checkbox" checked={ocpEnabled} onChange={(event) => { setOcpEnabled(event.target.checked); setSettingsDirty(true) }} /><i /></label>
          <button className="instrument-action warning-action" disabled={busy} onClick={() => void run(() => send(`${api}/protection`, 'POST', { ovp_enabled: ovpEnabled, ovp_level_v: ovpLevel, ocp_enabled: ocpEnabled }), () => setSettingsDirty(false))}><ShieldAlert size={14} /> APPLY PROTECTION</button>
          <button className="instrument-action" disabled={busy} onClick={() => void run(() => send(`${api}/clear-error`, 'POST', {}))}><Zap size={14} /> CLEAR ERROR / TRIP</button>
        </section>
      </div>
    </InstrumentChassis>
  }

  const modeName = dmmFunction === 'DCV' ? 'DC Voltage' : 'Resistance 2-Wire'
  const dmmUnits = dmmFunction === 'DCV' ? 'V' : 'Ω'
  const maxValue = dmmFunction === 'DCV' ? 100 : 1_000_000
  return <InstrumentChassis device={device} error={error} dialog={issueDialog}>
    <div className="instrument-display dmm-display">
      <div className="device-screen-heading"><span>34461A · TRUEVOLT · 6½ DIGIT</span><span>{modeName.toUpperCase()}</span><span className={dmmRunning ? 'screen-on' : 'screen-off'}>{triggerMode === 'HOLD' ? 'HOLD' : triggerMode === 'SINGLE' ? 'SINGLE TRIGGER' : dmmRunning ? 'AUTO TRIGGER' : 'STOPPED'}</span></div>
      <div className="dmm-screen-readout"><span>{dmmValue == null ? (dmmOverload ? 'OVERLOAD' : 'No signal') : number(dmmValue)}</span><i>{dmmValue == null ? '' : dmmUnits}</i></div>
      <div className="dmm-screen-footer"><span>RANGE · {dmmRange === 'AUTO' ? 'AUTO' : `${number(Number(dmmRange))} ${dmmUnits}`}</span><span>APERTURE · {number(nplc)} NPLC</span><span>AUTO ZERO · {autoZero ? 'ON' : 'OFF'}</span><span>INPUT Z · {dmmFunction === 'DCV' ? '10 MΩ' : '2-WIRE'}</span></div>
    </div>
    <div className="dmm-trend-section">
      <SectionHeading title="Recent Readings" tag={`${history.length} SAMPLES`} />
      <div className="dmm-trend" aria-label="Recent measurement readings">{history.length ? history.map((item, index) => <div key={`${item.time}-${index}`} title={`${item.time}: ${number(item.value)} ${dmmUnits}`} style={{ height: `${Math.max(8, Math.min(100, 50 + (item.value / maxValue) * 45))}%` }} />) : <span>No readings captured yet</span>}</div>
    </div>
    <div className="device-control-grid dmm-control-grid">
      <section className="device-control-section">
        <SectionHeading title="Measurement Setup" tag="SAFE MODES ONLY" />
        <div className="device-toolbar-row"><label className="instrument-field">Measurement Mode<select value={dmmFunction} onChange={(event) => { setDmmFunction(event.target.value as 'DCV' | 'RES'); setDmmRange('AUTO'); setSettingsDirty(true) }}><option value="DCV">DC Voltage · DCV</option><option value="RES">Resistance · Ω 2W</option></select></label><label className="instrument-field">Range<select value={dmmRange} onChange={(event) => { setDmmRange(event.target.value); setSettingsDirty(true) }}><option value="AUTO">Auto Range</option>{(dmmFunction === 'DCV' ? [0.1, 1, 10, 100] : [100, 1000, 10000, 100000, 1000000]).map((range) => <option key={range} value={range}>{number(range)} {dmmUnits}</option>)}</select></label><label className="instrument-field">NPLC / Aperture<select value={nplc} onChange={(event) => { setNplc(Number(event.target.value)); setSettingsDirty(true) }}>{[0.02, 0.2, 1, 10, 100].map((value) => <option key={value} value={value}>{value} PLC</option>)}</select></label></div>
        <div className="device-toolbar-row"><label className="instrument-field">Trigger<select value={triggerMode} onChange={(event) => { setTriggerMode(event.target.value as 'AUTO' | 'SINGLE' | 'HOLD'); setSettingsDirty(true) }}><option value="AUTO">Auto Trigger</option><option value="SINGLE">Single</option><option value="HOLD">Hold</option></select></label><label className="toggle-setting"><span>Auto Zero</span><input type="checkbox" checked={autoZero} onChange={(event) => { setAutoZero(event.target.checked); setSettingsDirty(true) }} /><i /></label><label className="toggle-setting"><span>Null / Relative</span><input type="checkbox" checked={nullEnabled} onChange={(event) => { setNullEnabled(event.target.checked); setSettingsDirty(true) }} /><i /></label><label className="instrument-field null-offset">Null Offset<input type="number" min="-100" max="100" step="any" value={nullOffset} onChange={(event) => { setNullOffset(Number(event.target.value)); setSettingsDirty(true) }} /></label></div>
        <div className="device-toolbar-row device-settings-footer"><button className="instrument-action accent-action" disabled={busy} onClick={() => void run(() => send(`${api}/configure`, 'POST', { function: dmmFunction, range_value: dmmRange === 'AUTO' ? 'AUTO' : Number(dmmRange), nplc, auto_zero: autoZero, null_enabled: nullEnabled, null_offset: nullOffset, trigger_mode: triggerMode }), () => setSettingsDirty(false))}><Settings2 size={14} /> APPLY CONFIGURATION</button><button className="illuminated-control active-green" disabled={busy} onClick={() => void readDmm()}><Activity size={14} /> SINGLE</button><button className={`illuminated-control ${dmmRunning ? 'active-green' : ''}`} disabled={busy} onClick={() => void run(() => send(`${api}/run`, 'POST', { running: !dmmRunning }))}><Power size={14} /> {dmmRunning ? 'RUNNING' : 'RUN / STOP'}</button><button className="instrument-action" disabled={busy} onClick={() => void run(() => send(`${api}/state`, 'GET'), () => setSettingsDirty(false))}><RefreshCw size={14} /> SYNC</button></div>
        <div className="safety-reminder"><ShieldAlert size={14} /><span>SAFE INPUTS ONLY · voltage and Ω modes. Keep the <b>3A</b> and <b>10A</b> current jacks empty.</span></div>
      </section>
      <section className="device-control-section dmm-status-panel"><SectionHeading title="Instrument Status" tag="34461A" /><div className="hardware-status-list"><StatusLine label="Mode" value={modeName} /><StatusLine label="Trigger" value={triggerMode} /><StatusLine label="Auto Zero" value={autoZero ? 'ON' : 'OFF'} /><StatusLine label="Null" value={nullEnabled ? `${number(nullOffset)} V REL` : 'OFF'} /><StatusLine label="Read State" value={dmmRunning ? 'CONTINUOUS' : 'IDLE'} /></div></section>
    </div>
    {dmmRunning && <div className="polling-label"><span className="status-dot bg-emerald-400" />Continuous readings active · 1 s interval</div>}
  </InstrumentChassis>
}

function InstrumentChassis({ device, children, error, dialog }: { device: DeviceSnapshot; children: ReactNode; error: string; dialog?: ReactNode }) {
  return <section className="instrument-chassis panel-shell">
    <div className="instrument-chassis-header"><div><div className="eyebrow">{device.type === 'matrix' ? 'Relay controller' : 'Keysight instrument console'} · {device.backend}</div><h2><Activity size={17} />{device.model}</h2><code>{device.device_id} · {device.identity ?? 'Identity pending'}</code></div><span className={`aux-status ${device.connected ? 'online' : 'offline'}`}><i />{device.connected ? 'ONLINE' : 'OFFLINE'}</span></div>
    <div className="instrument-chassis-content">{children}</div>
    {error && <p className="aux-error" role="alert">{error}</p>}
    {dialog}
    {device.error && <p className="aux-error" role="status">{device.error}</p>}
  </section>
}

function ScreenReadout({ label, value }: { label: string; value: string }) {
  return <div><span>{label}</span><b>{value}</b></div>
}

function SectionHeading({ title, tag }: { title: string; tag: string }) {
  return <div className="device-section-heading"><h3>{title}</h3><span>{tag}</span></div>
}

function StatusLine({ label, value, tone }: { label: string; value: string; tone?: 'ok' }) {
  return <div className="hardware-status-line"><span>{label}</span><b className={tone === 'ok' ? 'text-emerald-300' : ''}>{value}</b></div>
}

function ChoiceGroup({ label, value, choices, onChange }: { label: string; value: string; choices: string[]; onChange: (value: string) => void }) {
  return <div className="choice-group"><span>{label}</span><div>{choices.map((choice) => <button key={choice} className={value === choice ? 'selected' : ''} onClick={() => onChange(choice)}>{choice}</button>)}</div></div>
}

function waveformPoints(functionName: FgenFunction, duty: number, frequency: number,
                        amplitude: number, offset: number, phase: number) {
  const cycles = Math.max(1, Math.min(8, Math.log10(Math.max(frequency, 0.1)) + 1))
  const phaseOffset = phase / 360
  const center = Math.max(25, Math.min(235, 130 - offset * 30))
  const scale = Math.min(82, Math.max(4, amplitude * 34))
  const points = Array.from({ length: 361 }, (_, index) => {
    const phaseValue = (index / 360 * cycles + phaseOffset) % 1
    let signal: number
    if (functionName === 'SQU' || functionName === 'PULS') signal = phaseValue < duty / 100 ? -0.72 : 0.72
    else if (functionName === 'RAMP') signal = 0.72 - phaseValue * 1.44
    else if (functionName === 'DC') signal = 0
    else if (functionName === 'NOIS') signal = Math.sin(index * 12.9898) * 0.35 + Math.cos(index * 4.123) * 0.27
    else signal = Math.sin(phaseValue * Math.PI * 2) * 0.72
    const x = index / 360 * 900
    const y = Math.max(8, Math.min(252, center - signal * scale))
    return `${index === 0 ? 'M' : 'L'} ${x.toFixed(1)} ${y.toFixed(1)}`
  })
  return points.join(' ')
}

function number(value: unknown) {
  const numeric = Number(value)
  return Number.isFinite(numeric) ? numeric.toLocaleString(undefined, { maximumFractionDigits: 6 }) : '—'
}
