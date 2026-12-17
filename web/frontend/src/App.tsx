import { useCallback, useEffect, useRef, useState } from 'react'
import ReactMarkdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import {
  Activity, ArrowUpRight, Bot, Check, ChevronDown, CircleHelp,
  LoaderCircle, LogOut, OctagonX, RotateCcw, Send, ShieldCheck,
  Sparkles, TerminalSquare, Wrench, X,
} from 'lucide-react'
import ScopeControls, { measurementLabel, type ActiveMeasurement } from './instrument/ScopeControls'
import ScopeDisplay from './instrument/ScopeDisplay'
import MultiInstrumentPanel from './instrument/MultiInstrumentPanel'
import SafetyGuidePanel from './instrument/SafetyGuidePanel'
import SimPartControl from './instrument/SimPartControl'
import SafetyIssueDialog from './instrument/SafetyIssueDialog'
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
  text: 'Hi! I can drive the bench for you. Ask me to **characterise a channel**, **capture a screenshot**, or **set a source**. Every step is checked against the safety limits and tagged with a call ID.',
}
const DEVICE_LABEL: Record<DeviceSnapshot['type'], string> = {
  oscilloscope: 'Scope', psu: 'Power supply', fgen: 'Func gen', dmm: 'Multimeter', matrix: 'Matrix',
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
    <details className="ac-call group">
      <summary>
        <span className="ac-call-tool">{call.tool}</span>
        {call.call_id != null && <span className="ac-call-id">#{call.call_id}</span>}
        <span className={`ml-auto rounded-full border px-1.5 py-0.5 text-[9px] uppercase tracking-[.12em] ${statusClass}`}>{call.status}</span>
        <ChevronDown size={12} className="text-slate-500 transition group-open:rotate-180" />
      </summary>
      <div className="ac-call-detail">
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
  const [drawer, setDrawer] = useState<'audit' | 'guide' | null>(null)
  const [chatOpen, setChatOpen] = useState(false)
  const [unread, setUnread] = useState(false)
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

  useEffect(() => { endRef.current?.scrollIntoView({ behavior: 'smooth', block: 'end' }) }, [messages, busy, chatOpen])
  useEffect(() => {
    if (!chatOpen) return
    setUnread(false)
    const id = window.requestAnimationFrame(() => textareaRef.current?.focus())
    return () => window.cancelAnimationFrame(id)
  }, [chatOpen, messages, busy])
  // "/" opens the assistant from anywhere except a text field; Esc closes it.
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      const target = event.target as HTMLElement
      const typing = target.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)
      if (event.key === '/' && !typing && !chatOpen) { event.preventDefault(); setChatOpen(true) }
      else if (event.key === 'Escape' && chatOpen && !expandedImage) setChatOpen(false)
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [chatOpen, expandedImage])
  useEffect(() => () => { if (controlTimerRef.current != null) window.clearTimeout(controlTimerRef.current) }, [])

  const screenshot = lastScreenshot
  const selectedDevice = instrument.devices.find((device) => device.device_id === selectedDeviceId) ?? instrument.devices[0]
  const deviceOnline = (device: DeviceSnapshot) => device.type === 'oscilloscope' ? instrument.instrumentOnline ?? device.connected : device.connected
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
      setUnread(true)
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
    <main className={`bench-console min-h-screen bg-[#0b0e13] text-slate-100 ${chatOpen ? 'chat-open' : ''}`}>
      <header className="hb">
        <div className="hb-brand">
          <div className="hb-logo"><Activity size={17} strokeWidth={2.4} /></div>
          <div className="hb-title"><strong>BenchBridge</strong><span>Agentic lab bench</span></div>
        </div>
        <nav className="hb-devices" aria-label="Instruments">
          {instrument.devices.map((device) => {
            const online = deviceOnline(device)
            const active = device.device_id === selectedDevice?.device_id
            return <button key={device.device_id} className={active ? 'active' : ''} aria-pressed={active}
              title={`${device.model} · ${online ? 'online' : 'offline'}${device.identity ? ` · ${displayInstrument(device.identity)}` : ''}`}
              onClick={() => {
                setSelectedDeviceId(device.device_id)
                if (device.type !== 'oscilloscope') setPollingEnabled(false)
              }}>
              <span className={`hb-dot ${online ? 'on' : 'off'}`} />
              <span>{DEVICE_LABEL[device.type] ?? device.device_id}</span>
              <small>{device.model}</small>
            </button>
          })}
        </nav>
        <div className="hb-actions">
          <button className={`hb-ghost ${drawer === 'audit' ? 'active' : ''}`} onClick={() => setDrawer(drawer === 'audit' ? null : 'audit')} title="Audit log"><TerminalSquare size={15} /><span>Audit log</span></button>
          <button className={`hb-ghost ${drawer === 'guide' ? 'active' : ''}`} onClick={() => setDrawer(drawer === 'guide' ? null : 'guide')} title="Issues & interlocks"><ShieldCheck size={15} /><span>Rules &amp; issues</span></button>
          {session.role === 'admin' && <SimPartControl />}
          <button className="hb-alloff" disabled={allOffBusy} onClick={() => void allOff()} title="Turn every source output off: PSU, function generator CH1 and CH2, scope Gen Out"><OctagonX size={15} /><span>{allOffBusy ? 'Turning off…' : 'ALL OFF'}</span></button>
          <button className={`hb-ask ${chatOpen ? 'active' : ''}`} onClick={() => setChatOpen(!chatOpen)} aria-expanded={chatOpen} title={chatOpen ? 'Close assistant (Esc)' : 'Open assistant (/)'}>
            {busy ? <LoaderCircle size={15} className="animate-spin" /> : <Sparkles size={15} />}<span>Assistant</span><kbd>/</kbd>
            {unread && !chatOpen && <i className="hb-unread" aria-label="New reply" />}
          </button>
          <div className="hb-user" title={`Signed in as ${session.username} (${session.role === 'admin' ? 'Admin' : 'Student'})`}>
            <span className="hb-avatar">{session.username.slice(0, 1).toUpperCase()}</span>
            <span className="hb-user-text"><b>{session.username}</b><small>{session.role === 'admin' ? 'Admin' : 'Student'}</small></span>
            <button className="hb-logout" onClick={onLogout} title="Log out" aria-label="Log out"><LogOut size={15} /></button>
          </div>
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


      </div>}

      {chatOpen && <div className="ac-backdrop" onClick={() => setChatOpen(false)} role="presentation" />}
      <aside className={`ac-panel ${chatOpen ? 'open' : ''}`} aria-label="Bench assistant" aria-hidden={!chatOpen}>
        <header className="ac-head">
          <span className="ac-orb"><Bot size={18} /></span>
          <div className="ac-id">
            <strong>Bench Assistant</strong>
            <span className={busy ? 'busy' : ''}>{busy ? 'Working on the bench…' : `Ready · ${status?.model ?? 'model offline'}`}</span>
          </div>
          <button className="ac-head-btn" onClick={() => void resetChat()} title="Start a new chat"><RotateCcw size={14} /><span>New chat</span></button>
          <button className="ac-head-btn ac-close" onClick={() => setChatOpen(false)} title="Close (Esc)" aria-label="Close assistant"><X size={18} /></button>
        </header>
        <div className="ac-stream">
          {messages.map((message) => message.role === 'user'
            ? <div className="ac-msg user" key={message.id}><div className="ac-bubble">{message.text}</div></div>
            : <article className="ac-msg bot" key={message.id}>
              <span className="ac-bot-icon"><Bot size={14} /></span>
              <div className="ac-bot-body">
                {message.calls && message.calls.length > 0 && <details className="ac-calls">
                  <summary>
                    <Wrench size={13} /> {message.calls.length} instrument call{message.calls.length === 1 ? '' : 's'}
                    <span className={message.calls.every((call) => call.status === 'ok') ? 'ok' : 'warn'}>
                      {message.calls.every((call) => call.status === 'ok') ? 'all ok' : `${message.calls.filter((call) => call.status !== 'ok').length} not ok`}
                    </span>
                    <ChevronDown size={13} className="ac-chev" />
                  </summary>
                  <div className="ac-call-list">{message.calls.map((call, index) => <ToolPill key={`${call.call_id}-${index}`} call={call} />)}</div>
                </details>}
                <div className="ac-md"><ReactMarkdown remarkPlugins={[remarkGfm]} components={{ table: ({ node: _node, ...props }) => <div className="ac-table"><table {...props} /></div> }}>{message.text}</ReactMarkdown></div>
                <div className="ac-foot">
                  {message.id > 1 && <time>{formatTime(new Date(message.id).toISOString())}</time>}
                  {message.citation && <span className={`ac-cite ${message.citation.passed ? 'pass' : 'fail'}`} title={message.citation.details}>
                    {message.citation.passed ? <Check size={12} /> : <CircleHelp size={12} />}
                    {message.citation.passed ? 'Citation check passed' : 'Citation check failed'}
                  </span>}
                </div>
              </div>
            </article>)}
          {busy && <div className="ac-typing"><span /><span /><span /> Working with the instruments…</div>}
          <div ref={endRef} />
        </div>
        <div className="ac-bottom">
          <div className="ac-chips">
            {quickPrompts.map((prompt) => <button key={prompt} onClick={() => void sendMessage(prompt)} disabled={busy}>{prompt}<ArrowUpRight size={12} /></button>)}
          </div>
          <form className="ac-composer" onSubmit={(event) => { event.preventDefault(); void sendMessage() }}>
            <textarea ref={textareaRef} rows={1} placeholder="Ask the bench, e.g. “measure CH1 frequency”" value={draft} onChange={onInput} onKeyDown={(event) => { if (event.key === 'Enter' && !event.shiftKey) { event.preventDefault(); void sendMessage() } }} disabled={busy} />
            <button type="submit" aria-label="Send message" disabled={busy || !draft.trim()}><Send size={16} /></button>
          </form>
          <p className="ac-hint"><ShieldCheck size={12} /> Checked against bench safety limits <span><kbd>Enter</kbd> send · <kbd>Shift</kbd>+<kbd>Enter</kbd> new line · <kbd>Esc</kbd> close</span></p>
        </div>
      </aside>

      {expandedImage && screenshot && <div className="image-overlay" onClick={() => setExpandedImage(false)} role="presentation">
        <div className="image-modal" onClick={(event) => event.stopPropagation()}>
          <div><div className="eyebrow">Captured evidence</div><h3>Oscilloscope display</h3></div>
          <button onClick={() => setExpandedImage(false)} aria-label="Close expanded screenshot">×</button>
          <img src={screenshot} alt="Expanded oscilloscope screenshot" />
        </div>
      </div>}
      {instrument.issue && <SafetyIssueDialog key={instrument.issue.id} issue={instrument.issue}
        onSend={(request) => scopeApi.command(request as ScopeCommand).then(() => instrument.reloadState())}
        onClose={instrument.clearIssue} />}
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
