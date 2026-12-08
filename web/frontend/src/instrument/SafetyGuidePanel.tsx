import { useCallback, useEffect, useState } from 'react'
import type { ReactNode } from 'react'
import {
  AlertTriangle, CheckCircle2, CircleHelp, PlugZap, RefreshCw,
  ShieldCheck, SlidersHorizontal, Waypoints,
} from 'lucide-react'

type GuideIssue = {
  id: string
  severity: 'error' | 'warning' | string
  device_id?: string | null
  title: string
  detail: string
  resolution: string
}

type GuideRule = {
  id: string
  title: string
  mode?: string
  description: string
  resolution: string
  sources?: string[]
}

type SafetyGuide = {
  policy: {
    mode: string
    allow_simultaneous_sources: boolean
    wiring_description: string
    source_ids: string[]
  }
  limits: Record<string, unknown>
  devices: Array<{ device_id: string; model: string; enabled: boolean; connected: boolean; error?: string | null }>
  active_sources: string[]
  rules: GuideRule[]
  issues: GuideIssue[]
}

function label(value: string) {
  return value.replace(/_/g, ' ').replace(/\b\w/g, (letter) => letter.toUpperCase())
}

function displayValue(value: unknown): string {
  if (Array.isArray(value)) return value.map(String).join(', ')
  if (typeof value === 'boolean') return value ? 'Enabled' : 'Disabled'
  if (value === null || value === undefined) return '—'
  return String(value)
}

function LimitGroup({ title, values }: { title: string; values: Record<string, unknown> }): ReactNode {
  return <section className="guide-limit-group">
    <h3>{label(title)}</h3>
    <div className="guide-limit-grid">{Object.entries(values).map(([key, value]) => {
      if (value && typeof value === 'object' && !Array.isArray(value)) {
        return <details className="guide-limit-subgroup" key={key}>
          <summary>{label(key)}</summary>
          <LimitGroup title={key} values={value as Record<string, unknown>} />
        </details>
      }
      return <div className="guide-limit-item" key={key}><span>{label(key)}</span><strong>{displayValue(value)}</strong></div>
    })}</div>
  </section>
}

function LimitSections({ limits }: { limits: Record<string, unknown> }) {
  return <div className="guide-limit-sections">{Object.entries(limits).map(([key, value]) => {
    if (value && typeof value === 'object' && !Array.isArray(value)) {
      if (key === 'devices') {
        return <section className="guide-limit-group" key={key}>
          <h3>Device Limits</h3>
          <div className="guide-limit-device-grid">{Object.entries(value as Record<string, unknown>).map(([deviceId, deviceLimits]) =>
            deviceLimits && typeof deviceLimits === 'object' && !Array.isArray(deviceLimits)
              ? <LimitGroup key={deviceId} title={deviceId} values={deviceLimits as Record<string, unknown>} />
              : null,
          )}</div>
        </section>
      }
      return <LimitGroup key={key} title={key} values={value as Record<string, unknown>} />
    }
    return <div className="guide-limit-item" key={key}><span>{label(key)}</span><strong>{displayValue(value)}</strong></div>
  })}</div>
}

