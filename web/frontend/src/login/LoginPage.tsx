import { FormEvent, useEffect, useState } from 'react'
import { ArrowRight, Eye, EyeOff, GraduationCap, Lock, ShieldCheck, User } from 'lucide-react'
import './login.css'

export type Role = 'student' | 'admin'
// The server checks the password and keeps the session (an HttpOnly cookie);
// this copy only remembers who is signed in and when the session ends.
export interface Session { username: string; role: Role; expires_at: number | null }

const SESSION_KEY = 'benchbridge.session'

export function loadSession(): Session | null {
  try {
    const raw = sessionStorage.getItem(SESSION_KEY)
    const session = raw ? (JSON.parse(raw) as Session) : null
    if (!session || (session.expires_at && session.expires_at * 1000 <= Date.now())) return null
    return session
  } catch {
    return null
  }
}

export function saveSession(session: Session) {
  sessionStorage.setItem(SESSION_KEY, JSON.stringify(session))
}

export function clearSession() {
  sessionStorage.removeItem(SESSION_KEY)
}

const INSTRUMENTS = [
  { tag: 'SCOPE', model: 'DSOX1204G', readout: '1.000 kHz', hue: 'gold' },
  { tag: 'PSU', model: 'E36103B', readout: '5.000 V', hue: 'rose' },
  { tag: 'FGEN', model: '33522B', readout: 'SINE 2 Vpp', hue: 'sky' },
  { tag: 'DMM', model: '34461A', readout: '4.9987 V', hue: 'mint' },
]

const TAGLINES = [
  'Turn a knob from anywhere on the lab network.',
  'Ask in plain English — “set the PSU to 5 V”.',
  'Every command checked, read back, and logged.',
]

function Waveform() {
  // Two traces across an oscilloscope graticule: a damped sine and a square wave.
  const sine = Array.from({ length: 241 }, (_, i) => {
    const x = (i / 240) * 1000
    const y = 150 + Math.sin(i / 9) * 70 * Math.exp(-i / 420)
    return `${i ? 'L' : 'M'}${x.toFixed(1)},${y.toFixed(1)}`
  }).join(' ')
  let square = 'M0,250'
  for (let x = 0, high = true; x < 1000; x += 62.5, high = !high) {
    const y = high ? 228 : 262
    square += ` L${x.toFixed(1)},${y} L${(x + 62.5).toFixed(1)},${y}`
  }
  return (
    <svg className="kl-wave" viewBox="0 0 1000 300" preserveAspectRatio="none" aria-hidden="true">
      <defs>
        <linearGradient id="kl-fade" x1="0" x2="1">
          <stop offset="0" stopColor="#f5c76b" stopOpacity="0" />
          <stop offset=".25" stopColor="#f5c76b" />
          <stop offset="1" stopColor="#ffe3a3" />
        </linearGradient>
        <filter id="kl-glow"><feGaussianBlur stdDeviation="3.2" /></filter>
      </defs>
      <path className="kl-trace kl-trace-blur" d={sine} filter="url(#kl-glow)" />
      <path className="kl-trace" d={sine} />
      <path className="kl-trace kl-trace-square" d={square} />
    </svg>
  )
}

