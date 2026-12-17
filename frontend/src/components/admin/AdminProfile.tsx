import { Alert, Button, Card, Input } from 'antd'
import { mapAuthUser, updateProfile } from '../../api/backend'
import { useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { changePasswordCurrent, validateNewPassword } from '../../api/auth'
import { getSessionGeneration } from '../../api/session'
import { useAuth } from '../../store/AuthContext'
import { useToast } from '../../store/ToastContext'
import { useAdminLayout } from './useAdminLayout'
import { SecuritySettings } from '../tabs/ProfileTab/SecuritySettings'

export function AdminProfile() {
  const { spacious } = useAdminLayout()
  const inputSize = spacious ? 'large' : 'middle'
  const { user, signIn, setAuthNotice } = useAuth()
  const [name, setName] = useState(user?.displayName ?? '')
  const [saving, setSaving] = useState(false)
  const details = useRef<HTMLDetailsElement>(null)
  const passwordInput = useRef<HTMLFormElement>(null)
  const { showToast } = useToast()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const lock = useRef(false)

  async function updatePassword(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (lock.current) return
    const data = new FormData(event.currentTarget)
    const password = String(data.get('password'))
    const confirmation = String(data.get('confirmation'))
    if (validateNewPassword(password) || password !== confirmation) {
      setError('请检查新密码长度、UTF-8 字节限制及两次输入是否一致')
      return
    }
    setError('')
    lock.current = true
    setBusy(true)
    const session = getSessionGeneration()
    try {
      await changePasswordCurrent(String(data.get('current')), password, confirmation)
      if (getSessionGeneration() === session + 1) {
        setAuthNotice('密码已修改，全部会话已退出，请使用新密码重新登录')
      }
    } catch (reason) {
      if (getSessionGeneration() === session) {
        showToast(reason instanceof Error ? reason.message : '修改密码失败', 'error')
      }
    } finally {
      lock.current = false
      setBusy(false)
    }
  }

  async function saveName(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!user || saving || !name.trim()) return
    const session = getSessionGeneration()
    setSaving(true)
    try {
      const fresh = await updateProfile({ name: name.trim() })
      if (session !== getSessionGeneration() || fresh.id !== user.userId) return
      signIn(mapAuthUser(fresh, user.token))
      setName(fresh.display_name)
      showToast('个人资料已保存', 'success')
    } catch {
      if (session === getSessionGeneration()) showToast('个人资料保存失败，请重试', 'error')
    } finally {
      setSaving(false)
    }
  }

  function openSecurity() {
    if (details.current) {
      details.current.open = true
      details.current.scrollIntoView({ block: 'center' })
      details.current.querySelector('summary')?.focus()
    }
  }

  return <div className="grid gap-4">
    <Alert type="info" showIcon title="修改密码后需重新登录。" />
    <div className="grid min-w-0 gap-5 lg:grid-cols-[1.9fr_1fr]">
      <Card title="个人资料">
        <form className={spacious ? 'grid gap-5' : 'grid gap-3'} onSubmit={saveName}>
          <label className="grid gap-2">显示名称
            <Input size={inputSize} required value={name} maxLength={64} onChange={e => setName(e.target.value)} />
          </label>
          <label className="grid gap-2">登录账号<Input size={inputSize} readOnly value={user?.username} /></label>
          <label className="grid gap-2">学工号<Input size={inputSize} readOnly value={user?.userNo || '未设置'} /></label>
          <label className="grid gap-2">绑定邮箱
            <Input size={inputSize} readOnly value={user?.email?.replace(/^(.).*@/, '$1***@') || '未绑定'} />
          </label>
          <Button type="primary" htmlType="submit" loading={saving} className="justify-self-end"
            disabled={!name.trim() || name.trim() === user?.displayName}>保存修改</Button>
        </form>
      </Card>
      <Card title="账号安全">
        <div className="grid divide-y divide-line">
          <span className="pb-5 text-emerald-600">平台管理员</span>
          <span className="py-5">{user?.emailVerified ? '邮箱已验证' : user?.email ? '邮箱未验证' : '未绑定邮箱'}</span>
          <button className="cursor-pointer py-5 text-left text-primary" onClick={openSecurity}>
            {user?.emailVerified ? '换绑邮箱' : '绑定邮箱'} / 修改学工号
          </button>
          <button className="cursor-pointer py-5 text-left text-primary"
            onClick={() => passwordInput.current?.querySelector('input')?.focus()}>修改密码</button>
        </div>
      </Card>
    </div>
    <div className="grid min-w-0 gap-4">
      <Card>
        <details ref={details}>
          <summary className="cursor-pointer font-semibold">个人账号安全</summary>
          <div className="mt-4"><SecuritySettings key={user?.userId} /></div>
        </details>
      </Card>
      <Card title="修改我的密码">
        {user?.passwordChangeRecommended && <p role="status" className="mb-3 text-primary">你正在使用初始或管理员重置的密码，建议修改。此提醒不影响其他功能。</p>}
        <p className="text-slate-500">新密码须为 8–64 字符，UTF-8 编码不超过 72 字节。修改成功后全部会话退出，请用新密码重新登录。</p>
        <form ref={passwordInput} onSubmit={updatePassword} className="mt-5 grid max-w-md gap-4">
          {([['current', '我的当前密码'], ['password', '我的新密码'], ['confirmation', '确认我的新密码']] as const).map(([name, label]) =>
            <label key={name} className="grid gap-1">{label}
              <Input.Password aria-label={label} name={name} autoComplete={name === 'current' ? 'current-password' : 'new-password'} required />
            </label>)}
          {error && <p role="alert" className="text-danger">{error}</p>}
          <Button htmlType="submit" type="primary" loading={busy} className="justify-self-start">验证当前密码并修改</Button>
        </form>
      </Card>
    </div>
  </div>
}
