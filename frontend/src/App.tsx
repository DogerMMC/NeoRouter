import { useEffect, useState } from 'react'
import { Activity, AlertTriangle, Boxes, CheckCircle2, ChevronRight, ClipboardList, Gauge, KeyRound, LayoutDashboard, LogOut, Network, PanelLeftClose, PanelLeftOpen, Plus, RefreshCw, Route as RouteIcon, Settings2, ShieldCheck, Users, X } from 'lucide-react'
import { ApiError, del, get, post, type Key, type Overview, type RequestRecord, type SiteSession } from './api'
import ChannelsPage from './ChannelsPage'
import RoutingPage from './RoutingPage'
import KeysPage from './KeysPage'
import { TasksPage, UsagePage } from './OperationsPages'
import { Badge, Empty, PageHeader, Panel, SearchBox, StatCard, Table, errorMessage, formatNumber, formatTime, matches, statusText } from './console-ui'

type Page = 'overview' | 'channels' | 'routing' | 'keys' | 'sessions' | 'usage' | 'tasks' | 'system'
const pages: { id: Page; label: string; icon: typeof LayoutDashboard; group: string }[] = [
  { id: 'overview', label: '总览', icon: LayoutDashboard, group: '工作台' },
  { id: 'channels', label: '渠道与账号', icon: Boxes, group: '接入管理' },
  { id: 'routing', label: '账号池与路由', icon: RouteIcon, group: '接入管理' },
  { id: 'keys', label: '模型与 Key', icon: KeyRound, group: '网关控制' },
  { id: 'sessions', label: '网页会话', icon: Users, group: '网关控制' },
  { id: 'usage', label: '用量与预算', icon: Gauge, group: '观测运营' },
  { id: 'tasks', label: '任务与审计', icon: ClipboardList, group: '观测运营' },
  { id: 'system', label: '系统', icon: Settings2, group: '观测运营' },
]

function currentPage() { return pages.find(item => `#${item.id}` === location.hash)?.id ?? 'overview' }

function App() {
  const [page, setPage] = useState<Page>(currentPage)
  const [sidebar, setSidebar] = useState(true)
  const [admin, setAdmin] = useState<{ username: string } | null>(null)
  const [error, setError] = useState('')
  const [checking, setChecking] = useState(true)
  useEffect(() => {
    let active = true
    const expired = () => { setAdmin(null); setError('') }
    const onHashChange = () => { setPage(currentPage()); setError('') }
    window.addEventListener('neorouter:session-expired', expired)
    window.addEventListener('hashchange', onHashChange)
    get<{ admin: { username: string } }>('/auth/me').then(data => { if (active) setAdmin(data.admin) }).catch(err => {
      if (active && !(err instanceof ApiError && err.status === 401)) setError(errorMessage(err))
    }).finally(() => { if (active) setChecking(false) })
    return () => { active = false; window.removeEventListener('neorouter:session-expired', expired); window.removeEventListener('hashchange', onHashChange) }
  }, [])
  const navigate = (next: Page) => { location.hash = next; setPage(next); setError('') }
  const logout = async () => { try { await post('/auth/logout'); setAdmin(null) } catch (err) { if (!(err instanceof ApiError && err.status === 401)) setError(errorMessage(err)) } }
  if (checking) return <div className="loading-state" role="status"><RefreshCw className="spin" />正在检查管理员会话…</div>
  if (!admin) return <Login onLoggedIn={value => { setAdmin(value); setError('') }} initialError={error} />
  return <div className="app-shell">
    <aside className={`sidebar ${sidebar ? '' : 'collapsed'}`}>
      <div className="brand"><div className="brand-mark"><Network size={19} /></div>{sidebar && <div><strong>NeoRouter</strong><span>CONTROL PLANE</span></div>}</div>
      <nav aria-label="管理控制台">{(['工作台', '接入管理', '网关控制', '观测运营'] as const).map(group => <div className="nav-group" key={group}>{sidebar && <div className="nav-label">{group}</div>}{pages.filter(item => item.group === group).map(item => { const Icon = item.icon; return <button key={item.id} className={`nav-item ${page === item.id ? 'active' : ''}`} onClick={() => navigate(item.id)} title={item.label} aria-label={item.label} aria-current={page === item.id ? 'page' : undefined}><Icon size={18} /><span>{sidebar && item.label}</span>{sidebar && page === item.id && <ChevronRight size={14} className="nav-chevron" />}</button> })}</div>)}</nav>
      <div className="sidebar-bottom"><Network size={13} />{sidebar && <><span>同源管理接口</span><small>{location.host}</small></>}</div>
    </aside>
    <main className="main-area">
      <header className="topbar"><button className="icon-button" onClick={() => setSidebar(value => !value)} aria-label={sidebar ? '折叠导航' : '展开导航'}>{sidebar ? <PanelLeftClose size={18} /> : <PanelLeftOpen size={18} />}</button><div className="breadcrumbs"><span>NeoRouter</span><ChevronRight size={14} /><b>{pages.find(item => item.id === page)?.label}</b></div><div className="top-actions"><div className="avatar">{admin.username.slice(0, 1).toUpperCase()}</div><span className="admin-name">{admin.username}</span><button className="icon-button" onClick={logout} title="退出登录" aria-label="退出登录"><LogOut size={17} /></button></div></header>
      <section className="page-wrap">{error && <div className="toast error" role="alert"><AlertTriangle size={17} />{error}<button onClick={() => setError('')} aria-label="关闭提示"><X size={16} /></button></div>}<PageView page={page} onNavigate={navigate} setError={setError} /></section>
    </main>
  </div>
}

