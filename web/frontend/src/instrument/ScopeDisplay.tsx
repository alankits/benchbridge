import { useEffect, useRef, useState } from 'react'
import { Activity, ArrowDownToLine, Clock3, Image as ImageIcon, RefreshCw } from 'lucide-react'
import type { Waveform } from './scopeApi'
import { channelColors, type ScopeState } from './scopeModel'

type Props = {
  state: ScopeState
  screenshot: string | null
  screenshotTime?: string
  onExpand: () => void
  waveform: Waveform | null
  pending: boolean
  connected: boolean
  pollingEnabled: boolean
  onTogglePolling: () => void
  onRefreshNow: () => void
  setScreenshot: (url: string) => void
  onSavePng: () => void
  onSyncScope: () => void
}

function CanvasTrace({ state, waveform, pending }: { state: ScopeState; waveform: Waveform | null; pending: boolean }) {
  const canvasRef = useRef<HTMLCanvasElement>(null)
  const [hover, setHover] = useState<{ time: number; voltage: number } | null>(null)

  useEffect(() => {
    const canvas = canvasRef.current
    if (!canvas) return
    const context = canvas.getContext('2d')
    if (!context) return
    const bounds = canvas.getBoundingClientRect()
    const dpr = window.devicePixelRatio || 1
    const width = Math.max(1, bounds.width)
    const height = Math.max(1, bounds.height)
    canvas.width = width * dpr
    canvas.height = height * dpr
    context.setTransform(dpr, 0, 0, dpr, 0, 0)
    context.fillStyle = '#06100e'
    context.fillRect(0, 0, width, height)

    const plot = { left: 42, right: width - 18, top: 18, bottom: height - 32 }
    const plotWidth = plot.right - plot.left
    const plotHeight = plot.bottom - plot.top
    context.lineWidth = 1
    for (let division = 0; division <= 10; division += 1) {
      const x = plot.left + (division / 10) * plotWidth
      context.strokeStyle = division === 5 ? 'rgba(89, 208, 164, .25)' : 'rgba(89, 208, 164, .11)'
      context.beginPath(); context.moveTo(x, plot.top); context.lineTo(x, plot.bottom); context.stroke()
    }
    for (let division = 0; division <= 8; division += 1) {
      const y = plot.top + (division / 8) * plotHeight
      context.strokeStyle = division === 4 ? 'rgba(89, 208, 164, .25)' : 'rgba(89, 208, 164, .11)'
      context.beginPath(); context.moveTo(plot.left, y); context.lineTo(plot.right, y); context.stroke()
    }
    context.fillStyle = '#59756a'
    context.font = '10px ui-monospace, monospace'
    context.fillText('−4 div', 5, plot.top + 4)
    context.fillText('+4 div', 5, plot.bottom)
    const firstTime = waveform?.time_s.length ? Math.min(...waveform.time_s) : state.horizontal_position_s
    const lastTime = waveform?.time_s.length ? Math.max(...waveform.time_s) : state.horizontal_position_s + state.timebase_s * 10
    context.fillText(`${firstTime.toPrecision(3)} s`, plot.left, height - 10)
    context.fillText(`${lastTime.toPrecision(3)} s`, Math.max(plot.left, plot.right - 115), height - 10)

    if (waveform?.time_s.length && waveform.voltage_v.length) {
      const channel = waveform.channel
      const minTime = Math.min(...waveform.time_s)
      const maxTime = Math.max(...waveform.time_s)
      const rangeV = Math.max(1e-12, waveform.max_v - waveform.min_v)
      context.strokeStyle = channelColors[channel - 1] ?? channelColors[0]
      context.lineWidth = 1.8
      context.shadowColor = context.strokeStyle
      context.shadowBlur = 5
      context.beginPath()
      waveform.voltage_v.forEach((voltage, index) => {
        const x = plot.left + ((waveform.time_s[index] - minTime) / Math.max(1e-15, maxTime - minTime)) * plotWidth
        const y = plot.bottom - ((voltage - waveform.min_v) / rangeV) * plotHeight
        if (index === 0) context.moveTo(x, y)
        else context.lineTo(x, y)
      })
      context.stroke()
      context.shadowBlur = 0
    }
    context.strokeStyle = 'rgba(191, 219, 254, .55)'
    context.setLineDash([4, 5])
    const triggerY = plot.top + plotHeight / 2 - (state.trigger.level_v / (state.channels[state.trigger.source].scale_v * 4)) * plotHeight
    context.beginPath(); context.moveTo(plot.left, triggerY); context.lineTo(plot.right, triggerY); context.stroke()
    context.setLineDash([])
  }, [state, waveform])

  const updateHover = (event: React.MouseEvent<HTMLCanvasElement>) => {
    const rect = event.currentTarget.getBoundingClientRect()
    const x = Math.min(1, Math.max(0, (event.clientX - rect.left - 42) / Math.max(1, rect.width - 60)))
    const y = (event.clientY - rect.top - 18) / Math.max(1, rect.height - 50)
    const timeRange = waveform?.time_s ?? []
    const time = timeRange.length ? Math.min(...timeRange) + x * (Math.max(...timeRange) - Math.min(...timeRange)) : state.horizontal_position_s - state.timebase_s * 5 + x * state.timebase_s * 10
    const channel = state.trigger.source
    const voltage = waveform?.voltage_v.length ? (0.5 - y) * (waveform.max_v - waveform.min_v) + (waveform.max_v + waveform.min_v) / 2 : (0.5 - y) * state.channels[channel].scale_v * 8 + state.channels[channel].offset_v
    setHover({ time, voltage })
  }

  return <div className="canvas-display">
    <canvas ref={canvasRef} onMouseMove={updateHover} onMouseLeave={() => setHover(null)} aria-label="Interactive simulated oscilloscope waveform" />
    {pending && <div className="waveform-hover">Instrument busy · showing last captured waveform</div>}
    {!waveform && !pending && <div className="waveform-hover">Waiting for waveform data</div>}
    {hover && <div className="waveform-hover"><span>t <b>{hover.time.toPrecision(4)} s</b></span><span>CH{state.trigger.source} <b>{hover.voltage.toPrecision(4)} V</b></span></div>}
  </div>
}

