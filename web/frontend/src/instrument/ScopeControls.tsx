import { useState } from 'react'
import { Activity, Bookmark, CircleStop, RotateCcw, ScanLine, Zap } from 'lucide-react'
import type { LocalCommand, ScopeState } from './scopeModel'
import { channelColors, createDefaultScopeState, timebaseSteps, verticalSteps } from './scopeModel'

type Props = {
  state: ScopeState
  mutate: (command: LocalCommand, update: (current: ScopeState) => ScopeState, continuous?: boolean) => void
  pending: boolean
}

function Panel({ title, tag, children }: { title: string; tag?: string; children: React.ReactNode }) {
  return <section className="control-panel">
    <div className="control-panel-heading"><h3>{title}</h3>{tag && <span>{tag}</span>}</div>
    {children}
  </section>
}

function Field({ label, value, unit, min, max, step, onChange, continuous = false }: {
  label: string; value: number; unit?: string; min: number; max: number; step: number
  onChange: (value: number, continuous: boolean) => void; continuous?: boolean
}) {
  const safeValue = Number.isFinite(value) ? Math.min(max, Math.max(min, value)) : min
  const change = (raw: number, isContinuous: boolean) => {
    const bounded = Number.isFinite(raw) ? Math.min(max, Math.max(min, raw)) : value
    onChange(bounded, isContinuous)
  }
  return <label className="instrument-field">
    <span>{label}</span>
    <span className="field-input-wrap">
      <input type="number" value={value} min={min} max={max} step={step}
      onChange={(event) => change(Number(event.target.value), continuous)} />
      {unit && <small>{unit}</small>}
    </span>
    {continuous && <input className="instrument-range" type="range" min={min} max={max} step={step}
      value={safeValue} onChange={(event) => change(Number(event.target.value), true)} />}
  </label>
}

function Segments<T extends string>({ value, choices, onChange, colors }: {
  value: T; choices: readonly T[]; onChange: (value: T) => void; colors?: Record<string, string>
}) {
  return <div className="segment-control" role="group">
    {choices.map((choice) => <button key={choice} type="button" aria-pressed={value === choice}
      className={value === choice ? 'selected' : ''}
      style={colors?.[choice] ? { '--segment-color': colors[choice] } as React.CSSProperties : undefined}
      onClick={() => onChange(choice)}>{choice}</button>)}
  </div>
}

function formatSeconds(seconds: number) {
  if (seconds < 1e-6) return `${(seconds * 1e9).toPrecision(3)} ns/div`
  if (seconds < 1e-3) return `${(seconds * 1e6).toPrecision(3)} µs/div`
  if (seconds < 1) return `${(seconds * 1e3).toPrecision(3)} ms/div`
  return `${seconds.toPrecision(3)} s/div`
}