function Login({ onLoggedIn, initialError }: { onLoggedIn: (admin: { username: string }) => void; initialError: string }) {
  const [username, setUsername] = useState('admin'); const [password, setPassword] = useState(''); const [error, setError] = useState(initialError); const [loading, setLoading] = useState(false)
  const submit = async (event: React.FormEvent) => { event.preventDefault(); setLoading(true); setError(''); try { const result = await post<{ admin: { username: string } }>('/auth/login', { username, password }); onLoggedIn(result.admin) } catch (err) { setError(err instanceof Error ? err.message : '登录失败') } finally { setLoading(false) } }
  return <div className="login-page"><div className="login-glow one" /><div className="login-glow two" /><form className="login-card" onSubmit={submit}><div className="brand login-brand"><div className="brand-mark"><Network size={22} /></div><div><strong>NeoRouter</strong><span>CONTROL PLANE</span></div></div><div className="login-heading"><p className="eyebrow">ADMINISTRATOR ACCESS</p><h1>欢迎回来</h1><p>登录控制台以管理你的网关与上游接入。</p></div><label>用户名<input value={username} onChange={event => setUsername(event.target.value)} autoComplete="username" /></label><label>密码<input value={password} onChange={event => setPassword(event.target.value)} type="password" autoComplete="current-password" /></label>{error && <div className="form-error"><AlertTriangle size={15} />{error}</div>}<button className="primary-button full" disabled={loading}>{loading ? '验证中…' : '登录控制台'}<ChevronRight size={17} /></button><small className="login-foot"><ShieldCheck size={14} /> 同源会话 · 安全连接</small></form></div>
}

function PageView({ page, onNavigate, setError }: { page: Page; onNavigate: (p: Page) => void; setError: (e: string) => void }) {
  switch (page) { case 'overview': return <OverviewPage onNavigate={onNavigate} setError={setError} />; case 'channels': return <ChannelsPage />; case 'routing': return <RoutingPage />; case 'keys': return <KeysPage />; case 'sessions': return <SessionsPage setError={setError} />; case 'usage': return <UsagePage />; case 'tasks': return <TasksPage />; case 'system': return <SystemPage setError={setError} /> }
}

