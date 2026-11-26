import { useCallback, useEffect, useRef, useState } from 'react'
import { scopeApi, type ScopeCommand, type Waveform } from './scopeApi'
import { createDefaultScopeState, type ScopeState } from './scopeModel'

export type ConnectionState = 'Connected' | 'Reconnecting' | 'Offline'
export type Toast = { id: number; message: string }

export function useInstrumentSync() {
  const [state, setState] = useState<ScopeState>(() => createDefaultScopeState())
  const [connection, setConnection] = useState<ConnectionState>('Reconnecting')
  const [pendingCount, setPendingCount] = useState(0)
  const [toast, setToast] = useState<Toast | null>(null)
  const [waveform, setWaveform] = useState<Waveform | null>(null)
  const [measurements, setMeasurements] = useState<Record<string, number | null>>({})
  const writeQueue = useRef(Promise.resolve())
  const toastTimer = useRef<number | null>(null)
  const retryTimer = useRef<number | null>(null)
  const reconnectDelay = useRef(400)

  const applyState = useCallback((next: ScopeState) => {
    setState(next)
  }, [])

  const optimistic = useCallback((update: (current: ScopeState) => ScopeState) => {
    setState(update)
  }, [])

  const mergeCursors = useCallback((cursors: ScopeState['cursors']) => {
    setState((current) => ({ ...current, cursors }))
  }, [])

  const reloadState = useCallback(async () => {
    const next = await scopeApi.state()
    applyState(next)
    return next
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
        showError(error instanceof Error ? error.message : 'Instrument command failed')
      } finally {
        setPendingCount((count) => Math.max(0, count - 1))
      }
    })
    return writeQueue.current
  }, [reloadState, showError])

  useEffect(() => {
    let stopped = false
    let socket: WebSocket | null = null
    const connect = () => {
      if (stopped) return
      setConnection(reconnectDelay.current >= 4000 ? 'Offline' : 'Reconnecting')
      const protocol = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
      socket = new WebSocket(`${protocol}//${window.location.host}/ws/scope`)
      socket.onopen = () => { reconnectDelay.current = 400; setConnection('Connected') }
      socket.onmessage = (event) => {
        try {
          const message = JSON.parse(event.data) as { type?: string; state?: ScopeState }
          if (message.type === 'state_patch' && message.state) applyState(message.state)
        } catch { /* Ignore malformed event and retain last confirmed state. */ }
      }
      socket.onclose = socket.onerror = () => {
        if (stopped) return
        setConnection(reconnectDelay.current >= 4000 ? 'Offline' : 'Reconnecting')
        retryTimer.current = window.setTimeout(connect, reconnectDelay.current)
        reconnectDelay.current = Math.min(8000, reconnectDelay.current * 2)
      }
    }
    void reloadState().catch(() => setConnection('Offline'))
    void scopeApi.cursors().then(mergeCursors).catch(() => undefined)
    void Promise.all(['frequency', 'vpp', 'vrms', 'mean'].map(async (quantity) => {
      try {
        const result = await scopeApi.measure(1, quantity)
        return [quantity, result.data?.value ?? null] as const
      } catch { return [quantity, null] as const }
    })).then((values) => setMeasurements(Object.fromEntries(values)))
    connect()
    return () => {
      stopped = true
      socket?.close()
      if (retryTimer.current != null) window.clearTimeout(retryTimer.current)
      if (toastTimer.current != null) window.clearTimeout(toastTimer.current)
    }
  }, [applyState, mergeCursors, reloadState])

  useEffect(() => {
    let active = true
    let timer: number
    const channel = state.trigger.source
    const poll = async () => {
      if (pendingCount === 0 && connection === 'Connected') {
        try {
          const result = await scopeApi.waveform(channel, 1000)
          if (active && result.status === 'ok' && result.data) setWaveform(result.data)
        } catch { /* Scope may be acquiring or temporarily busy. */ }
      }
      if (active) timer = window.setTimeout(() => void poll(), 1800)
    }
    void poll()
    return () => { active = false; window.clearTimeout(timer) }
  }, [connection, pendingCount, state.trigger.source])

  return { state, setState: applyState, optimistic, connection, pending: pendingCount > 0, waveform, measurements, toast, clearToast: () => setToast(null), execute, reloadState, showError }
}
