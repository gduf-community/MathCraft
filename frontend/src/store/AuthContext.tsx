/** 启动时仅凭 HttpOnly Cookie 恢复，不信任任何旧持久化凭据。 */
import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import { fetchAuthUser, logout as authLogout } from '../api/auth'
import type { AuthUser } from '../api/auth'
import { ApiError, onSessionCleared, refreshSession, type LoginConfig } from '../api/session'
import { preloadTurnstile } from '../components/auth/turnstileLoader'
interface AuthContextValue { loginConfig?: LoginConfig; user: AuthUser | null; restoring: boolean; restoreError: string; logoutError: string; authNotice: string; setAuthNotice: (message: string) => void; restore: () => void; signIn: (user: AuthUser) => void; logout: () => Promise<void> }
const AuthContext = createContext<AuthContextValue | null>(null)
export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<AuthUser | null>(null)
  const [restoring, setRestoring] = useState(true)
  const [loginConfig, setLoginConfig] = useState<LoginConfig>()
  const [restoreError, setRestoreError] = useState('')
  const [logoutError, setLogoutError] = useState('')
  const [authNotice, setAuthNotice] = useState('')
  const [attempt, setAttempt] = useState(0)
  const authIntent = useRef(0)
  useEffect(() => onSessionCleared(() => setUser(null)), [])
  useEffect(() => {
    let active = true
    const intent = authIntent.current
    try { localStorage.removeItem('mathcraft-auth'); localStorage.removeItem('mc_token'); localStorage.removeItem('mathcraft-token') } catch { /* 存储被禁用不影响内存认证。 */ }
    void refreshSession(config => {
      if (intent !== authIntent.current) return
      setLoginConfig(config)
      preloadTurnstile(config)
    }).then(fetchAuthUser).then(fresh => { if (active && intent === authIntent.current) setUser(fresh) }).catch((error: unknown) => {
      if (active && intent === authIntent.current && !(error instanceof ApiError && error.status === 401)) setRestoreError('会话恢复失败，请重试或重新登录')
    }).finally(() => { if (active && intent === authIntent.current) setRestoring(false) })
    return () => { active = false }
  }, [attempt])
  const restore = useCallback(() => { setLoginConfig(undefined); setRestoring(true); setRestoreError(''); setAttempt(n => n + 1) }, [])
  const signIn = useCallback((fresh: AuthUser) => { authIntent.current += 1; setLoginConfig(undefined); setUser(fresh); setRestoring(false); setRestoreError(''); setLogoutError(''); setAuthNotice('') }, [])
  const logout = useCallback(async () => {
    const intent = ++authIntent.current
    setLogoutError('')
    setAuthNotice('')
    try { await authLogout() }
    catch (error: unknown) {
      if (intent !== authIntent.current) return
      setLogoutError('本地已退出，但服务端撤销尚未确认，请重试退出。')
      throw error
    }
  }, [])
  const value = useMemo(() => ({ user, loginConfig, restoring, restoreError, logoutError, authNotice, setAuthNotice, restore, signIn, logout }), [user, loginConfig, restoring, restoreError, logoutError, authNotice, restore, signIn, logout])
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>
}
export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext)
  if (!value) throw new Error('useAuth must be used within AuthProvider')
  return value
}
