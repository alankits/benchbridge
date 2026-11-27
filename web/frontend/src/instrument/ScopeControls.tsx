import { useState } from 'react'
import { Activity, Bookmark, CircleStop, RotateCcw, ScanLine, Zap } from 'lucide-react'
import RotaryKnob from './RotaryKnob'
import type { LocalCommand, ScopeState } from './scopeModel'
import { channelColors, createDefaultScopeState, timebaseSteps, verticalSteps } from './scopeModel'

type Props = {
  state: ScopeState
  mutate: (command: LocalCommand, update: (current: ScopeState) => ScopeState, continuous?: boolean) => void
  pending: boolean
}

function formatSeconds(seconds: number) {
  if (seconds < 1e-6) return `${(seconds * 1e9).toPrecision(3)} ns/div`
  if (seconds < 1e-3) return `${(seconds * 1e6).toPrecision(3)} µs/div`
  if (seconds < 1) return `${(seconds * 1e3).toPrecision(3)} ms/div`
  return `${seconds.toPrecision(3)} s/div`
}

function formatHz(value: number) {
  if (value >= 1e6) return `${(value / 1e6).toPrecision(3)} MHz`
  if (value >= 1e3) return `${(value / 1e3).toPrecision(3)} kHz`
  return `${value.toPrecision(4)} Hz`
}

