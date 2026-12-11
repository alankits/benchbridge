import type { ScopeState } from './scopeModel'

export type ApiEnvelope<T> = { status: 'ok' | 'refused' | 'error'; data?: T; call_id?: number; reason?: string; source?: string }
export type Waveform = { channel: number; points: number; min_v: number; max_v: number; time_s: number[]; voltage_v: number[] }
export type Measurement = { channel: number; quantity: string; value: number | null; unit: string }
export type MeasurementQuantity = 'frequency' | 'period' | 'vpp' | 'vrms' | 'mean' | 'max' | 'min' | 'duty_cycle' | 'rise_time'
export type ScopeCommand =
  | { method: 'POST'; path: '/api/v1/scope/channel'; body: { channel: number; enabled?: boolean; scale_v?: number; offset_v?: number; coupling?: 'DC' | 'AC'; probe?: number; bw_limit?: boolean; invert?: boolean } }
  | { method: 'POST'; path: '/api/v1/scope/timebase'; body: { scale_s: number } }
  | { method: 'POST'; path: '/api/v1/scope/horizontal'; body: { position_s: number } }
  | { method: 'POST'; path: '/api/v1/scope/trigger'; body: { source: number; level_v: number; slope: 'POS' | 'NEG'; sweep?: 'AUTO' | 'NORM' } }
  | { method: 'POST'; path: '/api/v1/scope/trigger/sweep'; body: { mode: 'AUTO' | 'NORM' } }
  | { method: 'POST'; path: '/api/v1/scope/trigger/force'; body: Record<string, never> }
  | { method: 'POST'; path: '/api/v1/scope/math'; body: { operation: 'ADD' | 'SUBT' | 'MULT'; enabled: boolean; source1: number; source2: number } }
  | { method: 'POST'; path: '/api/v1/scope/fft'; body: { enabled: boolean; source: number } }
  | { method: 'POST'; path: '/api/v1/scope/cursors'; body: { enabled: boolean; x1_s?: number | null; x2_s?: number | null; y1_v?: number | null; y2_v?: number | null } }
  | { method: 'POST'; path: '/api/v1/scope/setup/slot'; body: { action: 'save' | 'recall'; slot: number } }
  | { method: 'POST'; path: '/api/v1/scope/wgen'; body: { enabled: boolean; function: 'SIN' | 'SQU' | 'RAMP' | 'DC'; freq_hz: number; vpp: number; offset_v: number } }
  | { method: 'POST'; path: '/api/v1/scope/acquire'; body: { mode: 'RUN' | 'STOP' | 'SINGLE' | 'AUTOSCALE' | 'NORM' | 'PEAK' | 'AVER' | 'HRES' } }
  | { method: 'POST'; path: '/api/v1/scope/default' | '/api/v1/scope/display/clear'; body: Record<string, never> }

async function request<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, init)
  if (!response.ok) {
    const body = await response.json().catch(() => null) as { detail?: string; error?: { message?: string } } | null
    throw Object.assign(new Error(body?.detail ?? body?.error?.message ?? `Request failed (${response.status})`), { status: response.status })
  }
  return response.json() as Promise<T>
}

export const scopeApi = {
  state: (refresh = false) => request<ScopeState>(`/api/v1/scope/state${refresh ? '?refresh=true' : ''}`),
  cursors: () => request<ScopeState['cursors']>('/api/v1/scope/cursors'),
  measure: (channel = 1, quantity: MeasurementQuantity | string = 'vpp') => request<ApiEnvelope<Measurement>>(`/api/v1/scope/measure?channel=${channel}&quantity=${encodeURIComponent(quantity)}`),
  clearMeasurements: () => request<ApiEnvelope<{ cleared: boolean }>>('/api/v1/scope/measure/clear', { method: 'POST' }),
  waveform: async (channel = 1, points = 1000) => {
    const payload = await request<ApiEnvelope<Waveform> & Partial<Waveform>>(`/api/v1/scope/waveform?channel=${channel}&points=${points}`)
    const data = payload.data ?? (Array.isArray(payload.time_s) && Array.isArray(payload.voltage_v)
      ? {
          channel: payload.channel ?? channel,
          points: payload.points ?? Math.min(payload.time_s.length, payload.voltage_v.length),
          min_v: payload.min_v ?? Math.min(...payload.voltage_v),
          max_v: payload.max_v ?? Math.max(...payload.voltage_v),
          time_s: payload.time_s,
          voltage_v: payload.voltage_v,
        }
      : undefined)
    return { ...payload, data }
  },
  screenshot: async () => {
    const payload = await request<ApiEnvelope<{ path?: string; url?: string }> & { path?: string; url?: string }>(
      '/api/v1/scope/screenshot', { method: 'POST' },
    )
    const data = payload.data ?? {}
    const path = data.path ?? payload.path
    const filename = path?.split('/').pop()
    const url = data.url ?? payload.url ?? (filename ? `/screenshots/${filename}` : undefined)
    return { ...payload, data: { ...data, path, url } }
  },
  command: (command: ScopeCommand) => request<ApiEnvelope<Record<string, unknown>>>(command.path, {
    method: command.method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(command.body),
  }),
  get: <T,>(path: string) => request<T>(path),
  post: <T,>(path: string, body?: unknown) => request<T>(path, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body ?? {}),
  }),
}
