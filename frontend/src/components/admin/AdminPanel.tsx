import { ProLayout } from '@ant-design/pro-components/layout'
import { App, Avatar, Breadcrumb, Button, Card, ConfigProvider, Drawer, Dropdown, Menu, Result } from 'antd'
import zhCN from 'antd/locale/zh_CN'
import { Activity, Box, Database, LayoutGrid, Menu as MenuIcon, Settings, UserRound, Users } from 'lucide-react'
import { useState } from 'react'
import { realOpsClient } from '../../api/adminOps'
import { useAuth } from '../../store/AuthContext'
import { useToast } from '../../store/ToastContext'
import type { OpsFilters } from '../../types/ops'
import { useAdminLayout } from './useAdminLayout'
import { AccountsPage } from './AccountsPage'
import { AdminProfile } from './AdminProfile'
import { Dashboard, HealthPage } from './Dashboard'
import { ImportPage } from './ImportPage'
import { RagSettingsPanel } from './RagSettingsPanel'
import { PricesPage, UsagePage } from './UsagePage'
import { OpsOverviewPanel, RunsPanel } from './ops/OpsPages'
import { RunDrawer } from './ops/RunDrawer'

const titles = {
  dashboard: '工作台', accounts: '用户列表', admins: '管理员列表', import: '批量导入',
  ops: '运行概览', runs: '出题运行记录', llm: '大语言模型', embed: '嵌入模型',
  rerank: '重排模型', prices: '价格配置', usage: '用量与费用', index: '向量索引与重建',
  health: '服务健康检查', profile: '个人中心',
}
type Page = keyof typeof titles
const groups = [
  { label: '用户管理', icon: Users, pages: ['accounts', 'admins', 'import'] },
  { label: '运行监控', icon: Activity, pages: ['ops', 'runs'] },
  { label: '模型管理', icon: Box, pages: ['llm', 'embed', 'rerank', 'prices', 'usage'] },
  { label: '索引管理', icon: Database, pages: ['index'] },
  { label: '系统管理', icon: Settings, pages: ['health'] },
] satisfies { label: string; icon: typeof Users; pages: Page[] }[]

