import React, { useState } from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import LoginPage, { clearSession, loadSession } from './login/LoginPage'
import './styles.css'

function Root() {
  const [session, setSession] = useState(loadSession)
  const logout = () => { clearSession(); setSession(null) }
  return session ? <App session={session} onLogout={logout} /> : <LoginPage onLogin={setSession} />
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <Root />
  </React.StrictMode>,
)