function OverviewPage({ onNavigate, setError }: { onNavigate: (p: Page) => void; setError: (e: string) => void }) {
  const [data, setData] = useState<Overview | null>(null); const [loading, setLoading] = useState(true)
  const load = () => { setLoading(true); get<Overview>('/overview').then(setData).catch(err => setError(err.message)).finally(() => setLoading(false)) }; useEffect(load, [])
  const max = Math.max(...(data?.sparkline.map(item => item.requests) || [1]), 1)
  return <><PageHeader eyebrow="WORKSPACE / OVERVIEW" title="总览" description="实时掌握网关健康、路由表现与运营队列。" onRefresh={load} action={<button className="primary-button" onClick={() => onNavigate('channels')}><Plus size={16} />添加接入</button>} />{loading && !data ? <div className="loading-state"><RefreshCw className="spin" />正在加载控制面数据…</div> : data && <><div className="stat-grid"><StatCard label="今日请求" value={formatNumber(data.requests_today)} note={`${(data.error_rate_today * 100).toFixed(1)}% 错误率`} icon={Activity} /><StatCard label="健康账号" value={`${data.accounts_healthy} / ${data.accounts_total}`} note={data.auth_issues.length ? `${data.auth_issues.length} 个需关注` : '全部授权正常'} icon={ShieldCheck} tone="green" /><StatCard label="路由切换" value={formatNumber(data.switched_today)} note="今日发生的故障转移" icon={RouteIcon} tone="purple" /><StatCard label="任务队列" value={formatNumber(data.task_backlog)} note={data.task_attention ? `${data.task_attention} 个需要处理` : '队列运行平稳'} icon={ClipboardList} tone="amber" /></div><div className="overview-grid"><Panel title="请求活动" subtitle="最近 2 小时 · 每 10 分钟"><div className="chart"><div className="chart-y"><span>{max}</span><span>{Math.round(max / 2)}</span><span>0</span></div><div className="bars">{(data.sparkline || []).map((item, index) => <div className="bar-group" key={item.start}><div className="bar-value">{item.requests || ''}</div><div className="bar" style={{ height: `${Math.max(item.requests / max * 100, 4)}%` }} title={`${item.requests} requests`}><span style={{ height: `${item.errors / Math.max(item.requests, 1) * 100}%` }} /></div>{index % 2 === 0 && <small>{new Date(item.start).toLocaleTimeString('zh-CN', { hour: '2-digit', minute: '2-digit' })}</small>}</div>)}</div></div></Panel><Panel title="需要关注" subtitle="系统自动聚合的风险提示" action={<button className="text-button" onClick={() => onNavigate('tasks')}>查看全部 <ChevronRight size={15} /></button>}>{data.quota_alerts.length || data.auth_issues.length ? <div className="alert-list">{data.quota_alerts.map(alert => <div className="alert-row" key={alert.message}><div className="alert-icon amber"><AlertTriangle size={16} /></div><div><strong>{alert.message}</strong><small>额度告警</small></div></div>)}{data.auth_issues.map(issue => <div className="alert-row" key={issue.id}><div className="alert-icon red"><ShieldCheck size={16} /></div><div><strong>{issue.name} 需要重新授权</strong><small>{issue.last_error || statusText(issue.auth_status)}</small></div></div>)}</div> : <div className="healthy"><CheckCircle2 size={20} /><span>当前没有待处理告警</span></div>}</Panel></div><Panel title="最近请求" subtitle="网关请求摘要 · 不包含 prompt / response" action={<button className="text-button" onClick={() => onNavigate('usage')}>查看用量 <ChevronRight size={15} /></button>}><RequestTable records={data.recent_requests} /></Panel></>}</>
}
function RequestTable({ records }: { records: RequestRecord[] }) { return records.length ? <Table headers={['请求 ID', '模型', '状态', '耗时', 'Token', '时间']} >{records.map(item => <tr key={item.request_id}><td><code>{item.request_id.slice(0, 12)}</code></td><td><strong>{item.public_model}</strong></td><td><Badge value={item.status} /></td><td>{item.duration_ms ? `${item.duration_ms} ms` : '—'}</td><td>{formatNumber(item.total_tokens)}</td><td className="muted">{formatTime(item.started_at)}</td></tr>)}</Table> : <Empty text="还没有网关请求" /> }