export default function ScopeControls({ state, mutate, pending }: Props) {
  const [slot, setSlot] = useState(0)

  const patch = (path: string, body: Record<string, unknown>, update: (current: ScopeState) => ScopeState, continuous = false) => {
    mutate({ method: 'POST', path, body }, update, continuous)
  }
  const updateChannel = (channel: number, change: Partial<ScopeState['channels'][number]>, continuous = false) =>
    patch('/api/v1/scope/channel', { channel, ...change }, (current) => ({
      ...current,
      channels: { ...current.channels, [channel]: { ...current.channels[channel], ...change } },
    }), continuous)

  const runState = state.acquisition_state === 'RUN'

  return <aside className="controls-sidebar">
    <div className="controls-title"><div><div className="eyebrow">DSOX1204G</div><h2><Activity size={15} /> Front panel</h2></div><span className={`local-state-pill ${pending ? 'pending' : ''}`}>{pending ? 'PENDING' : 'SYNCED'}</span></div>

    <Panel title="Run & system" tag={state.acquisition_state}>
      <div className="system-button-row">
        <button className={`instrument-action ${runState ? 'run-active' : ''}`} onClick={() => patch('/api/v1/scope/acquire', { mode: runState ? 'STOP' : 'RUN' }, (current) => ({ ...current, acquisition_state: runState ? 'STOP' : 'RUN' }))}>
          {runState ? <CircleStop size={14} /> : <Activity size={14} />}{runState ? 'STOP' : 'RUN'}
        </button>
        <button className="instrument-action" onClick={() => patch('/api/v1/scope/acquire', { mode: 'SINGLE' }, (current) => ({ ...current, acquisition_state: 'SINGLE' }))}>SINGLE</button>
        <button className="instrument-action accent-action" onClick={() => patch('/api/v1/scope/acquire', { mode: 'AUTOSCALE' }, (current) => ({ ...current, timebase_s: 0.0002, channels: { ...current.channels, 1: { ...current.channels[1], scale_v: 0.5 } } }))}><ScanLine size={13} /> AUTO</button>
      </div>
      <div className="system-button-row">
        <button className="instrument-action subtle-action" onClick={() => patch('/api/v1/scope/default', {}, () => ({
          ...createDefaultScopeState(), setup_slots: state.setup_slots, display_clear_count: state.display_clear_count,
        }))}><RotateCcw size={12} /> DEFAULT SETUP</button>
        <button className="instrument-action subtle-action" onClick={() => patch('/api/v1/scope/display/clear', {}, (current) => ({ ...current, display_clear_count: current.display_clear_count + 1 }))}>CLEAR DISPLAY</button>
      </div>
      <div className="slot-controls">
        <label>SETUP SLOT <select value={slot} onChange={(event) => setSlot(Number(event.target.value))}>{Array.from({ length: 10 }, (_, index) => <option key={index} value={index}>Slot {index}</option>)}</select></label>
        <div className="system-button-row">
          <button className="instrument-action subtle-action" onClick={() => {
            patch('/api/v1/scope/setup/slot', { action: 'save', slot }, (current) => ({ ...current, setup_slots: [...new Set([...current.setup_slots, slot])].sort() }))
          }}><Bookmark size={12} /> SAVE</button>
          <button className="instrument-action subtle-action" disabled={!state.setup_slots.includes(slot)}
            onClick={() => patch('/api/v1/scope/setup/slot', { action: 'recall', slot }, (current) => current)}><RotateCcw size={12} /> RECALL</button>
        </div>
      </div>
    </Panel>

    <Panel title="Channels" tag="1—4">
      {[1, 2, 3, 4].map((channel) => {
        const config = state.channels[channel]
        return <div className={`channel-control ${config.enabled ? '' : 'channel-muted'}`} key={channel} style={{ '--channel-color': channelColors[channel - 1] } as React.CSSProperties}>
          <button className="channel-toggle" aria-pressed={config.enabled} onClick={() => updateChannel(channel, { enabled: !config.enabled })}>
            <span className="channel-color-dot" /> CH{channel}<span className="channel-state">{config.enabled ? 'ON' : 'OFF'}</span>
          </button>
          <div className="channel-fields">
            <label className="instrument-field"><span>V / DIV</span><select value={config.scale_v} onChange={(event) => updateChannel(channel, { scale_v: Number(event.target.value) })}>{verticalSteps.map((step) => <option value={step} key={step}>{step} V/div</option>)}</select></label>
            <Field label="OFFSET" value={config.offset_v} unit="V" min={-40} max={40} step={0.01} continuous onChange={(value, isContinuous) => updateChannel(channel, { offset_v: value }, isContinuous)} />
            <div className="channel-bottom-row"><div><span className="field-caption">COUPLING</span><Segments value={config.coupling} choices={['DC', 'AC'] as const} onChange={(coupling) => updateChannel(channel, { coupling })} /></div>
              <label className="instrument-field probe-field"><span>PROBE</span><select value={config.probe} onChange={(event) => updateChannel(channel, { probe: Number(event.target.value) })}>{[1, 10, 100].map((probe) => <option key={probe} value={probe}>{probe}×</option>)}</select></label></div>
          </div>
        </div>
      })}
    </Panel>

    <Panel title="Horizontal & acquire">
      <label className="instrument-field"><span>TIMEBASE · S/DIV</span><select value={state.timebase_s} onChange={(event) => patch('/api/v1/scope/timebase', { scale_s: Number(event.target.value) }, (current) => ({ ...current, timebase_s: Number(event.target.value) }))}>{timebaseSteps.map((step) => <option value={step} key={step}>{formatSeconds(step)}</option>)}</select></label>
      <Field label="HORIZONTAL POSITION" value={state.horizontal_position_s} unit="s" min={-50} max={50} step={1e-6} continuous onChange={(value, isContinuous) => patch('/api/v1/scope/horizontal', { position_s: value }, (current) => ({ ...current, horizontal_position_s: value }), isContinuous)} />
      <span className="field-caption">ACQUIRE TYPE</span>
      <Segments value={state.acquisition} choices={['NORM', 'PEAK', 'AVER', 'HRES'] as const}
        onChange={(acquisition) => patch('/api/v1/scope/acquire', { mode: acquisition }, (current) => ({ ...current, acquisition }))} />
    </Panel>

    <Panel title="Trigger" tag={`CH${state.trigger.source}`}>
      <label className="instrument-field"><span>TRIGGER SOURCE</span><select value={state.trigger.source} onChange={(event) => {
        const source = Number(event.target.value)
        patch('/api/v1/scope/trigger', { source, level_v: state.trigger.level_v, slope: state.trigger.slope, sweep: state.trigger.sweep }, (current) => ({ ...current, trigger: { ...current.trigger, source } }))
      }}>{[1, 2, 3, 4].map((source) => <option key={source} value={source}>CH{source}</option>)}</select></label>
      <Field label="TRIGGER LEVEL" value={state.trigger.level_v} unit="V" min={-40} max={40} step={0.01} continuous onChange={(level_v, isContinuous) => patch('/api/v1/scope/trigger', { source: state.trigger.source, level_v, slope: state.trigger.slope, sweep: state.trigger.sweep }, (current) => ({ ...current, trigger: { ...current.trigger, level_v } }), isContinuous)} />
      <div className="trigger-bottom-row"><div><span className="field-caption">EDGE</span><Segments value={state.trigger.slope} choices={['POS', 'NEG'] as const}
        onChange={(slope) => patch('/api/v1/scope/trigger', { source: state.trigger.source, level_v: state.trigger.level_v, slope, sweep: state.trigger.sweep }, (current) => ({ ...current, trigger: { ...current.trigger, slope } }))} /></div>
        <div><span className="field-caption">SWEEP</span><Segments value={state.trigger.sweep} choices={['AUTO', 'NORM'] as const}
          onChange={(sweep) => patch('/api/v1/scope/trigger/sweep', { mode: sweep }, (current) => ({ ...current, trigger: { ...current.trigger, sweep } }))} /></div></div>
      <button className="instrument-action force-trigger" onClick={() => patch('/api/v1/scope/trigger/force', {}, (current) => ({ ...current }))}><Zap size={12} /> FORCE TRIGGER</button>
    </Panel>

    <Panel title="Math, FFT & cursors">
      <div className="toggle-row"><span>MATH</span><button className={`toggle-switch ${state.math.enabled ? 'on' : ''}`} aria-pressed={state.math.enabled}
        onClick={() => patch('/api/v1/scope/math', { ...state.math, enabled: !state.math.enabled }, (current) => ({ ...current, math: { ...current.math, enabled: !current.math.enabled } }))}><i /></button></div>
      <div className="math-fields"><label className="instrument-field"><span>OPERATION</span><select value={state.math.operation} onChange={(event) => {
        const operation = event.target.value as ScopeState['math']['operation']
        patch('/api/v1/scope/math', { ...state.math, operation }, (current) => ({ ...current, math: { ...current.math, operation } }))
      }}>{['ADD', 'SUBT', 'MULT'].map((operation) => <option key={operation}>{operation}</option>)}</select></label>
        <label className="instrument-field"><span>CH1</span><select value={state.math.source1} onChange={(event) => {
          const source1 = Number(event.target.value)
          patch('/api/v1/scope/math', { ...state.math, source1 }, (current) => ({ ...current, math: { ...current.math, source1 } }))
        }}>{[1, 2, 3, 4].map((channel) => <option key={channel} value={channel}>CH{channel}</option>)}</select></label>
        <label className="instrument-field"><span>CH2</span><select value={state.math.source2} onChange={(event) => {
          const source2 = Number(event.target.value)
          patch('/api/v1/scope/math', { ...state.math, source2 }, (current) => ({ ...current, math: { ...current.math, source2 } }))
        }}>{[1, 2, 3, 4].map((channel) => <option key={channel} value={channel}>CH{channel}</option>)}</select></label></div>
      <div className="toggle-row"><span>FFT · CH{state.fft.source}</span><button className={`toggle-switch ${state.fft.enabled ? 'on' : ''}`} aria-pressed={state.fft.enabled}
        onClick={() => patch('/api/v1/scope/fft', { enabled: !state.fft.enabled, source: state.fft.source }, (current) => ({ ...current, fft: { ...current.fft, enabled: !current.fft.enabled } }))}><i /></button></div>
      <label className="instrument-field"><span>FFT SOURCE</span><select value={state.fft.source} onChange={(event) => {
        const source = Number(event.target.value)
        patch('/api/v1/scope/fft', { enabled: state.fft.enabled, source }, (current) => ({ ...current, fft: { ...current.fft, source } }))
      }}>{[1, 2, 3, 4].map((channel) => <option key={channel} value={channel}>CH{channel}</option>)}</select></label>
      <div className="toggle-row"><span>CURSORS</span><button className={`toggle-switch ${state.cursors.enabled ? 'on' : ''}`} aria-pressed={state.cursors.enabled}
        onClick={() => patch('/api/v1/scope/cursors', { ...state.cursors, enabled: !state.cursors.enabled }, (current) => ({ ...current, cursors: { ...current.cursors, enabled: !current.cursors.enabled } }))}><i /></button></div>
      <div className="cursor-readouts"><span>ΔX <b>{state.cursors.x1_s == null || state.cursors.x2_s == null ? '—' : `${(state.cursors.x2_s - state.cursors.x1_s).toPrecision(3)} s`}</b></span><span>ΔY <b>{state.cursors.y1_v == null || state.cursors.y2_v == null ? '—' : `${(state.cursors.y2_v - state.cursors.y1_v).toPrecision(3)} V`}</b></span></div>
    </Panel>

    <Panel title="Gen Out" tag={state.wgen.enabled ? 'OUTPUT ON' : 'OUTPUT OFF'}>
      <div className="toggle-row"><span>OUTPUT</span><button className={`toggle-switch ${state.wgen.enabled ? 'on' : ''}`} aria-pressed={state.wgen.enabled}
        onClick={() => patch('/api/v1/scope/wgen', { ...state.wgen, enabled: !state.wgen.enabled }, (current) => ({ ...current, wgen: { ...current.wgen, enabled: !current.wgen.enabled } }))}><i /></button></div>
      <label className="instrument-field"><span>WAVEFORM</span><select value={state.wgen.function} onChange={(event) => {
        const waveform = event.target.value as ScopeState['wgen']['function']
        patch('/api/v1/scope/wgen', { enabled: state.wgen.enabled, function: waveform, freq_hz: state.wgen.freq_hz, vpp: state.wgen.vpp, offset_v: state.wgen.offset_v }, (current) => ({ ...current, wgen: { ...current.wgen, function: waveform } }))
      }}>{['SIN', 'SQU', 'RAMP', 'DC'].map((waveform) => <option key={waveform}>{waveform}</option>)}</select></label>
      <Field label="FREQUENCY" value={state.wgen.freq_hz} unit="Hz" min={0.1} max={20_000_000} step={1} continuous onChange={(freq_hz, isContinuous) => patch('/api/v1/scope/wgen', { ...state.wgen, freq_hz }, (current) => ({ ...current, wgen: { ...current.wgen, freq_hz } }), isContinuous)} />
      <Field label="AMPLITUDE" value={state.wgen.vpp} unit="Vpp" min={0.02} max={5} step={0.01} continuous onChange={(vpp, isContinuous) => patch('/api/v1/scope/wgen', { ...state.wgen, vpp }, (current) => ({ ...current, wgen: { ...current.wgen, vpp } }), isContinuous)} />
      <Field label="DC OFFSET" value={state.wgen.offset_v} unit="V" min={-2.5} max={2.5} step={0.01} continuous onChange={(offset_v, isContinuous) => patch('/api/v1/scope/wgen', { ...state.wgen, offset_v }, (current) => ({ ...current, wgen: { ...current.wgen, offset_v } }), isContinuous)} />
    </Panel>
  </aside>
}
