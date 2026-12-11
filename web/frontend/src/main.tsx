import React, { useEffect, useState } from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import LoginPage, { Session, clearSession, loadSession } from './login/LoginPage'
import './styles.css'

const SIGNED_OUT = 'benchbridge:signed-out'

// Any API answer of 401 means the server session is gone (time limit reached,
// server restarted, or logged out elsewhere): go back to the login page.
const nativeFetch = window.fetch.bind(window)
window.fetch = async (input, init) => {
  const response = await nativeFetch(input, init)
  const url = typeof input === 'string' ? input : input instanceof URL ? input.pathname : input.url
  if (response.status === 401 && url.includes('/api/') && !url.includes('/api/auth/')) {
    window.dispatchEvent(new Event(SIGNED_OUT))
  }
  return response
}

function DemoBanner() {
  const [demo, setDemo] = useState(false)
  useEffect(() => {
    void nativeFetch('/api/health').then((r) => r.json()).then((body) => setDemo(body?.public_demo === true)).catch(() => undefined)
  }, [])
  if (!demo) return null
  return (
    <div className="demo-banner" role="note">
      Public demo: this is the <b>simulator</b>. No real instruments are connected; a hidden simulated part sits on the PSU for you to identify.
    </div>
  )
}

function Root() {
  const [session, setSession] = useState<Session | null>(loadSession)
  const [notice, setNotice] = useState('')
  const endLocal = (message = '') => { clearSession(); setSession(null); setNotice(message) }
  const logout = () => {
    void nativeFetch('/api/auth/logout', { method: 'POST' }).catch(() => undefined)
    endLocal()
  }

  useEffect(() => {
    const onSignedOut = () => endLocal('Your session ended. Sign in again.')
    window.addEventListener(SIGNED_OUT, onSignedOut)
    return () => window.removeEventListener(SIGNED_OUT, onSignedOut)
  }, [])

  useEffect(() => {
    if (!session) return
    // Confirm the server still knows this session (it may have restarted).
    void nativeFetch('/api/auth/me').then((response) => {
      if (response.status === 401) endLocal('Your session ended. Sign in again.')
    }).catch(() => undefined)
    if (!session.expires_at) return
    const remaining = session.expires_at * 1000 - Date.now()
    const timer = window.setTimeout(() => endLocal('Session time limit reached: outputs were switched off. Sign in again.'),
      Math.max(remaining, 0))
    return () => window.clearTimeout(timer)
  }, [session])

  if (session) return <><DemoBanner /><App session={session} onLogout={logout} /></>
  return (
    <>
      <DemoBanner />
      {notice && <div className="session-notice" role="status" onClick={() => setNotice('')}>{notice}</div>}
      <LoginPage onLogin={(next) => { setNotice(''); setSession(next) }} />
    </>
  )
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <Root />
  </React.StrictMode>,
)