export default function ScopeControls({ state, mutate, pending }: Props) {
  const [slot, setSlot] = useState(0)
  const [activeChannel, setActiveChannel] = useState(1)
  const patch = (path: string, body: Record<string, unknown>, update: (current: ScopeState) => ScopeState, continuous = false) =>
    mutate({ method: 'POST', path, body }, update, continuous)
  const updateChannel = (channel: number, change: Partial<ScopeState['channels'][number]>, continuous = false) =>
    patch('/api/v1/scope/channel', { channel, ...change }, (current) => ({
      ...current, channels: { ...current.channels, [channel]: { ...current.channels[channel], ...change } },
    }), continuous)
  const updateTimebase = (value: number, continuous: boolean) => patch('/api/v1/scope/timebase', { scale_s: value },
    (current) => ({ ...current, timebase_s: value }), continuous)
  const updateTrigger = (level_v: number, continuous: boolean) => patch('/api/v1/scope/trigger', {
    source: state.trigger.source, level_v, slope: state.trigger.slope, sweep: state.trigger.sweep,
  }, (current) => ({ ...current, trigger: { ...current.trigger, level_v } }), continuous)
  const runState = state.acquisition_state === 'RUN'
  const channel = state.channels[activeChannel]

  return <aside className="controls-sidebar faceplate">
    <div className="controls-title"><div><div className="eyebrow">KEYSIGHT · INF INII VISION</div><h2><Activity size={14} /> DSOX1204G</h2></div><span className={`local-state-pill ${pending ? 'pending' : ''}`}>{pending ? 'BUSY' : 'SYNCED'}</span></div>

    <section className="faceplate-section system-deck">
      <h3>Run / Stop</h3>
      <div className="system-button-row">
        <button className={`instrument-action run-key ${runState ? 'run-active' : 'run-stopped'}`} onClick={() => patch('/api/v1/scope/acquire', { mode: runState ? 'STOP' : 'RUN' }, (current) => ({ ...current, acquisition_state: runState ? 'STOP' : 'RUN' }))}>
          {runState ? <CircleStop size={15} /> : <Activity size={15} />} Run / Stop
        </button>
        <button className="instrument-action" onClick={() => patch('/api/v1/scope/acquire', { mode: 'SINGLE' }, (current) => ({ ...current, acquisition_state: 'SINGLE' }))}>Single</button>
        <button className="instrument-action" onClick={() => patch('/api/v1/scope/acquire', { mode: 'AUTOSCALE' }, (current) => ({ ...current, timebase_s: 0.0002, channels: { ...current.channels, 1: { ...current.channels[1], scale_v: 0.5 } } }))}><ScanLine size={13} /> Auto Scale</button>
        <button className="instrument-action" onClick={() => patch('/api/v1/scope/default', {}, () => ({ ...createDefaultScopeState(), setup_slots: state.setup_slots, display_clear_count: state.display_clear_count }))}><RotateCcw size={12} /> Default Setup</button>
      </div>
    </section>

    <div className="faceplate-dual-row">
      <section className="faceplate-section">
        <h3>Horizontal</h3>
        <div className="knob-pair">
          <RotaryKnob label="Timebase · s/div" value={state.timebase_s} min={timebaseSteps[0]} max={timebaseSteps[timebaseSteps.length - 1]} step={state.timebase_s < 0.000001 ? 1e-8 : state.timebase_s / 10} accent="#d6dce6" format={formatSeconds} onChange={updateTimebase} />
          <label className="compact-control"><span>Position · s</span><input type="number" value={state.horizontal_position_s} step="0.000001" onChange={(event) => {
            const position_s = Number(event.target.value)
            patch('/api/v1/scope/horizontal', { position_s }, (current) => ({ ...current, horizontal_position_s: position_s }), true)
          }} /></label>
        </div>
      </section>
      <section className="faceplate-section">
        <h3>Trigger</h3>
        <div className="trigger-source-row"><label className="compact-control"><span>Source</span><select value={state.trigger.source} onChange={(event) => {
          const source = Number(event.target.value)
          patch('/api/v1/scope/trigger', { source, level_v: state.trigger.level_v, slope: state.trigger.slope, sweep: state.trigger.sweep }, (current) => ({ ...current, trigger: { ...current.trigger, source } }))
        }}>{[1, 2, 3, 4].map((value) => <option value={value} key={value}>CH{value}</option>)}</select></label>
          <label className="compact-control"><span>Edge</span><select value={state.trigger.slope} onChange={(event) => {
            const slope = event.target.value as 'POS' | 'NEG'
            patch('/api/v1/scope/trigger', { source: state.trigger.source, level_v: state.trigger.level_v, slope, sweep: state.trigger.sweep }, (current) => ({ ...current, trigger: { ...current.trigger, slope } }))
          }}><option value="POS">Rising</option><option value="NEG">Falling</option></select></label></div>
        <RotaryKnob label="Trigger level · V" value={state.trigger.level_v} min={-40} max={40} step={0.01} accent="#e5e7eb" format={(value) => `${value.toPrecision(4)} V`} onChange={updateTrigger} />
        <button className="instrument-action force-trigger" onClick={() => patch('/api/v1/scope/trigger/force', {}, (current) => current)}><Zap size={12} /> Force</button>
      </section>
    </div>

    <section className="faceplate-section vertical-deck">
      <h3>Vertical · V/div</h3>
      <div className="channel-deck">
        {[1, 2, 3, 4].map((number) => {
          const config = state.channels[number]
          const color = channelColors[number - 1]
          const scaleIndex = verticalSteps.reduce((best, item, index) => Math.abs(item - config.scale_v) < Math.abs(verticalSteps[best] - config.scale_v) ? index : best, 0)
          const updateScaleIndex = (nextIndex: number, continuous: boolean) => {
            const scale_v = verticalSteps[Math.max(0, Math.min(verticalSteps.length - 1, nextIndex))]
            updateChannel(number, { scale_v }, continuous)
          }
          return <div className={`channel-deck-column ${config.enabled ? 'channel-enabled' : 'channel-disabled'}`} key={number} style={{ '--channel-color': color } as React.CSSProperties}>
            <RotaryKnob label={`CH${number} V/div`} value={scaleIndex} min={0} max={verticalSteps.length - 1} step={1} accent={color} format={(index) => `${verticalSteps[Math.round(index)]} V`} onChange={(index, continuous) => updateScaleIndex(Math.round(index), continuous)} />
            <button className="channel-key" aria-pressed={config.enabled} onClick={() => { setActiveChannel(number); updateChannel(number, { enabled: !config.enabled }) }}><span>{number}</span><small>{config.enabled ? 'ON' : 'OFF'}</small></button>
          </div>
        })}
      </div>
      <div className="active-channel-strip" style={{ '--channel-color': channelColors[activeChannel - 1] } as React.CSSProperties}>
        <div className="active-channel-heading"><b>CH{activeChannel}</b><span>CHANNEL SETTINGS</span></div>
        <div className="active-channel-fields">
          <RotaryKnob label="Offset · V" value={channel.offset_v} min={-40} max={40} step={0.01} accent={channelColors[activeChannel - 1]} format={(value) => `${value.toPrecision(3)} V`} onChange={(offset_v, continuous) => updateChannel(activeChannel, { offset_v }, continuous)} />
          <label className="compact-control"><span>Coupling</span><select value={channel.coupling} onChange={(event) => updateChannel(activeChannel, { coupling: event.target.value as 'AC' | 'DC' })}><option>DC</option><option>AC</option></select></label>
          <label className="compact-control"><span>Probe</span><select value={channel.probe} onChange={(event) => updateChannel(activeChannel, { probe: Number(event.target.value) })}>{[1, 10, 100, 1000].map((value) => <option key={value} value={value}>{value}×</option>)}</select></label>
          <label className="compact-control"><span>Coupling quick</span><button className="coupling-key" onClick={() => updateChannel(activeChannel, { coupling: channel.coupling === 'DC' ? 'AC' : 'DC' })}>{channel.coupling} / {channel.coupling === 'DC' ? 'AC' : 'DC'}</button></label>
        </div>
      </div>
    </section>

    <div className="faceplate-dual-row gen-row">
      <section className="faceplate-section">
        <div className="section-heading-inline"><h3>Gen Out</h3><button className={`toggle-switch ${state.wgen.enabled ? 'on' : ''}`} aria-label="Toggle waveform generator" aria-pressed={state.wgen.enabled} onClick={() => patch('/api/v1/scope/wgen', { ...state.wgen, enabled: !state.wgen.enabled }, (current) => ({ ...current, wgen: { ...current.wgen, enabled: !current.wgen.enabled } }))}><i /></button></div>
        <label className="compact-control"><span>Waveform</span><select value={state.wgen.function} onChange={(event) => patch('/api/v1/scope/wgen', { ...state.wgen, function: event.target.value }, (current) => ({ ...current, wgen: { ...current.wgen, function: event.target.value as ScopeState['wgen']['function'] } }))}>{['SIN', 'SQU', 'RAMP', 'DC'].map((value) => <option key={value}>{value}</option>)}</select></label>
        <div className="gen-knobs">
          <RotaryKnob label="Frequency" value={state.wgen.freq_hz} min={0.1} max={20_000_000} step={100} accent="#d6dce6" format={formatHz} onChange={(freq_hz, continuous) => patch('/api/v1/scope/wgen', { ...state.wgen, freq_hz }, (current) => ({ ...current, wgen: { ...current.wgen, freq_hz } }), continuous)} />
          <label className="compact-control"><span>Amplitude · Vpp</span><input type="number" min="0.02" max="5" step="0.01" value={state.wgen.vpp} onChange={(event) => {
            const vpp = Number(event.target.value)
            patch('/api/v1/scope/wgen', { ...state.wgen, vpp }, (current) => ({ ...current, wgen: { ...current.wgen, vpp } }))
          }} /></label>
        </div>
      </section>
    </div>

    <details className="advanced-panel"><summary>Setup memory · acquisition · math · FFT · cursors</summary>
      <div className="advanced-controls">
        <label className="compact-control"><span>Setup slot</span><select value={slot} onChange={(event) => setSlot(Number(event.target.value))}>{Array.from({ length: 10 }, (_, index) => <option value={index} key={index}>Slot {index}</option>)}</select></label>
        <button className="instrument-action" onClick={() => patch('/api/v1/scope/setup/slot', { action: 'save', slot }, (current) => ({ ...current, setup_slots: [...new Set([...current.setup_slots, slot])].sort() }))}><Bookmark size={12} /> Save slot</button>
        <button className="instrument-action" disabled={!state.setup_slots.includes(slot)} onClick={() => patch('/api/v1/scope/setup/slot', { action: 'recall', slot }, (current) => current)}><RotateCcw size={12} /> Recall</button>
        <div className="acquisition-type"><span>Acquisition type</span>{(['NORM', 'PEAK', 'AVER', 'HRES'] as const).map((mode) => <button key={mode} className={state.acquisition === mode ? 'selected' : ''} onClick={() => patch('/api/v1/scope/acquire', { mode }, (current) => ({ ...current, acquisition: mode }))}>{mode}</button>)}</div>
        <div className="advanced-toggles">
          <button aria-pressed={state.math.enabled} onClick={() => patch('/api/v1/scope/math', { ...state.math, enabled: !state.math.enabled }, (current) => ({ ...current, math: { ...current.math, enabled: !current.math.enabled } }))}>Math {state.math.enabled ? 'ON' : 'OFF'}</button>
          <button aria-pressed={state.fft.enabled} onClick={() => patch('/api/v1/scope/fft', { enabled: !state.fft.enabled, source: state.fft.source }, (current) => ({ ...current, fft: { ...current.fft, enabled: !current.fft.enabled } }))}>FFT {state.fft.enabled ? 'ON' : 'OFF'}</button>
          <button aria-pressed={state.cursors.enabled} onClick={() => patch('/api/v1/scope/cursors', { ...state.cursors, enabled: !state.cursors.enabled }, (current) => ({ ...current, cursors: { ...current.cursors, enabled: !current.cursors.enabled } }))}>Cursors {state.cursors.enabled ? 'ON' : 'OFF'}</button>
          <button onClick={() => patch('/api/v1/scope/display/clear', {}, (current) => ({ ...current, display_clear_count: current.display_clear_count + 1 }))}>Clear display</button>
        </div>
      </div>
    </details>
  </aside>
}
