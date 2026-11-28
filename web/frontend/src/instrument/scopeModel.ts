export const channelColors = ['#facc15', '#22c55e', '#38bdf8', '#f43f5e'] as const
export const verticalSteps = [0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5, 1, 2, 5, 10]
export const timebaseSteps = [5e-9, 1e-8, 2e-8, 5e-8, 1e-7, 2e-7, 5e-7, 1e-6, 2e-6, 5e-6, 1e-5, 2e-5, 5e-5, 1e-4, 2e-4, 5e-4, 1e-3, 2e-3, 5e-3, 1e-2, 2e-2, 5e-2, 0.1, 0.2, 0.5, 1, 2, 5, 10, 20, 50]

export function formatMeasurementValue(value: number | null) {
  if (value == null) return 'No signal'
  if (value !== 0 && (Math.abs(value) < 0.001 || Math.abs(value) >= 1e7)) return value.toExponential(3)
  return value.toLocaleString(undefined, { maximumFractionDigits: 6 })
}

export type ChannelState = {
  enabled: boolean
  scale_v: number
  offset_v: number
  coupling: 'DC' | 'AC'
  probe: number
  bw_limit: boolean
  invert: boolean
}

export type ScopeState = {
  connected?: boolean
  channels: Record<number, ChannelState>
  timebase_s: number
  horizontal_position_s: number
  acquisition: 'NORM' | 'PEAK' | 'AVER' | 'HRES'
  acquisition_state: 'RUN' | 'STOP' | 'SINGLE'
  trigger: { source: number; level_v: number; slope: 'POS' | 'NEG'; sweep: 'AUTO' | 'NORM' }
  math: { operation: 'ADD' | 'SUBT' | 'MULT'; enabled: boolean; source1: number; source2: number }
  fft: { enabled: boolean; source: number }
  cursors: { enabled: boolean; x1_s: number | null; x2_s: number | null; y1_v: number | null; y2_v: number | null }
  wgen: { enabled: boolean; function: 'SIN' | 'SQU' | 'RAMP' | 'DC'; freq_hz: number; vpp: number; offset_v: number }
  setup_slots: number[]
  display_clear_count: number
}

export function createDefaultScopeState(): ScopeState {
  return {
    channels: Object.fromEntries([1, 2, 3, 4].map((channel) => [channel, {
      enabled: channel === 1,
      scale_v: 1,
      offset_v: 0,
      coupling: 'DC' as const,
      probe: 10,
      bw_limit: false,
      invert: false,
    }])) as Record<number, ChannelState>,
    timebase_s: 0.0002,
    horizontal_position_s: 0,
    acquisition: 'NORM',
    acquisition_state: 'RUN',
    trigger: { source: 1, level_v: 1.25, slope: 'POS', sweep: 'AUTO' },
    math: { operation: 'ADD', enabled: false, source1: 1, source2: 2 },
    fft: { enabled: false, source: 1 },
    cursors: { enabled: false, x1_s: null, x2_s: null, y1_v: null, y2_v: null },
    wgen: { enabled: false, function: 'SIN', freq_hz: 1000, vpp: 1, offset_v: 0 },
    setup_slots: [],
    display_clear_count: 0,
  }
}

export type LocalCommand = { method: 'GET' | 'POST'; path: string; body?: Record<string, unknown> }
