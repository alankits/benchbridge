import { FormEvent, useEffect, useState } from 'react'
import { Activity, ArrowRight, Bot, Check, Eye, EyeOff, GraduationCap, Lock, OctagonX, ShieldCheck, User } from 'lucide-react'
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

// Illustrative agent runs that loop on the hero: a request, the steps it takes, and the checked result.
type Step = { tag: 'SCOPE' | 'PSU' | 'FGEN' | 'DMM' | 'SAFETY'; text: string; refused?: boolean }
const RUNS: { prompt: string; steps: Step[]; result: string }[] = [
  {
    prompt: 'Find the -3 dB point of the RC filter on CH2',
    steps: [
      { tag: 'SAFETY', text: 'Amplitude and load inside bench limits' },
      { tag: 'FGEN', text: 'Sine, 1 Vpp, sweep 100 Hz to 10 kHz' },
      { tag: 'SCOPE', text: 'Measure CH2 Vpp at each frequency' },
    ],
    result: 'Corner at 1.59 kHz, matching R = 1 kΩ, C = 100 nF',
  },
  {
    prompt: 'Set the PSU to 5 V and check it with the multimeter',
    steps: [
      { tag: 'SAFETY', text: 'Voltage and current limit approved' },
      { tag: 'PSU', text: '5.000 V, 0.100 A limit, output on' },
      { tag: 'DMM', text: 'DC volts, auto range, read back' },
    ],
    result: 'Measured 4.9987 V, within 0.03 % of the set point',
  },
  {
    prompt: 'Put 30 V on the board',
    steps: [
      { tag: 'SAFETY', text: 'Refused: above the bench voltage limit', refused: true },
      { tag: 'PSU', text: 'No command sent, output left as it was' },
    ],
    result: 'Explained the limit and offered a safe setting instead',
  },
]

const HUE: Record<Step['tag'], string> = { SCOPE: 'gold', PSU: 'rose', FGEN: 'sky', DMM: 'mint', SAFETY: 'mint' }

function AgentRun() {
  const [index, setIndex] = useState(0)
  useEffect(() => {
    const id = window.setInterval(() => setIndex((i) => (i + 1) % RUNS.length), 7000)
    return () => window.clearInterval(id)
  }, [])
  const run = RUNS[index]
  // key={index} remounts the card so the staggered CSS animations replay for each run.
  return (
    <div className="kl-run" key={index} aria-label="Example of the agent at work">
      <div className="kl-run-head"><Bot size={14} /> Bench agent <span>live example</span></div>
      <p className="kl-run-prompt"><span className="kl-prompt">›</span> {run.prompt}</p>
      <ol className="kl-steps">
        {run.steps.map((step, i) => (
          <li key={i} className={`kl-step kl-${step.refused ? 'red' : HUE[step.tag]}`} style={{ animationDelay: `${0.9 + i * 0.7}s` }}>
            <span className="kl-step-tag">{step.tag}</span>
            <span className="kl-step-text">{step.text}</span>
            {step.refused ? <OctagonX size={14} /> : <Check size={14} />}
          </li>
        ))}
      </ol>
      <p className="kl-run-result" style={{ animationDelay: `${0.9 + run.steps.length * 0.7}s` }}>
        <ShieldCheck size={14} /> {run.result}
      </p>
    </div>
  )
}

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
      {/* Story side */}
      <section className="kl-hero" aria-label="About BenchBridge">
        <div className="kl-photo" />
        <div className="kl-tint" />
        <div className="kl-grid" />
        <Waveform />
        <div className="kl-scan" />

        <header className="kl-hero-top">
          <span className="kl-chip"><span className="kl-live" /> Bench online</span>
          <span className="kl-studio">Real instruments · Real signals</span>
        </header>

        <div className="kl-hero-copy">
          <p className="kl-kicker">BenchBridge · An agent for a real electronics bench</p>
          <h1>
            Four instruments.<br />
            <em>One conversation.</em>
          </h1>
          <p className="kl-lede">
            Say what you want to measure. The agent plans the steps, drives a Keysight oscilloscope,
            power supply, function generator and multimeter, reads every result back, and refuses
            anything unsafe before it reaches the hardware.
          </p>
          <AgentRun />
        </div>

        <footer className="kl-hero-foot">
          <span><ShieldCheck size={14} /> Safety-gated · read back · fully audited</span>
          <a href="https://commons.wikimedia.org/wiki/File:Electronics_workbench.jpg" target="_blank" rel="noreferrer">
            Photo: James Bastow, CC BY-SA 2.0
          </a>
        </footer>
      </section>

      {/* Sign-in side */}
      <main className="kl-panel">
        <div className="kl-panel-inner">
          <div className="kl-brand">
            <span className="kl-logo"><Activity size={26} strokeWidth={2.4} /></span>
            <span className="kl-wordmark">BenchBridge</span>
            <span className="kl-rule" />
            <span className="kl-product">Agentic lab bench</span>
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
                ? 'Admin access is for whoever runs the bench.'
                : 'Use the student account you were given.'}
            </p>
          </form>

          <p className="kl-quote">“Measure twice, power once.”</p>
        </div>
      </main>
    </div>
  )
}