function SessionsPage({ setError }: { setError: (e: string) => void }) {
  const [sessions, setSessions] = useState<SiteSession[]>([])
  const [keys, setKeys] = useState<Key[]>([])
  const [showCreate, setShowCreate] = useState(false)
  const [model, setModel] = useState('')
  const [keyId, setKeyId] = useState('')
  const [search, setSearch] = useState('')
  const visible = sessions.filter(item => matches(search, item.id, item.model, item.account_name))
  const load = () => Promise.all([get<{ sessions: SiteSession[] }>('/sessions'), get<{ keys: Key[] }>('/keys')]).then(([sessionData, keyData]) => { setSessions(sessionData.sessions); const active = keyData.keys.filter(item => item.status === 'active'); setKeys(active); if (!keyId && active[0]) setKeyId(active[0].id) }).catch(err => setError(err.message))
  useEffect(() => { load() }, [])
  const create = async () => { if (!model.trim() || !keyId) { setError('请输入公开模型并选择一个活跃网关 Key'); return }; try { await post('/sessions', { model: model.trim(), gateway_key_id: keyId }); setModel(''); setShowCreate(false); load() } catch (err) { setError(err instanceof Error ? err.message : '创建会话失败') } }
  const revoke = async (id: string) => { if (!window.confirm('确定撤销这个网页会话吗？')) return; try { await del(`/sessions/${id}`); load() } catch (err) { setError(err instanceof Error ? err.message : '撤销失败') } }
  return <><PageHeader eyebrow="GATEWAY / SESSIONS" title="网页会话" description="查看网关创建的远端会话，凭据与 Cookie 永不出现在此处。" onRefresh={load} action={<button className="primary-button" onClick={() => setShowCreate(value => !value)}><Plus size={16} />创建会话</button>} />{showCreate && <div className="create-strip"><label>公开模型<input value={model} onChange={event => setModel(event.target.value)} placeholder="例如 demo-web" /></label><label>活跃网关 Key<select value={keyId} onChange={event => setKeyId(event.target.value)}><option value="">选择 Key</option>{keys.map(item => <option key={item.id} value={item.id}>{item.name} · {item.key_prefix}</option>)}</select></label><button className="primary-button" onClick={create}>创建</button></div>}<div className="session-note"><ShieldCheck size={18} /><div><strong>会话隔离已启用</strong><span>每个会话固定到创建时的上游账号，账号停用后不会静默换号。</span></div></div><Panel title="站点会话" subtitle={`${sessions.length} 个记录`}><SearchBox placeholder="搜索会话 ID、模型或账号" value={search} onSearch={setSearch} /><Table headers={['会话 ID', '所属账号', '模型', '消息数', '状态', '创建时间', '过期时间', '操作']}>{visible.map(item => <tr key={item.id}><td><code>{item.id.slice(0, 18)}</code></td><td><strong>{item.account_name || '—'}</strong></td><td>{item.model}</td><td>{item.message_count}</td><td><Badge value={item.status} /></td><td className="muted">{formatTime(item.created_at)}</td><td className="muted">{formatTime(item.expires_at)}</td><td><button className="danger-link" onClick={() => revoke(item.id)}>撤销</button></td></tr>)}</Table>{!visible.length && <Empty text={search ? '没有匹配的会话' : '暂无网页会话'} />}</Panel></>
}