export default function ScopeDisplay({ state, screenshot, screenshotTime, onExpand, waveform, pending, connected, pollingEnabled, onTogglePolling, onRefreshNow, setScreenshot, onSavePng, onSyncScope }: Props) {
  const [mode, setMode] = useState<'plot' | 'mirror'>('plot')
  const [imageState, setImageState] = useState<'loading' | 'loaded' | 'error'>('loading')
  const activeChannels = [1, 2, 3, 4].filter((channel) => state.channels[channel].enabled)
  const parsedCaptureTime = screenshotTime ? new Date(screenshotTime) : null
  const captureTime = parsedCaptureTime && Number.isFinite(parsedCaptureTime.getTime()) ? parsedCaptureTime.toLocaleString() : 'No captured PNG yet'
  useEffect(() => {
    if (mode !== 'mirror' || !connected || pending || screenshot) return
    setImageState('loading')
    setScreenshot(`/api/v1/scope/screen/live?t=${Date.now()}`)
  }, [mode, connected, pending, screenshot, setScreenshot])

  useEffect(() => {
    if (!pollingEnabled || mode !== 'mirror' || !connected) return
    const timer = window.setInterval(() => {
      if (pending) return
      setImageState('loading')
      setScreenshot(`/api/v1/scope/screen/live?t=${Date.now()}`)
    }, 2500)
    return () => window.clearInterval(timer)
  }, [pollingEnabled, mode, connected, pending, setScreenshot])

  const exportCsv = () => {
    if (!waveform) return
    const rows = waveform.time_s.map((time, index) => [time, waveform.voltage_v[index]].join(','))
    const header = ['time_s', `ch${waveform.channel}_voltage_v`].join(',')
    const file = new Blob([[header, ...rows].join('\n')], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(file)
    const link = document.createElement('a')
    link.href = url; link.download = 'benchbridge-waveform.csv'; link.click()
    URL.revokeObjectURL(url)
  }

  return <section className="panel-shell scope-card scope-display-card">
    <div className="display-heading">
      <div><div className="eyebrow">{mode === 'plot' ? 'Live instrument waveform' : 'Latest PNG screenshot'}</div><h2><Activity size={16} /> Scope display</h2></div>
      <div className="display-actions">
        <div className="display-mode-toggle"><button className={mode === 'mirror' ? 'active' : ''} onClick={() => { setScreenshot(''); setMode('mirror') }}>SCREEN MIRROR</button><button className={mode === 'plot' ? 'active' : ''} onClick={() => setMode('plot')}>PLOT</button></div>
        <button className="csv-button" aria-pressed={pollingEnabled} onClick={onTogglePolling}>Live Sync: {pollingEnabled ? 'ON' : 'PAUSED'}</button>
        <button className="csv-button" onClick={onSyncScope}>Sync from Scope</button>
        <button className="csv-button" onClick={() => { onRefreshNow(); setImageState('loading'); setScreenshot(`/api/v1/scope/screen/live?t=${Date.now()}`) }}><RefreshCw size={12} /> Refresh Now</button>
        <button className="csv-button" onClick={onSavePng}>Save PNG</button>
        {mode === 'plot' && <button className="csv-button" disabled={!waveform} onClick={() => exportCsv()}><ArrowDownToLine size={12} /> CSV</button>}
      </div>
    </div>
    <div className="scope-plot-frame">
      {mode === 'plot' ? <CanvasTrace state={state} waveform={waveform} pending={pending} /> : <button className="scope-mirror" disabled={imageState !== 'loaded'} onClick={onExpand}>
        {screenshot && imageState !== 'error' ? <img className="scope-mirror-image block h-full w-full object-contain" src={screenshot} alt="" onLoad={() => setImageState('loaded')} onError={() => setImageState('error')} style={{ visibility: imageState === 'loaded' ? 'visible' : 'hidden' }} /> : null}
        {imageState !== 'loaded' && <div className="mirror-empty"><ImageIcon size={23} /><span>{imageState === 'error' ? 'Could not load scope display. Refresh to try again.' : connected ? 'Capturing the latest scope display…' : 'Waiting for an instrument connection.'}</span></div>}
      </button>}
    </div>
    <div className="display-footer">
      <div className="active-channel-list">{waveform ? <span><i style={{ background: channelColors[waveform.channel - 1] }} />CH{waveform.channel}</span> : activeChannels.length ? activeChannels.map((channel) => <span key={channel}><i style={{ background: channelColors[channel - 1] }} />CH{channel}</span>) : <span>No channels enabled</span>}</div>
      <div className="display-readout"><span><Clock3 size={11} /> {mode === 'mirror' ? captureTime : `${(state.timebase_s * 10).toPrecision(3)} s span`}</span><span>{mode === 'plot' ? `${state.acquisition_state} · ${state.acquisition}` : 'Scope display capture'}</span></div>
    </div>
  </section>
}
