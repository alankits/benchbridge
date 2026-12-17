import { useCallback, useEffect, useRef, useState } from 'react'
import { scopeApi, type ScopeCommand, type Waveform } from './scopeApi'
import { createDefaultScopeState, type ScopeState } from './scopeModel'
import type { SafetyIssue } from './SafetyIssueDialog'

export type Toast = { id: number; message: string }
export type DeviceSnapshot = {
  device_id: string
  type: 'oscilloscope' | 'psu' | 'fgen' | 'dmm' | 'matrix'
  model: string
  backend: 'sim' | 'hardware'
  enabled: boolean
  connected: boolean
  identity?: string | null
  error?: string | null
  safety?: Record<string, unknown>
  state: Record<string, unknown>
}

export function useInstrumentSync(pollingEnabled: boolean) {
  const [state, setState] = useState<ScopeState>(() => createDefaultScopeState())
  const [instrumentOnline, setInstrumentOnline] = useState<boolean | null>(null)
  const [pendingCount, setPendingCount] = useState(0)
  const [toast, setToast] = useState<Toast | null>(null)
  const [issue, setIssue] = useState<SafetyIssue | null>(null)
  const [waveform, setWaveform] = useState<Waveform | null>(null)
  const [measurements, setMeasurements] = useState<Record<string, number | null>>({})
  const [measurementChannel, setMeasurementChannel] = useState(1)
  const [devices, setDevices] = useState<DeviceSnapshot[]>([])
  const writeQueue = useRef(Promise.resolve())
  const toastTimer = useRef<number | null>(null)
  const retryTimer = useRef<number | null>(null)
  const reconnectDelay = useRef(400)

  const applyState = useCallback((next: ScopeState) => {
    setState(next)
    setInstrumentOnline(next.connected === true)
  }, [])

  const optimistic = useCallback((update: (current: ScopeState) => ScopeState) => {
    setState(update)
  }, [])

  const mergeCursors = useCallback((cursors: ScopeState['cursors']) => {
    setState((current) => ({ ...current, cursors }))
  }, [])

  const reloadState = useCallback(async (refresh = false) => {
    try {
      const next = await scopeApi.state(refresh)
      applyState(next)
      return next
    } catch (error) {
      setInstrumentOnline(false)
      throw error
    }
  }, [applyState])

  const showError = useCallback((message: string) => {
    setToast({ id: Date.now(), message })
    if (toastTimer.current != null) window.clearTimeout(toastTimer.current)
    toastTimer.current = window.setTimeout(() => setToast(null), 4200)
  }, [])

  const execute = useCallback((command: ScopeCommand) => {
    setPendingCount((count) => count + 1)
    writeQueue.current = writeQueue.current.then(async () => {
      try {
        await scopeApi.command(command)
        await reloadState()
      } catch (error) {
        try { await reloadState() } catch { /* Keep the last confirmed snapshot if the API is offline. */ }
        const message = error instanceof Error ? error.message : 'Instrument command failed'
        // A safety refusal (HTTP 400) opens the pop-up with the command, so it can be corrected and resent.
        if ((error as { status?: number }).status === 400) setIssue({ id: Date.now(), message, request: command })
        else showError(message)
      } finally {
        setPendingCount((count) => Math.max(0, count - 1))
      }
    })
    return writeQueue.current
  }, [reloadState, showError])

  const refreshNow = useCallback(async () => {
    if (pendingCount > 0 || instrumentOnline !== true) return
    try {
      applyState(await scopeApi.state(true))
      const [waveformResult, ...values] = await Promise.all([
        scopeApi.waveform(state.trigger.source, 1000),
        ...['frequency', 'vpp', 'vrms', 'mean'].map((quantity) => scopeApi.measure(1, quantity)),
      ])
      if (waveformResult.status === 'ok' && waveformResult.data) setWaveform(waveformResult.data)
      setMeasurementChannel(1)
      setMeasurements(Object.fromEntries(values.map((result, index) => [
        ['frequency', 'vpp', 'vrms', 'mean'][index], result.data?.value ?? null,
      ])))
    } catch (error) {
      showError(error instanceof Error ? error.message : 'Instrument refresh failed')
    }
  }, [applyState, instrumentOnline, pendingCount, showError, state.trigger.source])

  const measureChannel = useCallback(async (channel: number) => {
    try {
      const quantities = ['frequency', 'vpp', 'vrms', 'mean']
      const values = await Promise.all(quantities.map((quantity) => scopeApi.measure(channel, quantity)))
      setMeasurementChannel(channel)
      setMeasurements(Object.fromEntries(values.map((result, index) => [quantities[index], result.data?.value ?? null])))
    } catch (error) {
      showError(error instanceof Error ? error.message : `CH${channel} measurement failed`)
    }
  }, [showError])

  useEffect(() => {
    let stopped = false
    let socket: WebSocket | null = null
    const connect = () => {
      if (stopped) return
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      socket = new WebSocket(`${protocol}//${window.location.host}/ws/scope`)
      socket.onopen = () => { reconnectDelay.current = 400 }
      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(event.data) as { type?: string; state?: ScopeState; devices?: DeviceSnapshot[] }
          if (message.type === 'state_patch' && message.state) applyState(message.state)
          if (message.type === 'state_patch' && message.devices) setDevices(message.devices)
        } catch { /* Ignore malformed event and retain last confirmed state. */ }
      }
      socket.onclose = socket.onerror = () => {
        if (stopped) return
        retryTimer.current = window.setTimeout(connect, reconnectDelay.current)
        reconnectDelay.current = Math.min(8000, reconnectDelay.current * 2)
      }
    }
    void reloadState().catch(() => undefined)
    void scopeApi.cursors().then(mergeCursors).catch(() => undefined)
    connect()
    return () => {
      stopped = true
      socket?.close()
      if (retryTimer.current != null) window.clearTimeout(retryTimer.current)
      if (toastTimer.current != null) window.clearTimeout(toastTimer.current)
    }
  }, [applyState, mergeCursors, reloadState])

  useEffect(() => {
    if (!pollingEnabled || instrumentOnline !== true) return
    let active = true
    let timer: number
    const poll = async () => {
      if (pendingCount === 0) {
        try { applyState(await scopeApi.state(true)) } catch { /* Retain the last confirmed hardware state. */ }
        await refreshNowQuietly()
      }
      if (active) timer = window.setTimeout(() => void poll(), 2500)
    }
    const refreshNowQuietly = async () => {
      try {
        const [waveformResult, ...values] = await Promise.all([
          scopeApi.waveform(state.trigger.source, 1000),
          ...['frequency', 'vpp', 'vrms', 'mean'].map((quantity) => scopeApi.measure(1, quantity)),
        ])
        if (!active) return
        if (waveformResult.status === 'ok' && waveformResult.data) setWaveform(waveformResult.data)
        setMeasurementChannel(1)
        setMeasurements(Object.fromEntries(values.map((result, index) => [
          ['frequency', 'vpp', 'vrms', 'mean'][index], result.data?.value ?? null,
        ])))
      } catch { /* Leave the last successful display while the instrument is busy. */ }
    }
    timer = window.setTimeout(() => void poll(), 2500)
    return () => { active = false; window.clearTimeout(timer) }
  }, [pollingEnabled, instrumentOnline, pendingCount, refreshNow, state.trigger.source, applyState])

  return { state, setState: applyState, optimistic, instrumentOnline, pending: pendingCount > 0, waveform, measurements, measurementChannel, devices, setDevices, toast, clearToast: () => setToast(null), issue, clearIssue: () => setIssue(null), execute, reloadState, refreshNow, measureChannel, showError }
}
