/** 显式挂载 Turnstile；每次提交、过期和错误均销毁旧票据。 */
import { useEffect, useRef, useState } from 'react'
import { getAuthConfig } from '../../api/auth'
import type { LoginConfig } from '../../api/session'
import { loadScript } from './turnstileLoader'

interface Props {
  action: string
  onToken: (token: string) => void
  onRequired?: (required: boolean) => void
  initialConfig?: LoginConfig
  onConfig?: (config: LoginConfig) => void
}
export function Turnstile({ action, onToken, onRequired, initialConfig, onConfig }: Props) {
  const [waiting, setWaiting] = useState(true)
  const host = useRef<HTMLDivElement>(null)
  const [error, setError] = useState('')
  const [attempt, setAttempt] = useState(0)
  useEffect(() => {
    let active = true
    let widget: string | undefined
    onToken('')
    onRequired?.(true)
    const slow = window.setTimeout(() => {
      if (active) setError('验证加载较慢，可继续等待或重试')
    }, 15000)
    function finish(message = '') {
      if (!active) return
      window.clearTimeout(slow)
      setWaiting(false)
      setError(message)
    }
    async function configure() {
      const config = attempt === 0 && initialConfig ? initialConfig : await getAuthConfig()
      if (!active || !host.current) return
      onConfig?.(config)
      if (config.available === false) throw new Error('认证配置不可用')
      onRequired?.(config.turnstile_enabled)
      if (!config.turnstile_enabled) return finish()
      if (!config.site_key) throw new Error('人机验证配置不可用')
      await loadScript()
      if (!active || !host.current) return
      if (!window.turnstile) throw new Error('人机验证配置不可用')
      widget = window.turnstile.render(host.current, {
        sitekey: config.site_key, action,
        callback: token => { if (active) { finish(); onToken(token) } },
        'expired-callback': () => { if (active) { onToken(''); finish('验证已过期，请重新验证') } },
        'error-callback': () => { if (active) { onToken(''); finish('人机验证失败，请重试') } },
      })
    }
    void configure().catch((reason: unknown) => {
      finish(reason instanceof Error && reason.name !== 'TimeoutError' ? reason.message : '验证服务暂时不可用')
    })
    return () => {
      active = false
      window.clearTimeout(slow)
      if (widget) window.turnstile?.remove(widget)
    }
  }, [action, attempt, onToken, onRequired, initialConfig, onConfig])
  function retry() {
    setError('')
    setWaiting(true)
    setAttempt(n => n + 1)
  }
  return <div className="auth-challenge">
    <div ref={host} className="auth-challenge__widget" />
    {error ? <div role="alert">{error}<button type="button" onClick={retry}>重试验证</button></div>
      : waiting && <div role="status" className="auth-challenge__loading">正在加载人机验证…</div>}
  </div>
}
