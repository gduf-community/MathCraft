import type { LoginConfig } from '../../api/session'

interface TurnstileOptions { sitekey: string; action: string; callback: (token: string) => void; 'expired-callback': () => void; 'error-callback': () => void }
interface TurnstileApi { render: (element: HTMLElement, options: TurnstileOptions) => string; remove: (id: string) => void }
declare global { interface Window { turnstile?: TurnstileApi } }

let scriptFlight: Promise<void> | undefined

export function loadScript(): Promise<void> {
  if (window.turnstile) return Promise.resolve()
  if (scriptFlight) return scriptFlight
  scriptFlight = new Promise<void>((resolve, reject) => {
    const script = document.createElement('script')
    const timer = window.setTimeout(fail, 15000)
    function fail() {
      window.clearTimeout(timer)
      script.onload = script.onerror = null
      script.remove()
      scriptFlight = undefined
      reject(new Error('无法加载人机验证，请检查网络后重试'))
    }
    script.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit'
    script.async = true
    script.onload = () => {
      if (!window.turnstile) return fail()
      window.clearTimeout(timer)
      resolve()
    }
    script.onerror = fail
    document.head.append(script)
  })
  return scriptFlight
}

export function preloadTurnstile(config: LoginConfig): void {
  if (config.available !== false && config.turnstile_enabled && config.site_key) {
    // 预加载失败由组件挂载时重试并显示错误。
    void loadScript().catch(() => undefined)
  }
}
