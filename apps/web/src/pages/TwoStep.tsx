import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useAuth } from '../auth/AuthProvider'
import AuthLayout from '../components/AuthLayout'
import { api, ApiError } from '../lib/api'
import { getSupabase } from '../lib/supabase'

function codeError(message: string | undefined): string {
  const m = (message ?? '').toLowerCase()
  if (m.includes('invalid') || m.includes('code')) return 'That code is not correct or has expired. Enter the current 6-digit code.'
  return 'That didn’t work. Try again.'
}

function CodeForm({ onSubmit, busy, error }: { onSubmit: (code: string) => void; busy: boolean; error: string | null }) {
  const [code, setCode] = useState('')
  return (
    <form
      className="form"
      onSubmit={(e: FormEvent) => {
        e.preventDefault()
        onSubmit(code.replace(/\s/g, ''))
      }}
    >
      <label>
        6-digit code
        <input
          inputMode="numeric"
          autoComplete="one-time-code"
          pattern="[0-9]{6}"
          maxLength={6}
          required
          value={code}
          onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))}
        />
      </label>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      <button type="submit" className="primary" disabled={busy || code.length !== 6}>
        {busy ? 'Verifying…' : 'Verify'}
      </button>
    </form>
  )
}

/** Two-step by email: a 6-digit code is sent to the account's address as soon as this screen opens. */
export function EmailCode({ hasApp }: { hasApp: boolean }) {
  const { refreshAal } = useAuth()
  const [useApp, setUseApp] = useState(false)
  const [sentTo, setSentTo] = useState<string | null>(null)
  const [wait, setWait] = useState(0)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const started = useRef(false)

  async function send() {
    setError(null)
    try {
      const r = await api<{ sent_to: string; expires_in_seconds: number }>('POST', '/two-step/email-code')
      setSentTo(r.sent_to)
      setWait(60)
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'Could not send the code. Try again.')
      if (e instanceof ApiError && e.status === 429) setWait(60)
    }
  }

  useEffect(() => {
    if (started.current) return
    started.current = true
    void send()
  }, [])

  useEffect(() => {
    if (wait <= 0) return
    const t = setTimeout(() => setWait((w) => w - 1), 1000)
    return () => clearTimeout(t)
  }, [wait])

  async function verify(code: string) {
    setBusy(true)
    setError(null)
    try {
      await api('POST', '/two-step/email-code/verify', { code })
      await refreshAal()
    } catch (e) {
      setError(e instanceof ApiError ? e.message : 'That didn’t work. Try again.')
    }
    setBusy(false)
  }

  if (useApp) return hasApp ? <TwoStepChallenge /> : <TwoStepEnrol />
  return (
    <TwoStepShell
      title="Check your email"
      intro={sentTo ? `We sent a 6-digit code to ${sentTo}. It works for 10 minutes.` : 'Sending a 6-digit code to your email…'}
    >
      <CodeForm onSubmit={(c) => void verify(c)} busy={busy} error={error} />
      <p className="small">
        <button type="button" className="text-link" onClick={() => void send()} disabled={wait > 0}>
          {wait > 0 ? `Send a new code in ${wait}s` : 'Send a new code'}
        </button>
        {' · '}
        <button type="button" className="text-link" onClick={() => setUseApp(true)}>
          {hasApp ? 'Use your authenticator app' : 'Use an authenticator app instead'}
        </button>
      </p>
    </TwoStepShell>
  )
}

/** Shown after password sign-in when the user already has an authenticator app set up. */
export function TwoStepChallenge() {
  const { refreshAal } = useAuth()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  async function verify(code: string) {
    const sb = getSupabase()!
    setBusy(true)
    setError(null)
    const { data: factors } = await sb.auth.mfa.listFactors()
    const factor = factors?.totp.find((f) => f.status === 'verified')
    if (!factor) {
      setError('No authenticator is set up for this account.')
      setBusy(false)
      return
    }
    const { error } = await sb.auth.mfa.challengeAndVerify({ factorId: factor.id, code })
    if (error) setError(codeError(error.message))
    else await refreshAal()
    setBusy(false)
  }

  return (
    <TwoStepShell title="Two-step verification" intro="Open your authenticator app and enter the 6-digit code for Election as a System.">
      <CodeForm onSubmit={(c) => void verify(c)} busy={busy} error={error} />
    </TwoStepShell>
  )
}

/** Shown after password sign-in when the user has not set up an authenticator app yet (required). */
export function TwoStepEnrol() {
  const { refreshAal } = useAuth()
  const [factor, setFactor] = useState<{ id: string; qr: string; secret: string } | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const started = useRef(false)

  useEffect(() => {
    if (started.current) return
    started.current = true
    const sb = getSupabase()!
    void (async () => {
      // Remove abandoned, never-verified attempts so a fresh QR code can be issued.
      const { data: existing } = await sb.auth.mfa.listFactors()
      for (const f of existing?.all ?? []) {
        if (f.factor_type === 'totp' && f.status !== 'verified') await sb.auth.mfa.unenroll({ factorId: f.id })
      }
      const { data, error } = await sb.auth.mfa.enroll({ factorType: 'totp', friendlyName: `Authenticator ${new Date().toISOString().slice(0, 16)}` })
      if (error || !data) setError('Could not start set-up. Sign out and try again.')
      else setFactor({ id: data.id, qr: data.totp.qr_code, secret: data.totp.secret })
    })()
  }, [])

  async function verify(code: string) {
    if (!factor) return
    setBusy(true)
    setError(null)
    const { error } = await getSupabase()!.auth.mfa.challengeAndVerify({ factorId: factor.id, code })
    if (error) setError(codeError(error.message))
    else await refreshAal()
    setBusy(false)
  }

  return (
    <TwoStepShell
      title="Set up two-step verification"
      intro="Every account needs two-step verification. Scan this code with an authenticator app such as Google Authenticator or Microsoft Authenticator, then type the 6-digit code it shows."
    >
      {factor ? (
        <>
          <img className="qr" src={factor.qr} alt="QR code for your authenticator app" width={180} height={180} />
          <details className="small">
            <summary>Can’t scan? Enter this key instead</summary>
            <code className="secret">{factor.secret}</code>
          </details>
          <CodeForm onSubmit={(c) => void verify(c)} busy={busy} error={error} />
        </>
      ) : error ? (
        <p role="alert" className="error">
          {error}
        </p>
      ) : (
        <p className="muted">Loading…</p>
      )}
    </TwoStepShell>
  )
}

function TwoStepShell({ title, intro, children }: { title: string; intro: string; children: React.ReactNode }) {
  return (
    <AuthLayout labelledBy="twostep-heading">
        <h1 id="twostep-heading">{title}</h1>
        <p className="small">{intro}</p>
        {children}
        <button type="button" className="link" onClick={() => void getSupabase()!.auth.signOut()}>
          Sign out
        </button>
    </AuthLayout>
  )
}