export default function LoginPage({ onLogin }: { onLogin: (session: Session) => void }) {
  const [role, setRole] = useState<Role>('student')
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [showPassword, setShowPassword] = useState(false)
  const [error, setError] = useState('')
  const [shake, setShake] = useState(0)
  const [busy, setBusy] = useState(false)
  const [tagline, setTagline] = useState(0)

  useEffect(() => {
    const id = window.setInterval(() => setTagline((t) => (t + 1) % TAGLINES.length), 3800)
    return () => window.clearInterval(id)
  }, [])

  function switchRole(next: Role) {
    setRole(next)
    setError('')
  }

  async function submit(event: FormEvent) {
    event.preventDefault()
    const name = username.trim().toLowerCase()
    if (!name || !password) {
      setError('Enter your username and password.')
      setShake((s) => s + 1)
      return
    }
    setBusy(true)
    let failure = ''
    try {
      const response = await fetch('/api/auth/login', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ username: name, password, role }),
      })
      const body = await response.json().catch(() => ({}))
      if (response.ok) {
        const session: Session = { username: body.username, role: body.role, expires_at: body.expires_at ?? null }
        saveSession(session)
        window.setTimeout(() => onLogin(session), 650)
        return
      }
      failure = typeof body.detail === 'string' ? body.detail : 'Those credentials do not match. Try again.'
    } catch {
      failure = 'The bench server is not answering. Check that BenchBridge is running.'
    }
    setBusy(false)
    setError(failure)
    setShake((s) => s + 1)
  }

  return (
    <div className={`kl-root ${busy ? 'kl-leaving' : ''}`}>
      {/* ───────── Story side ───────── */}
      <section className="kl-hero" aria-label="About BenchBridge">
        <div className="kl-photo" />
        <div className="kl-tint" />
        <div className="kl-grid" />
        <Waveform />
        <div className="kl-scan" />

        <header className="kl-hero-top">
          <span className="kl-chip"><span className="kl-live" /> Bench online</span>
          <span className="kl-studio">Karunya Innovation &amp; Design Studio</span>
        </header>

        <div className="kl-hero-copy">
          <p className="kl-kicker">BenchBridge · Remote Electronics Lab</p>
          <h1>
            Four instruments.<br />
            <em>One conversation.</em>
          </h1>
          <p className="kl-lede">
            Drive a real Keysight bench — oscilloscope, power supply, function generator and multimeter —
            from your browser, or simply ask the lab assistant.
          </p>
          <p className="kl-tagline" key={tagline}>
            <span className="kl-prompt">›</span> {TAGLINES[tagline]}
          </p>

          <ul className="kl-instruments">
            {INSTRUMENTS.map((inst, i) => (
              <li key={inst.tag} className={`kl-inst kl-${inst.hue}`} style={{ animationDelay: `${0.5 + i * 0.12}s` }}>
                <span className="kl-inst-tag">{inst.tag}</span>
                <span className="kl-inst-read">{inst.readout}</span>
                <span className="kl-inst-model">{inst.model}</span>
              </li>
            ))}
          </ul>
        </div>

        <footer className="kl-hero-foot">
          <span><ShieldCheck size={14} /> Safety-limited · interlocked · fully audited</span>
          <a href="https://commons.wikimedia.org/wiki/File:Electronics_workbench.jpg" target="_blank" rel="noreferrer">
            Photo: James Bastow, CC BY-SA 2.0
          </a>
        </footer>
      </section>

      {/* ───────── Sign-in side ───────── */}
      <main className="kl-panel">
        <div className="kl-panel-inner">
          <div className="kl-brand">
            <span className="kl-wordmark">KIDS</span>
            <span className="kl-rule" />
            <span className="kl-product">BenchBridge</span>
          </div>

          <h2 className="kl-welcome">Welcome back</h2>
          <p className="kl-sub">Sign in to step up to the bench</p>

          <div className="kl-roles" role="tablist" aria-label="Sign in as">
            <span className={`kl-roles-pill ${role}`} aria-hidden="true" />
            <button type="button" role="tab" aria-selected={role === 'student'} onClick={() => switchRole('student')}>
              <GraduationCap size={16} /> Student
            </button>
            <button type="button" role="tab" aria-selected={role === 'admin'} onClick={() => switchRole('admin')}>
              <ShieldCheck size={16} /> Admin
            </button>
          </div>

          <form className="kl-card" onSubmit={submit} key={shake} data-shake={shake > 0} noValidate>
            <label className="kl-field">
              <span>Username</span>
              <div className="kl-input">
                <User size={17} />
                <input
                  autoFocus
                  autoComplete="username"
                  placeholder={role === 'admin' ? 'Enter admin username' : 'Enter your student username'}
                  value={username}
                  onChange={(e) => { setUsername(e.target.value); setError('') }}
                />
              </div>
            </label>

            <label className="kl-field">
              <span>Password</span>
              <div className="kl-input">
                <Lock size={17} />
                <input
                  type={showPassword ? 'text' : 'password'}
                  autoComplete="current-password"
                  placeholder="Enter your password"
                  value={password}
                  onChange={(e) => { setPassword(e.target.value); setError('') }}
                />
                <button type="button" className="kl-eye" onClick={() => setShowPassword((v) => !v)}
                  aria-label={showPassword ? 'Hide password' : 'Show password'}>
                  {showPassword ? <EyeOff size={17} /> : <Eye size={17} />}
                </button>
              </div>
            </label>

            <p className="kl-error" role="alert">{error}</p>

            <button className="kl-submit" type="submit" disabled={busy}>
              {busy ? <span className="kl-spinner" /> : <>Sign in as {role === 'admin' ? 'Admin' : 'Student'} <ArrowRight size={17} /></>}
            </button>

            <p className="kl-hint">
              {role === 'admin'
                ? 'Admin access is for lab coordinators managing the bench.'
                : 'Use the credentials issued by your KIDS lab coordinator.'}
            </p>
          </form>

          <p className="kl-quote">“Measure twice, power once.”</p>
        </div>
      </main>
    </div>
  )
}
