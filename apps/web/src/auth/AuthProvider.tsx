import type { Session } from '@supabase/supabase-js'
import { createContext, useCallback, useContext, useEffect, useState, type ReactNode } from 'react'
import { api } from '../lib/api'
import { getSupabase } from '../lib/supabase'

/** current/next: Supabase's levels (aal2 = authenticator app). email: this sign-in passed an emailed code.
 *  emailCodes: the server can send codes by email (if not, the authenticator app is the only way). */
type Aal = { current: string | null; next: string | null; email: boolean; emailCodes: boolean }
type TwoStepStatus = { verified: boolean; method: string | null; email_codes: boolean }
const NO_AAL: Aal = { current: null, next: null, email: false, emailCodes: false }
type AuthState = { session: Session | null; loading: boolean; aal: Aal; refreshAal: () => Promise<void> }

const AuthContext = createContext<AuthState>({
  session: null,
  loading: true,
  aal: NO_AAL,
  refreshAal: async () => {},
})

export function AuthProvider({ children }: { children: ReactNode }) {
  const [session, setSession] = useState<Session | null>(null)
  const [loading, setLoading] = useState(() => getSupabase() !== null)
  const [aal, setAal] = useState<Aal>(NO_AAL)

  const refreshAal = useCallback(async () => {
    const sb = getSupabase()
    if (!sb) return
    const { data } = await sb.auth.mfa.getAuthenticatorAssuranceLevel()
    const current = data?.currentLevel ?? null
    const next = data?.nextLevel ?? null
    let status: TwoStepStatus = { verified: false, method: null, email_codes: false }
    if (current !== 'aal2') {
      try {
        status = await api<TwoStepStatus>('GET', '/two-step/status')
      } catch {
        /* API not reachable: the authenticator app still works */
      }
    }
    setAal({ current, next, email: status.method === 'email' && status.verified, emailCodes: status.email_codes })
  }, [])

  useEffect(() => {
    const sb = getSupabase()
    if (!sb) return
    const apply = async (s: Session | null) => {
      setSession(s)
      if (s) await refreshAal()
      else setAal(NO_AAL)
      setLoading(false)
    }
    sb.auth.getSession().then(({ data }) => void apply(data.session))
    const { data } = sb.auth.onAuthStateChange((event, s) => {
      // Opened from a "reset your password" email: after two-step verification, go to the new-password page.
      if (event === 'PASSWORD_RECOVERY') markRecovery()
      // Defer: calling Supabase from inside this callback can deadlock its auth lock.
      setTimeout(() => void apply(s), 0)
    })
    return () => data.subscription.unsubscribe()
  }, [refreshAal])

  return <AuthContext.Provider value={{ session, loading, aal, refreshAal }}>{children}</AuthContext.Provider>
}

const RECOVERY = 'eaas.recovery'
// eslint-disable-next-line react-refresh/only-export-components
export function markRecovery(): void {
  try {
    sessionStorage.setItem(RECOVERY, '1')
  } catch {
    /* storage blocked: the person can still change the password from Profile */
  }
}
// eslint-disable-next-line react-refresh/only-export-components
export function takeRecovery(): boolean {
  try {
    const v = sessionStorage.getItem(RECOVERY) === '1'
    sessionStorage.removeItem(RECOVERY)
    return v
  } catch {
    return false
  }
}

// eslint-disable-next-line react-refresh/only-export-components
export function useAuth(): AuthState {
  return useContext(AuthContext)
}