export default function SafetyGuidePanel() {
  const [guide, setGuide] = useState<SafetyGuide | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)

  const refresh = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      const response = await fetch('/api/v1/safety/guide')
      const payload = await response.json().catch(() => ({})) as SafetyGuide & { detail?: string }
      if (!response.ok) throw new Error(payload.detail ?? `Could not load guide (${response.status})`)
      setGuide(payload)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Could not load safety guide')
    } finally {
      setLoading(false)
    }
  }, [])

  useEffect(() => { void refresh() }, [refresh])

  const activeSources = guide?.active_sources.map((id) => id === 'scope' ? 'Scope WaveGen' : id === 'fgen' ? 'Function generator' : 'Power supply') ?? []

  return <main className="safety-guide-page" aria-label="Issues and interlocks guide">
    <header className="safety-page-heading">
      <div className="safety-page-title">
        <div className="safety-page-icon"><ShieldCheck size={22} /></div>
        <div><div className="eyebrow">BenchBridge safety center</div><h1>Issues &amp; Interlocks</h1>
          <p>Understand the active bench rules, see instrument warnings, and follow clear recovery steps.</p></div>
      </div>
      <button className="guide-refresh-button" onClick={() => void refresh()} disabled={loading}><RefreshCw size={15} className={loading ? 'guide-spinning' : ''} /> Refresh status</button>
    </header>

    {error && <div className="guide-error"><AlertTriangle size={17} /><div><strong>Could not refresh the guide</strong><p>{error}</p></div></div>}
    {loading && !guide ? <div className="guide-loading">Reading the configured rules and instrument states…</div> : null}

    {guide && <>
      <section className="guide-overview-grid" aria-label="Bench safety summary">
        <article className="guide-summary-card policy">
          <div className="guide-summary-icon"><Waypoints size={18} /></div>
          <div className="guide-summary-copy"><span>Source wiring mode</span>
            <strong>{guide.policy.allow_simultaneous_sources ? 'Multiple outputs allowed' : 'One source at a time'}</strong>
            <p>{guide.policy.wiring_description}</p></div>
        </article>
        <article className="guide-summary-card">
          <div className="guide-summary-icon"><PlugZap size={18} /></div>
          <div className="guide-summary-copy"><span>Outputs currently active</span>
            <strong>{activeSources.length ? `${activeSources.length} source${activeSources.length === 1 ? '' : 's'}` : 'None'}</strong>
            <p>{activeSources.length ? activeSources.join(' · ') : 'PSU, FGEN, and scope WaveGen are all off.'}</p></div>
        </article>
        <article className={`guide-summary-card ${guide.issues.length ? 'has-issues' : 'healthy'}`}>
          <div className="guide-summary-icon">{guide.issues.length ? <AlertTriangle size={18} /> : <CheckCircle2 size={18} />}</div>
          <div className="guide-summary-copy"><span>Live warnings</span>
            <strong>{guide.issues.length ? `${guide.issues.length} need attention` : 'No active issues'}</strong>
            <p>{guide.issues.length ? 'Review each item below before continuing.' : 'Current readbacks are within the rules shown below.'}</p></div>
        </article>
      </section>

      <section className="guide-page-section">
        <div className="guide-page-section-heading"><div><span className="eyebrow">Live checks</span><h2>Current issues</h2></div><span className="guide-count">{guide.issues.length}</span></div>
        {guide.issues.length === 0 ? <div className="guide-clear-state"><CheckCircle2 size={20} /><div><strong>Everything is clear</strong><p>No active conflicts, offline instruments, or out-of-limit stored settings were found.</p></div></div> :
          <div className="guide-issue-list">{guide.issues.map((issue) => <article className={`guide-issue-card ${issue.severity}`} key={issue.id}>
            <div className="guide-issue-mark"><AlertTriangle size={18} /></div>
            <div className="guide-issue-content"><div className="guide-issue-heading"><h3>{issue.title}</h3><span>{issue.severity === 'error' ? 'Action required' : 'Warning'}</span></div>
              {issue.device_id && <div className="guide-issue-device">Instrument: <b>{issue.device_id}</b></div>}
              <p className="guide-issue-detail">{issue.detail}</p>
              <div className="guide-step"><strong>How to resolve it</strong><p>{issue.resolution}</p></div>
            </div>
          </article>)}</div>}
      </section>

      <section className="guide-page-section">
        <div className="guide-page-section-heading"><div><span className="eyebrow">Bench behavior</span><h2>Rules and what to do</h2></div></div>
        <div className="guide-rule-grid">{guide.rules.map((rule, index) => <article className="guide-rule-card" key={rule.id}>
          <div className="guide-rule-number">{String(index + 1).padStart(2, '0')}</div>
          <div className="guide-rule-content"><h3>{rule.title}</h3><p>{rule.description}</p>
            <div className="guide-step"><strong>Next step</strong><p>{rule.resolution}</p></div>
          </div>
        </article>)}</div>
      </section>

      <section className="guide-page-section">
        <div className="guide-page-section-heading"><div><span className="eyebrow">Connection status</span><h2>Instruments</h2></div></div>
        <div className="guide-device-grid">{guide.devices.map((device) => <article className={`guide-device-card ${device.connected ? 'online' : 'offline'}`} key={device.device_id}>
          <span className="guide-device-light" /><div className="guide-device-copy"><strong>{device.model}</strong><span>{device.device_id}</span></div>
          <b>{device.connected ? 'Connected' : 'Offline'}</b>
          {device.error && <p>{device.error}</p>}
        </article>)}</div>
      </section>

      <section className="guide-page-section limits-section">
        <div className="guide-page-section-heading"><div><span className="eyebrow">Source of truth · safety/limits.yaml</span><h2><SlidersHorizontal size={17} /> Configured limits</h2></div>
          <span className="guide-limits-note">Requests outside these values are refused.</span></div>
        <LimitSections limits={guide.limits} />
      </section>
      <footer className="guide-page-footer"><CircleHelp size={14} /> The guide shows configured software rules and the latest broker readbacks. Confirm physical wiring before enabling multiple source outputs.</footer>
    </>}
  </main>
}
