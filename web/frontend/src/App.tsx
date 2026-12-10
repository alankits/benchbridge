import { useCallback, useEffect, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import {
  Activity, ArrowUpRight, Bot, Check, ChevronDown, CircleHelp,
  LoaderCircle, LogOut, MessageSquareText,
  RotateCcw, Send, ShieldCheck, TerminalSquare,
  OctagonX,
} from 'lucide-react'
import ScopeControls, { measurementLabel, type ActiveMeasurement } from './instrument/ScopeControls'
import ScopeDisplay from './instrument/ScopeDisplay'
import MultiInstrumentPanel from './instrument/MultiInstrumentPanel'
import SafetyGuidePanel from './instrument/SafetyGuidePanel'
import SimPartControl from './instrument/SimPartControl'
import { formatMeasurementValue, type LocalCommand, type ScopeState } from './instrument/scopeModel'
import type { Session } from './login/LoginPage'
import { useInstrumentSync, type DeviceSnapshot } from './instrument/useInstrumentSync'
import { scopeApi, type MeasurementQuantity, type ScopeCommand } from './instrument/scopeApi'

type BenchStatus = {
  backend: 'sim' | 'hardware'
  model: string
  identity: string
  limits: Record<string, unknown>
}
type ToolCall = {
  call_id: number | null
  tool: string
  args: Record<string, unknown>
  status: string
  result: unknown
}
type Measurement = {
  id: number
  call_id: number
  instrument_id: string
  quantity: string
  value: number | null
  unit: string
  settings_json: string
}
type AuditCall = {
  call_id: number
  timestamp: string
  tool: string
  device_id: string
  source?: string
  status: string
  duration_ms: number
  arguments_json: string
  refusal_reason?: string | null
}
type Telemetry = {
  calls: AuditCall[]
  measurements: Measurement[]
  latest_screenshot: { url: string; path: string; call_id: number; sha256: string } | null
}
type ChatMessage = {
  id: number
  role: 'user' | 'assistant'
  text: string
  calls?: ToolCall[]
  citation?: { passed: boolean; details: string }
}
type ChatResponse = {
  reply: string
  tool_calls: ToolCall[]
  citation_check: { passed: boolean; details: string }
  latest_screenshot: string | null
}

const initialMessage: ChatMessage = {
  id: 1,
  role: 'assistant',
  text: 'Bench is ready. Ask me to characterize a channel, capture a trace, or inspect a measurement. I’ll use the connected scope tools and attach call IDs to the report.',
}
const quickPrompts = [
  'Characterise CH1',
  'Take a screenshot',
  'Test safety refusal (CH9)',
  'Auto Scale & characterise CH1',
  'Set Gen Out: 2 kHz, 2 Vpp sine',
]

function displayInstrument(identity?: string) {
  if (!identity) return 'Scope connecting…'
  const parts = identity.split(',')
  const model = parts[1]?.trim() || 'Oscilloscope'
  const serial = parts[2]?.trim() || 'Unknown serial'
  return `${model} · ${serial}`
}

function formatTime(value?: string) {
  if (!value) return '—'
  const date = new Date(value.endsWith('Z') ? value : `${value}Z`)
  return Number.isNaN(date.getTime()) ? value : date.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' })
}

function ToolPill({ call }: { call: ToolCall }) {
  const ok = call.status === 'ok'
  const statusClass = ok ? 'text-emerald-300 bg-emerald-400/10 border-emerald-400/20' : call.status === 'refused' ? 'text-rose-300 bg-rose-400/10 border-rose-400/20' : 'text-amber-300 bg-amber-400/10 border-amber-400/20'
  return (
    <details className="tool-pill group">
      <summary>
        <TerminalSquare size={13} className="text-slate-500" />
        <span className="font-mono text-[11px] text-slate-300">{call.tool}</span>
        {call.call_id != null && <span className="call-id">#{call.call_id}</span>}
        <span className={`rounded-full border px-1.5 py-0.5 text-[9px] uppercase tracking-[.12em] ${statusClass}`}>{call.status}</span>
        <ChevronDown size={12} className="ml-auto text-slate-600 transition group-open:rotate-180" />
      </summary>
      <div className="tool-detail">
        <div><span>Arguments</span><pre>{JSON.stringify(call.args, null, 2)}</pre></div>
        <div><span>Result</span><pre>{JSON.stringify(call.result, null, 2)}</pre></div>
      </div>
    </details>
  )
}

function App({ session, onLogout }: { session: Session; onLogout: () => void }) {
  const [status, setStatus] = useState<BenchStatus | null>(null)
  const [telemetry, setTelemetry] = useState<Telemetry>({ calls: [], measurements: [], latest_screenshot: null })
  const [messages, setMessages] = useState<ChatMessage[]>([initialMessage])
  const [draft, setDraft] = useState('')
  const [busy, setBusy] = useState(false)
  const [expandedImage, setExpandedImage] = useState(false)
  const [lastScreenshot, setLastScreenshot] = useState<string | null>(null)
  const [selectedDeviceId, setSelectedDeviceId] = useState('scope')
  const [screenshotTime, setScreenshotTime] = useState<string | undefined>()
  const [pollingEnabled, setPollingEnabled] = useState(false)
  const [activeMeasurements, setActiveMeasurements] = useState<ActiveMeasurement[]>([])
  const [drawer, setDrawer] = useState<'chat' | 'audit' | 'guide' | null>(null)
  const instrument = useInstrumentSync(pollingEnabled)
  const updateScreenshot = useCallback((url: string) => {
    setLastScreenshot(url)
    setScreenshotTime(new Date().toISOString())
  }, [])
  const scopeState = instrument.state
  const localPending = instrument.pending
  const [debouncePending, setDebouncePending] = useState(false)
  const [lastLocalCommand, setLastLocalCommand] = useState<LocalCommand | null>(null)
  const endRef = useRef<HTMLDivElement>(null)
  const textareaRef = useRef<HTMLTextAreaElement>(null)
  const controlTimerRef = useRef<number | null>(null)
  const debouncedCommandRef = useRef<{ command: LocalCommand; update: (current: ScopeState) => ScopeState } | null>(null)

  const mutateScope = (command: LocalCommand, update: (current: ScopeState) => ScopeState, continuous = false) => {
    instrument.optimistic(update)
    setLastLocalCommand(command)
    const send = (queued: LocalCommand) => void instrument.execute(queued as ScopeCommand)
    if (controlTimerRef.current != null) window.clearTimeout(controlTimerRef.current)
    if (continuous) {
      debouncedCommandRef.current = { command, update }
      setDebouncePending(true)
      controlTimerRef.current = window.setTimeout(() => {
        const queued = debouncedCommandRef.current
        debouncedCommandRef.current = null
        setDebouncePending(false)
        if (queued) send(queued.command)
      }, 140)
    } else {
      debouncedCommandRef.current = null
      setDebouncePending(false)
      send(command)
    }
  }

  const refreshTelemetry = useCallback(async () => {
    try {
      const response = await fetch('/api/telemetry')
      if (response.ok) setTelemetry(await response.json())
    } catch { /* The API may be starting; the header reflects its next successful poll. */ }
  }, [])

  const refreshDevices = useCallback(async () => {
    try {
      const response = await fetch('/api/v1/devices')
      if (!response.ok) return
      const payload = await response.json() as { devices?: DeviceSnapshot[] }
      if (payload.devices) instrument.setDevices(payload.devices)
    } catch { /* Keep the latest registry state while the API reconnects. */ }
  }, [instrument.setDevices])

  useEffect(() => {
    let active = true
    const load = async () => {
      try {
        const response = await fetch('/api/status')
        if (!response.ok) throw new Error('API offline')
        const value = await response.json()
        if (active) setStatus(value)
      } catch {
        if (active) setStatus(null)
      }
      await refreshTelemetry()
      await refreshDevices()
    }
    void load()
    const interval = window.setInterval(() => { void load() }, 4000)
    return () => { active = false; window.clearInterval(interval) }
  }, [refreshDevices, refreshTelemetry])

  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }) }, [messages, busy])
  useEffect(() => () => { if (controlTimerRef.current != null) window.clearTimeout(controlTimerRef.current) }, [])

  const screenshot = lastScreenshot
  const selectedDevice = instrument.devices.find((device) => device.device_id === selectedDeviceId) ?? instrument.devices[0]
  const selectedOnline = selectedDevice?.type === 'oscilloscope'
    ? instrument.instrumentOnline ?? selectedDevice.connected
    : selectedDevice?.connected === true
  const instrumentStatus = selectedOnline == null ? 'CONNECTING' : selectedOnline ? 'ONLINE' : 'OFFLINE'
  const addMeasurement = async (channel: number, quantity: MeasurementQuantity) => {
    try {
      const response = await scopeApi.measure(channel, quantity)
      if (response.status !== 'ok' || !response.data) throw new Error(response.reason ?? 'Measurement failed')
      setActiveMeasurements((current) => {
        const next = [...current]
        const existing = next.findIndex((item) => item.channel === channel && item.quantity === quantity)
        const measurement = { channel, quantity, value: response.data!.value, unit: response.data!.unit }
        if (existing >= 0) next[existing] = measurement
        else if (next.length < 4) next.push(measurement)
        return next
      })
      void refreshTelemetry()
    } catch (error) {
      instrument.showError(error instanceof Error ? error.message : 'Measurement failed')
    }
  }

  const clearMeasurements = async () => {
    try {
      const response = await scopeApi.clearMeasurements()
      if (response.status !== 'ok') throw new Error(response.reason ?? 'Could not clear measurements')
      setActiveMeasurements([])
      void refreshTelemetry()
    } catch (error) {
      instrument.showError(error instanceof Error ? error.message : 'Could not clear measurements')
    }
  }

  const [allOffBusy, setAllOffBusy] = useState(false)
  const allOff = async () => {
    setAllOffBusy(true)
    try {
      const response = await fetch('/api/v1/bench/all_off', { method: 'POST' })
      if (!response.ok) {
        const body = await response.json().catch(() => ({}))
        window.alert(`ALL OFF failed: ${body.detail ?? response.statusText}. Turn the outputs off at the instruments.`)
      }
    } catch {
      window.alert('ALL OFF could not reach the bench server. Turn the outputs off at the instruments.')
    } finally {
      setAllOffBusy(false)
    }
  }

  const sendMessage = async (value = draft) => {
    const message = value.trim()
    if (!message || busy) return
    setDraft('')
    if (textareaRef.current) textareaRef.current.style.height = 'auto'
    setMessages((current) => [...current, { id: Date.now(), role: 'user', text: message }])
    setBusy(true)
    try {
      const response = await fetch('/api/chat', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ message }),
      })
      if (!response.ok) {
        const errorBody = await response.json().catch(() => null) as { error?: { message?: string }; detail?: string } | null
        throw new Error(errorBody?.error?.message ?? errorBody?.detail ?? `Request failed (${response.status})`)
      }
      const result = await response.json() as ChatResponse
      setMessages((current) => [...current, {
        id: Date.now() + 1, role: 'assistant', text: result.reply,
        calls: result.tool_calls, citation: result.citation_check,
      }])
      if (result.latest_screenshot) setLastScreenshot(result.latest_screenshot)
      void refreshTelemetry()
    } catch (error) {
      setMessages((current) => [...current, {
        id: Date.now() + 1, role: 'assistant',
        text: `Connection error: ${error instanceof Error ? error.message : 'Unable to reach BenchBridge API.'}`,
      }])
      instrument.showError(error instanceof Error ? error.message : 'Unable to reach BenchBridge API.')
    } finally {
      setBusy(false)
    }
  }

  const resetChat = async () => {
    try { await fetch('/api/reset', { method: 'POST' }) } catch { /* Reset locally even if the API is unavailable. */ }
    setMessages([{ ...initialMessage, id: Date.now() }])
    setLastScreenshot(null)
  }

  const onInput = (event: React.ChangeEvent<HTMLTextAreaElement>) => {
    setDraft(event.target.value)
    event.target.style.height = 'auto'
    event.target.style.height = `${Math.min(event.target.scrollHeight, 140)}px`
  }

  return (
    <main className="bench-console min-h-screen bg-[#0b0e13] text-slate-100">
      <header className="topbar">
        <div className="header-left flex min-w-0 items-center gap-3">
          <div className="brand-mark"><Activity size={19} strokeWidth={2.2} /></div>
          <div className="min-w-0">
            <h1 className="text-[15px] font-semibold tracking-tight">BenchBridge</h1>
            <p className="mt-0.5 truncate text-[10px] text-slate-500">Phase 6 instrument bench</p>
          </div>
          <label className="instrument-selector" title="Select an instrument">
            <span>INSTRUMENT</span>
            <select value={selectedDevice?.device_id ?? selectedDeviceId} onChange={(event) => {
              const nextId = event.target.value
              setSelectedDeviceId(nextId)
              if (instrument.devices.find((device) => device.device_id === nextId)?.type !== 'oscilloscope') setPollingEnabled(false)
            }}>
              {instrument.devices.map((device) => <option value={device.device_id} key={device.device_id}>{device.model} - {device.device_id}</option>)}
            </select>
          </label>
          <div className="connection-pill">
            <span className={`status-dot ${selectedOnline === true ? 'bg-emerald-400 shadow-[0_0_9px_#34d399]' : selectedOnline === false ? 'bg-rose-400' : 'bg-amber-400'}`} />
            <span className="font-mono text-[10px] font-semibold tracking-[.12em]">{instrumentStatus}</span>
            <span className="hidden h-3 w-px bg-slate-700 sm:block" />
            <span className="hidden max-w-[205px] truncate text-[10px] text-slate-400 sm:inline">{selectedDevice?.identity ? displayInstrument(selectedDevice.identity) : selectedDevice?.model ?? (status ? displayInstrument(status.identity) : 'Bench instruments')}</span>
          </div>
        </div>
        <div className="header-actions flex items-center gap-2.5 sm:gap-3">
          <div className="model-badge"><Bot size={13} /><span>{status?.model ?? '—'}</span></div>
          <button className="reset-button all-off-button" disabled={allOffBusy} onClick={() => void allOff()} title="Turn every source output off: PSU, function generator CH1 and CH2, scope Gen Out"><OctagonX size={14} /><span>{allOffBusy ? 'Turning off…' : 'ALL OFF'}</span></button>
          <button className="reset-button" onClick={() => void resetChat()} title="Reset chat"><RotateCcw size={14} /><span className="hidden sm:inline">Reset chat</span></button>
          <div className="header-segmented">
            <button className={drawer === 'chat' ? 'active' : ''} onClick={() => setDrawer(drawer === 'chat' ? null : 'chat')}><MessageSquareText size={13} /> Bench Chat</button>
            <button className={drawer === 'audit' ? 'active' : ''} onClick={() => setDrawer(drawer === 'audit' ? null : 'audit')}><TerminalSquare size={13} /> Audit Log</button>
            <button className={drawer === 'guide' ? 'active' : ''} onClick={() => setDrawer(drawer === 'guide' ? null : 'guide')}><ShieldCheck size={13} /> Issues &amp; Interlocks</button>
          </div>
          {session.role === 'admin' && <SimPartControl />}
          <div className="user-chip" title={`Signed in as ${session.username} (${session.role === 'admin' ? 'Admin' : 'Student'})`}>
            <span className="user-avatar">{session.username.slice(0, 1).toUpperCase()}</span>
            <span className="hidden flex-col leading-tight 2xl:flex"><span className="user-name">{session.username}</span><span className="user-role">{session.role === 'admin' ? 'Admin' : 'Student'}</span></span>
          </div>
          <button className="reset-button logout-button" onClick={onLogout} title="Log out"><LogOut size={14} /><span className="hidden 2xl:inline">Log out</span></button>
        </div>
      </header>

      {drawer === 'guide' ? <SafetyGuidePanel /> : <div className={`workspace ${selectedDevice?.type !== 'oscilloscope' ? 'auxiliary-workspace' : ''}`}>
        {selectedDevice?.type === 'oscilloscope' && <ScopeControls state={scopeState} mutate={mutateScope} pending={localPending || debouncePending} measurements={activeMeasurements} onAddMeasurement={addMeasurement} onClearMeasurements={clearMeasurements} />}

        <div className="instrument-main">
          {selectedDevice?.type === 'oscilloscope' ? <>
            <ScopeDisplay state={scopeState} screenshot={screenshot} screenshotTime={screenshotTime} onExpand={() => setExpandedImage(true)}
              waveform={instrument.waveform} pending={localPending} connected={instrument.instrumentOnline === true}
              pollingEnabled={pollingEnabled} onTogglePolling={() => setPollingEnabled((enabled) => !enabled)}
              onRefreshNow={() => { setScreenshotTime(new Date().toISOString()); void instrument.refreshNow() }}
              onSyncScope={() => { void instrument.reloadState(true).catch((error) => instrument.showError(error instanceof Error ? error.message : 'Scope sync failed')) }}
              setScreenshot={updateScreenshot} onSavePng={() => { void scopeApi.screenshot().then((result) => { if (result.data?.url) { updateScreenshot(result.data.url); void refreshTelemetry() } }).catch((error) => instrument.showError(error instanceof Error ? error.message : 'Screenshot save failed')) }} />
            <section className="metrics-section portal-metrics">
              <div className="section-title"><div><div className="eyebrow">Active scope readouts</div><h2>Measurements</h2></div><span className="mono-label">{activeMeasurements.length} / 4</span></div>
              <div className="metric-grid">
                {Array.from({ length: 4 }, (_, index) => {
                  const measurement = activeMeasurements[index]
                  return <div className={`metric-card ${measurement ? '' : 'metric-empty'}`} key={measurement ? `${measurement.channel}:${measurement.quantity}` : `empty-${index}`}>
                    <div className="metric-label">{measurement ? measurementLabel(measurement.quantity, measurement.channel) : 'No measurement'}</div>
                    <div className="metric-value">{measurement ? formatMeasurementValue(measurement.value) : '—'}<span>{measurement?.unit ?? ''}</span></div>
                  </div>
                })}
              </div>
            </section>

            <div className="local-command-status" aria-live="polite">
              <span className={`status-dot ${localPending ? 'bg-amber-300' : 'bg-emerald-400'}`} />
              <span>{localPending || debouncePending ? 'Instrument command pending' : 'Shadow state synchronized'}</span>
              {lastLocalCommand && <code>{lastLocalCommand.method} {lastLocalCommand.path}</code>}
            </div>
          </> : selectedDevice ? <MultiInstrumentPanel device={selectedDevice} /> :
            <section className="panel-shell auxiliary-device-panel">No configured instrument is available.</section>}

          <details className="panel-shell audit-drawer" open={drawer === 'audit'}>
            <summary><div><div className="eyebrow">SQLite · latest activity</div><h2><TerminalSquare size={16} /> Audit log</h2></div><span className="record-count">{telemetry.calls.length.toString().padStart(2, '0')} EVENTS</span></summary>
            <div className="audit-table-wrap">
              <table className="audit-table">
                <thead><tr><th>Call</th><th>Device</th><th>Source</th><th>Tool</th><th>Status</th><th className="text-right">Time</th></tr></thead>
                <tbody>
                  {telemetry.calls.slice(0, 12).map((call) => <tr key={call.call_id}>
                    <td className="font-mono text-slate-500">#{call.call_id}</td>
                    <td className="font-mono text-cyan-300">{call.device_id ?? 'scope'}</td>
                    <td className="font-mono text-slate-500">{call.source ?? 'api'}</td>
                    <td className="font-mono text-slate-300">{call.tool}</td>
                    <td><span className={`table-status ${call.status}`}>{call.status}</span></td>
                    <td className="text-right font-mono text-slate-500">{Number.isFinite(call.duration_ms) ? Number(call.duration_ms).toFixed(0) : '—'} ms</td>
                  </tr>)}
                  {telemetry.calls.length === 0 && <tr><td colSpan={6} className="empty-row">No tool calls recorded yet</td></tr>}
                </tbody>
              </table>
            </div>
            <div className="audit-footer"><span>Newest first</span><span>Last 20 calls retained</span></div>
          </details>
        </div>

        <section className={`chat-panel panel-shell ${drawer === 'chat' ? 'drawer-open' : ''}`}>
          <div className="panel-heading">
            <div><div className="eyebrow">AI workspace</div><h2><MessageSquareText size={16} /> Bench chat</h2></div>
            <div className="session-indicator"><span className="status-dot bg-cyan-400" /> SESSION ACTIVE</div>
          </div>
          <div className="chat-stream">
            {messages.map((message) => (
              <article className={`chat-message ${message.role}`} key={message.id}>
                <div className="avatar">{message.role === 'assistant' ? <Bot size={15} /> : <span>YOU</span>}</div>
                <div className="message-body">
                  <div className="message-meta"><span>{message.role === 'assistant' ? 'BenchBridge agent' : 'You'}</span><span>{message.role === 'assistant' ? '·' : ''} {message.role === 'assistant' && formatTime(new Date(message.id).toISOString())}</span></div>
                  {message.calls && message.calls.length > 0 && <div className="tool-stack">{message.calls.map((call, index) => <ToolPill key={`${call.call_id}-${index}`} call={call} />)}</div>}
                  <div className="markdown-content"><ReactMarkdown remarkPlugins={[remarkGfm]}>{message.text}</ReactMarkdown></div>
                  {message.citation && <div className={`citation-badge ${message.citation.passed ? 'pass' : 'fail'}`} title={message.citation.details}>
                    {message.citation.passed ? <Check size={12} /> : <CircleHelp size={12} />}
                    CITATION CHECK: {message.citation.passed ? 'PASS' : 'FAIL'}
                  </div>}
                </div>
              </article>
            ))}
            {busy && <div className="thinking"><LoaderCircle size={15} className="animate-spin text-cyan-300" /><span>Agent is working with the scope…</span></div>}
            <div ref={endRef} />
          </div>
          <div className="composer-area">
            <div className="quick-actions">
              {quickPrompts.map((prompt) => <button key={prompt} onClick={() => void sendMessage(prompt)} disabled={busy}>{prompt}<ArrowUpRight size={11} /></button>)}
            </div>
            <form className="composer" onSubmit={(event) => { event.preventDefault(); void sendMessage() }}>
              <textarea ref={textareaRef} rows={1} placeholder="Ask the bench agent…" value={draft} onChange={onInput} onKeyDown={(event) => { if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); void sendMessage() } }} disabled={busy} />
              <button type="submit" aria-label="Send message" disabled={busy || !draft.trim()}><Send size={15} /></button>
            </form>
            <p className="composer-hint"><ShieldCheck size={12} /> Requests are checked against configured bench safety limits <span>·</span> Enter to send</p>
          </div>
        </section>

      </div>}

      {expandedImage && screenshot && <div className="image-overlay" onClick={() => setExpandedImage(false)} role="presentation">
        <div className="image-modal" onClick={(event) => event.stopPropagation()}>
          <div><div className="eyebrow">Captured evidence</div><h3>Oscilloscope display</h3></div>
          <button onClick={() => setExpandedImage(false)} aria-label="Close expanded screenshot">×</button>
          <img src={screenshot} alt="Expanded oscilloscope screenshot" />
        </div>
      </div>}
      {instrument.toast && <div className="instrument-toast" role="alert"><span>{instrument.toast.message}</span>
        {/configured for resistance/i.test(instrument.toast.message) && <button className="quick-fix" onClick={() => {
          void fetch('/api/v1/dmm/dmm/configure', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ function: 'DCV', range_value: 'AUTO' }) })
            .then((response) => { if (response.ok) instrument.clearToast() })
        }}>Switch DMM to DCV</button>}
        <button onClick={instrument.clearToast} aria-label="Dismiss error">×</button></div>}
    </main>
  )
}

export default App