function SystemPage({ setError }: { setError: (e: string) => void }) { const [system, setSystem] = useState<{ version: string; build_sha?: string; environment: string; database: string; worker_online: boolean; workers: { worker_id: string; status: string; last_seen_at: string; processed_tasks: number }[]; plugins: { plugin_id: string; version: string; status: string; enabled: boolean; contract_version: string }[]; key_storage: { mode: string; encryption: string }; secure_cookies: boolean; allow_private_upstreams: boolean } | null>(null); const [schedules, setSchedules] = useState<{ id: string; name: string; task_type: string; interval_seconds: number; enabled: boolean; next_run_at?: string; last_run_at?: string }[]>([]); const load = () => Promise.all([get<typeof system>('/system'), get<{ schedules: typeof schedules }>('/schedules')]).then(([s, p]) => { setSystem(s); setSchedules(p.schedules) }).catch(err => setError(err.message)); useEffect(() => { load() }, []); return <><PageHeader eyebrow="PLATFORM / SYSTEM" title="系统" description="查看运行时、插件契约、Worker 与计划任务状态。" onRefresh={load} /><div className="system-grid">{system && <><Panel title="运行环境" subtitle="当前 API 服务配置"><div className="system-facts"><Fact label="版本" value={system.version} /><Fact label="环境" value={system.environment} /><Fact label="数据库" value={system.database.toUpperCase()} /><Fact label="Build SHA" value={system.build_sha || 'development'} mono /><Fact label="安全 Cookie" value={system.secure_cookies ? '已启用' : '开发模式'} tone={system.secure_cookies ? 'green' : 'amber'} /><Fact label="私网 Upstream" value={system.allow_private_upstreams ? '允许' : '已阻止'} tone={system.allow_private_upstreams ? 'amber' : 'green'} /></div></Panel><Panel title="Worker 心跳" subtitle={system.worker_online ? '最近 30 秒内在线' : '未检测到在线 Worker'}><div className="worker-status"><div className={`worker-orb ${system.worker_online ? 'online' : ''}`}><Activity size={23} /></div><div><strong>{system.worker_online ? 'Worker 在线' : 'Worker 离线'}</strong><span>{system.workers.length} 个实例 · {system.workers.reduce((sum, item) => sum + item.processed_tasks, 0)} 个任务已处理</span></div></div></Panel></>}{system && <Panel title="已安装插件" subtitle="插件主版本与契约版本"><Table headers={['插件', '版本', '契约', '状态', '启用']} >{system.plugins.map(plugin => <tr key={plugin.plugin_id}><td><strong>{plugin.plugin_id}</strong></td><td>{plugin.version}</td><td><code>{plugin.contract_version}</code></td><td><Badge value={plugin.status} /></td><td><span className={plugin.enabled ? 'green-text' : 'muted'}>{plugin.enabled ? '是' : '否'}</span></td></tr>)}</Table>{!system.plugins.length && <Empty text="暂无插件记录" />}</Panel>}<Panel title="计划任务" subtitle="后台自动同步与站点操作"><Table headers={['名称', '类型', '间隔', '下次运行', '上次运行', '状态']}>{schedules.map(schedule => <tr key={schedule.id}><td><strong>{schedule.name}</strong></td><td>{schedule.task_type}</td><td>{Math.round(schedule.interval_seconds / 60)} 分钟</td><td className="muted">{formatTime(schedule.next_run_at)}</td><td className="muted">{formatTime(schedule.last_run_at)}</td><td><Badge value={schedule.enabled ? 'enabled' : 'disabled'} /></td></tr>)}</Table>{!schedules.length && <Empty text="暂无计划任务" />}</Panel></div></> }
function Fact({ label, value, mono, tone }: { label: string; value: string; mono?: boolean; tone?: string }) { return <div className="fact"><span>{label}</span><strong className={`${mono ? 'mono' : ''} ${tone ? `${tone}-text` : ''}`}>{value}</strong></div> }

export default App