function Console({ layout }: { layout: ReturnType<typeof useAdminLayout> }) {
  const { compact, spacious, headerHeight, sidebarWidth } = layout
  const { user, logout } = useAuth()
  const { showToast } = useToast()
  const [page, setPage] = useState<Page>('dashboard')
  const [openKeys, setOpenKeys] = useState<string[]>([])
  const [drawer, setDrawer] = useState(false)
  const [help, setHelp] = useState(false)
  const [query, setQuery] = useState<OpsFilters>()
  const [selectedRun, setSelectedRun] = useState<string | null>(null)
  const [dirty, setDirty] = useState(false)
  const [busy, setBusy] = useState(false)
  const groupOf = (key: Page) => groups.find(group => group.pages.some(child => child === key))?.label
  const parent = groupOf(page)

  function canLeave() {
    if (busy) return false
    if (!dirty) return true
    return window.confirm(page === 'import'
      ? '离开后将丢弃当前导入信息和一次性密码，请确认已妥善保存。确定离开吗？'
      : '有未保存的模型配置，离开将丢弃修改。确定离开吗？')
  }

  function navigate(next: Page, filters?: OpsFilters) {
    setDrawer(false)
    if (next === page || !canLeave()) return
    setDirty(false)
    setSelectedRun(null)
    setQuery(filters)
    setPage(next)
    const group = groupOf(next)
    setOpenKeys(group ? [group] : [])
    window.scrollTo(0, 0)
  }

  const item = (key: Page) => ({ key, label: titles[key], disabled: busy && key !== page, onClick: () => navigate(key) })
  const navigation = <nav aria-label="管理员后台导航">
    <Menu mode="inline" style={{ border: 0 }} inlineIndent={18} selectedKeys={[page]}
      expandIcon={({ isOpen }) => <span aria-hidden="true" style={{ marginLeft: 'auto' }}>{isOpen ? '−' : '+'}</span>}
      openKeys={openKeys} onOpenChange={keys => setOpenKeys(keys.slice(-1))}
      items={[
        { ...item('dashboard'), icon: <LayoutGrid size={18} /> },
        ...groups.map(({ label, icon: Icon, pages }) => ({
          key: label, label, icon: <Icon size={18} />, children: pages.map(item),
        })),
        { ...item('profile'), icon: <UserRound size={18} /> },
      ]} />
  </nav>

  function content() {
    switch (page) {
      case 'dashboard': return <Dashboard onNavigate={navigate} onOpenRun={setSelectedRun} />
      case 'health': return <HealthPage />
      case 'accounts':
      case 'admins': return <AccountsPage key={page} admins={page === 'admins'} onImport={() => navigate('import')} />
      case 'import': return <ImportPage onBack={() => navigate('accounts')} onDirty={setDirty} onBusy={setBusy} />
      case 'ops': return <OpsOverviewPanel client={realOpsClient} onOpenRuns={filters => navigate('runs', filters)} onOpenRun={setSelectedRun} />
      case 'runs': return <RunsPanel client={realOpsClient} initialQuery={query} onOpenRun={setSelectedRun} />
      case 'llm': return <Card styles={{ body: { minHeight: 'max(380px, calc(100dvh - 270px))', display: 'grid', placeItems: 'center' } }}>
        <Result status="info" icon={<span className="mx-auto grid size-20 place-items-center rounded-full bg-[#e6f4ff]">
            <span className="grid size-[60px] place-items-center rounded-full bg-[#1677ff] text-[40px] leading-none font-medium text-white">i</span>
          </span>} title={<strong>功能暂未开放</strong>}
          subTitle="平台统一大语言模型配置尚未开放。你可以在个人中心配置自己的 API Key。"
          extra={<Button type="primary" onClick={() => navigate('dashboard')}>返回工作台</Button>} />
      </Card>
      case 'embed':
      case 'rerank':
      case 'index': return <RagSettingsPanel key={page} page={page} onDirtyChange={setDirty} onBusyChange={setBusy} />
      case 'prices': return <PricesPage />
      case 'usage': return <UsagePage />
      case 'profile': return <AdminProfile />
    }
  }

  return <ProLayout layout="mix" title={false} pageTitleRender={false} siderWidth={sidebarWidth}
    token={{ header: { heightLayoutHeader: headerHeight }, sider: { colorBgMenuItemSelected: '#e6f4ff',
      colorTextMenu: '#415578', colorTextMenuSelected: '#1677ff', colorMenuBackground: '#fff' } }}
    contentStyle={{ padding: 0, minWidth: 0, background: '#f5f7fa' }}
    headerRender={() => <div style={{ height: headerHeight }} className="flex items-center gap-2 border-b border-line bg-white px-3 sm:px-[22px]">
      <div className="md:hidden"><Button type="text" aria-label="展开导航" icon={<MenuIcon size={20} />} onClick={() => setDrawer(true)} /></div>
      <div className="flex w-auto items-center gap-3 md:w-[211px]">
        <span className="grid size-9 place-items-center rounded-lg bg-[#1677ff] text-[23px] leading-none font-bold text-white">Σ</span>
        <strong className="text-[20px] text-[#14213d]">MathCraft</strong>
      </div>
      <span className="hidden text-[#637593] md:inline">管理控制台</span>
      <div className="ml-auto hidden sm:block"><Button type="text" onClick={() => setHelp(true)}>帮助文档</Button></div>
      <Dropdown trigger={['click']} menu={{ items: [
        { key: 'profile', label: '个人中心', disabled: busy, onClick: () => navigate('profile') },
        { key: 'help', label: '帮助文档', onClick: () => setHelp(true) },
        { type: 'divider' },
        { key: 'logout', label: '退出登录', disabled: busy, danger: true, onClick: () => {
          if (canLeave()) void logout().catch(() => showToast('退出未确认，请重试', 'error'))
        } },
      ] }}>
        <button className="ml-auto flex cursor-pointer items-center gap-2 rounded px-2 py-1 leading-normal sm:ml-0" aria-label="管理员菜单">
          <Avatar style={{ background: '#e6f4ff', color: '#1677ff' }}>{user?.displayName?.[0] || '管'}</Avatar>
          <span className="hidden max-w-36 truncate sm:inline">{user?.displayName || '管理员'}</span>
        </button>
      </Dropdown>
    </div>}
    menuRender={() => <aside className="hidden shrink-0 md:block" style={{ width: sidebarWidth, background: '#fff' }}>
      <div className="sticky top-0 flex h-dvh flex-col overflow-y-auto border-r border-line px-2"
        style={{ paddingTop: headerHeight + (spacious ? 24 : 10) }}>
        {navigation}
        <span className="mt-auto px-5 text-xs text-[#637593]" style={{ paddingBlock: spacious ? 20 : 10 }}>MathCraft&ensp;/&ensp;管理端</span>
      </div>
    </aside>}>
    <Drawer title="管理控制台" placement="left" size={260} open={drawer} destroyOnHidden onClose={() => setDrawer(false)}>
      {navigation}
    </Drawer>
    <Drawer title="帮助文档" open={help} onClose={() => setHelp(false)}>
      <div className="grid gap-5 leading-7">
        <section><strong>批量开户</strong><p>在用户管理中下载模板，按账号、姓名和角色填写。预检通过后再确认创建，初始密码只展示一次，请及时安全分发。</p></section>
        <section><strong>模型与索引</strong><p>保存嵌入模型后，在索引管理中发起重建。重建成功前仍使用当前索引。重排模型可单独测试和保存。</p></section>
        <section><strong>用量与费用</strong><p>按每百万 Token 维护人民币单价。调价仅影响后续调用。个人密钥只统计用量，费用以供应商账单为准。</p></section>
      </div>
    </Drawer>
    <div className={`flex min-w-0 flex-col px-4 ${spacious ? 'md:px-8' : 'md:px-6'}`}
      style={{ minHeight: `calc(100dvh - ${headerHeight}px)`, paddingTop: spacious ? 20 : compact ? 8 : 12 }}>
      <Breadcrumb items={[{ title: <button disabled={busy} className="cursor-pointer" onClick={() => navigate('dashboard')}>首页</button> },
        ...(parent ? [{ title: parent }] : []), { title: titles[page] }]} />
      <h1 className={`font-bold ${spacious ? 'mt-2 mb-6 text-[24px] leading-8' : 'mt-1 mb-3 text-xl leading-7'}`}>{titles[page]}</h1>
      <div id="admin-content" className="min-w-0 grow">{content()}</div>
      <footer className="text-xs text-[#637593]" style={{ paddingBlock: spacious ? 28 : 10 }}>MathCraft&ensp;·&ensp;平台管理</footer>
    </div>
    {selectedRun && <RunDrawer key={selectedRun} client={realOpsClient} runId={selectedRun} onClose={() => setSelectedRun(null)} />}
  </ProLayout>
}

export default function AdminPanel() {
  const layout = useAdminLayout()
  const { compact, spacious } = layout
  return <ConfigProvider locale={zhCN} wave={{ disabled: true }} theme={{
    token: { colorPrimary: '#1677ff', colorText: '#14213d', colorTextSecondary: '#637593',
      colorBorderSecondary: '#e7ebf2', colorBgLayout: '#f5f7fa', borderRadius: 6,
      borderRadiusLG: 8, fontFamily: '"Microsoft YaHei", "PingFang SC", sans-serif' },
    components: {
      Menu: { itemHeight: spacious ? 40 : compact ? 36 : 38, itemMarginBlock: spacious ? 4 : 2 },
      Table: { headerBg: '#f5f7fa', ...(spacious ? {} : { cellPaddingBlock: compact ? 8 : 12 }) },
      Card: spacious ? {} : { bodyPadding: compact ? 16 : 20, headerHeight: 48 },
      Form: spacious ? {} : { itemMarginBottom: compact ? 14 : 18, verticalLabelPadding: '0 0 4px' },
    },
  }}>
    <App><Console layout={layout} /></App>
  </ConfigProvider>
}
