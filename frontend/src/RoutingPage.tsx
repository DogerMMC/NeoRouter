import { useEffect, useState } from 'react'
import { Plus, Users } from 'lucide-react'
import { del, get, patch, post, type Account, type Channel, type Plugin, type Pool, type PoolMember, type Route } from './api'
import { Badge, Empty, Modal, PageHeader, Panel, SearchBox, Table, checked, errorMessage, field, matches, numeric } from './console-ui'

const capabilities: Record<string, string> = { 'chat.stream': '流式输出', 'chat.tools': '工具调用', 'chat.vision': '视觉输入', 'chat.json_mode': 'JSON 模式', 'usage.tokens': 'Token 用量', 'session.remote': '远端会话' }
type Editor = { kind: 'pool'; pool?: Pool } | { kind: 'member'; pool: Pool; member?: PoolMember } | { kind: 'route'; route?: Route }
interface Simulation {
  public_model: string; route_count: number;
  candidates: { order: number; route_id: string; account_id: string; account_name: string; channel_name: string; plugin_id: string; upstream_model: string; priority: number }[];
  excluded: { account_id: string; account_name: string; channel_name: string; plugin_id: string; reason: string; code: string }[];
}

export default function RoutingPage() {
  const [routes, setRoutes] = useState<Route[]>([])
  const [pools, setPools] = useState<Pool[]>([])
  const [accounts, setAccounts] = useState<Account[]>([])
  const [channels, setChannels] = useState<Channel[]>([])
  const [plugins, setPlugins] = useState<Plugin[]>([])
  const [editor, setEditor] = useState<Editor | null>(null)
  const [simulation, setSimulation] = useState<Simulation | null>(null)
  const [search, setSearch] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  const [simulating, setSimulating] = useState(false)
  const [loading, setLoading] = useState(true)
  async function load() {
    setError('')
    try {
      const [r, p, a, c, pm] = await Promise.all([get<{ routes: Route[] }>('/routes'), get<{ pools: Pool[] }>('/pools'), get<{ accounts: Account[] }>('/accounts'), get<{ channels: Channel[] }>('/channels'), get<{ plugins: Plugin[] }>('/plugins')])
      setRoutes(r.routes); setPools(p.pools); setAccounts(a.accounts); setChannels(c.channels); setPlugins(pm.plugins)
    } catch (err) { setError(errorMessage(err)) } finally { setLoading(false) }
  }
  useEffect(() => { void load() }, [])
  const close = () => setEditor(null)
  const done = async (message: string) => { close(); setSimulation(null); await load(); setNotice(message) }
  const mutate = async (operation: () => Promise<unknown>, message: string) => {
    setBusy(true); setNotice(''); setError('')
    try { await operation(); await done(message) } catch (err) { setError(errorMessage(err)) } finally { setBusy(false) }
  }
  const modelNames = [...new Set(routes.map(route => route.public_model))]
  const visibleRoutes = routes.filter(item => matches(search, item.public_model, item.upstream_model, item.pool_name, item.plugin_id))
  return <>
    <PageHeader eyebrow="POLICY / ROUTING" title="账号池与路由" description="先建立账号池、加入已验证账号，再配置公开模型与上游模型 ID。优先级数值越小越优先。" onRefresh={() => void load()} action={<button className="primary-button" disabled={!pools.length} onClick={() => setEditor({ kind: 'route' })}><Plus size={16} />新建路由</button>} />
    {notice && <p className="inline-notice" role="status">{notice}</p>}
    {error && <p className="form-error inline-notice" role="alert">{error}</p>}
    <div className="two-col">
      <Panel title="账号池" subtitle="为主备路由分别建立池，或在一个池设置多账号优先级。" action={<button className="text-button" onClick={() => setEditor({ kind: 'pool' })}><Plus size={15} />新建账号池</button>}>
        {pools.length ? <div className="pool-list">{pools.map(pool => <section key={pool.id} className="pool-entry">
          <div className="pool-card"><div className="pool-icon"><Users size={17} /></div><div><strong>{pool.name}</strong><small>{pool.member_count} 个成员{pool.description ? ` · ${pool.description}` : ''}</small></div>
            <div className="row-actions"><button className="row-action" disabled={!accounts.some(account => !pool.members.some(member => member.account_id === account.id))} onClick={() => setEditor({ kind: 'member', pool })}>添加成员</button><button className="row-action" onClick={() => setEditor({ kind: 'pool', pool })}>编辑池</button></div>
          </div>
          {pool.members.length ? <ul className="pool-members">{pool.members.map(member => <li key={member.id}>
            <div><strong>{member.account_name || member.account_id}</strong><small className="subline">{member.channel_name} · 优先级 {member.priority} · 权重 {member.weight}</small></div>
            <Badge value={member.enabled ? member.health : 'disabled'} />
            <div className="row-actions"><button className="row-action" onClick={() => setEditor({ kind: 'member', pool, member })}>编辑成员</button><button className="danger-link" disabled={busy} onClick={() => { if (window.confirm(`从「${pool.name}」移除「${member.account_name}」？`)) void mutate(() => del(`/pools/${pool.id}/members/${member.id}`), '成员已移除。') }}>移除</button></div>
          </li>)}</ul> : <p className="form-hint">{accounts.length ? '此池暂无成员。' : '请前往「渠道与账号」创建账号。'}</p>}
        </section>)}</div> : <Empty text={loading ? '正在载入账号池…' : '还没有账号池'} />}
      </Panel>
      <Panel title="路由模拟" subtitle="按已保存配置列出候选和排除原因；不发出上游请求。">
        <form className="route-simulator" onSubmit={async event => {
          event.preventDefault()
          const form = new FormData(event.currentTarget)
          if (!field(form, 'public_model')) return
          setSimulating(true); setError(''); setSimulation(null)
          try { setSimulation(await post<Simulation>('/routes/simulate', { public_model: field(form, 'public_model'), capability: field(form, 'capability') || null })) }
          catch (err) { setError(errorMessage(err)) } finally { setSimulating(false) }
        }}>
          <label>要模拟的公开模型<input name="public_model" list="route-models" required placeholder="输入或选择公开模型" /><datalist id="route-models">{modelNames.map(name => <option key={name} value={name} />)}</datalist></label>
          <label>要求能力（可选）<select name="capability"><option value="">普通请求</option>{Object.entries(capabilities).map(([id, name]) => <option key={id} value={id}>{name}</option>)}</select></label>
          <button type="submit" className="secondary-button" disabled={simulating}>{simulating ? '模拟中…' : '开始模拟'}</button>
        </form>
        {simulation && <div className="simulation-result" role="status"><strong>{simulation.public_model} · {simulation.route_count} 条路由</strong>
          <h3>可用候选（{simulation.candidates.length}）</h3>
          {simulation.candidates.length ? <ol>{simulation.candidates.map(item => <li key={`${item.route_id}:${item.account_id}`}><b>{item.account_name}</b> · {item.channel_name}<small>{item.plugin_id} / {item.upstream_model} · 优先级 {item.priority}</small></li>)}</ol> : <p className="form-hint">当前无可用候选。</p>}
          {simulation.excluded.length > 0 && <><h3>排除原因</h3><ul>{simulation.excluded.map((item, index) => <li key={`${item.account_id}:${item.code}:${index}`}><b>{item.account_name}</b> · {item.reason}<small>{item.code}</small></li>)}</ul></>}
        </div>}
      </Panel>
    </div>
    <Panel title="模型路由" subtitle="同一公开模型的多条路由共同参加选择；“允许换号”仍受上游结果和流式提交状态约束。">
      <SearchBox placeholder="搜索公开模型、上游模型或账号池" value={search} onSearch={setSearch} />
      {visibleRoutes.length ? <Table headers={['公开模型', '上游模型', '账号池', '优先级 / 权重', '能力', '允许换号', '状态', '操作']}>
        {visibleRoutes.map(item => <tr key={item.id}><td><strong className="model-name">{item.public_model}</strong></td><td><code>{item.upstream_model}</code></td><td>{item.pool_name || item.pool_id}</td><td>{item.priority} / {item.weight}</td>
          <td><div className="capabilities">{item.capabilities.length ? item.capabilities.map(capability => <span key={capability}>{capabilities[capability] ?? capability}</span>) : <span>使用账号能力</span>}</div></td><td>{item.fallback_allowed ? '允许' : '禁止'}</td><td><Badge value={item.enabled ? 'enabled' : 'disabled'} /></td>
          <td><div className="row-actions"><button className="row-action" onClick={() => setEditor({ kind: 'route', route: item })}>编辑路由</button><button className="row-action" disabled={busy} onClick={() => void mutate(() => patch(`/routes/${item.id}`, { enabled: !item.enabled }), item.enabled ? '路由已停用。' : '路由已启用。')}>{item.enabled ? '停用' : '启用'}</button></div></td></tr>)}
      </Table> : <Empty text={search ? '未找到匹配的路由' : pools.length ? '还没有模型路由' : '请先创建账号池并加入账号'} />}
    </Panel>
    {editor?.kind === 'pool' && <Modal title={editor.pool ? '编辑账号池' : '新建账号池'} onClose={close} submitLabel={editor.pool ? '保存账号池' : '创建账号池'} onSubmit={async form => {
      const name = field(form, 'name')
      if (!name) throw new Error('账号池名称必填')
      const body = { name, description: field(form, 'description') }
      if (editor.pool) await patch(`/pools/${editor.pool.id}`, body)
      else await post('/pools', body)
      await done(editor.pool ? '账号池已更新。' : '账号池已创建；请添加成员。')
    }}><label>账号池名称<input name="name" defaultValue={editor.pool?.name} required maxLength={120} /></label><label>简介（可选）<input name="description" defaultValue={editor.pool?.description} maxLength={500} /></label></Modal>}
    {editor?.kind === 'member' && <Modal title={`${editor.member ? '编辑成员' : '添加成员'} · ${editor.pool.name}`} onClose={close} submitLabel={editor.member ? '保存成员' : '加入账号池'} onSubmit={async form => {
      const body = { priority: numeric(form, 'priority'), weight: numeric(form, 'weight'), enabled: checked(form, 'enabled') }
      const path = `/pools/${editor.pool.id}/members`
      if (editor.member) await patch(`${path}/${editor.member.id}`, body)
      else await post(path, { ...body, account_id: field(form, 'account_id') })
      await done(editor.member ? '成员已更新。' : '成员已加入账号池。')
    }}>
      {editor.member ? <p className="form-hint">账号：{editor.member.account_name}</p> : <label>要加入的账号<select name="account_id" required defaultValue=""><option value="" disabled>选择账号</option>{accounts.filter(account => !editor.pool.members.some(member => member.account_id === account.id)).map(account => <option key={account.id} value={account.id}>{account.name} · {account.channel_name}（{account.auth_status}）</option>)}</select></label>}
      <div className="form-grid"><label>成员优先级<input name="priority" type="number" min="1" required defaultValue={editor.member?.priority ?? 100} /></label><label>成员权重<input name="weight" type="number" min="1" required defaultValue={editor.member?.weight ?? 100} /></label></div>
      <label className="checkbox-row"><input name="enabled" type="checkbox" defaultChecked={editor.member?.enabled ?? true} />启用成员</label>
    </Modal>}
    {editor?.kind === 'route' && <RouteModal route={editor.route} pools={pools} plugins={plugins} channels={channels} onClose={close} onDone={done} />}
  </>
}

function RouteModal({ route, pools, plugins, channels, onClose, onDone }: { route?: Route; pools: Pool[]; plugins: Plugin[]; channels: Channel[]; onClose: () => void; onDone: (message: string) => Promise<void> }) {
  return <Modal title={route ? '编辑模型路由' : '新建模型路由'} onClose={onClose} submitLabel={route ? '保存路由' : '创建路由'} onSubmit={async form => {
    const publicModel = field(form, 'public_model'); const upstreamModel = field(form, 'upstream_model')
    if (!publicModel || !upstreamModel) throw new Error('请填写公开模型和上游模型 ID')
    const pluginId = field(form, 'plugin_id') || null; const channelId = field(form, 'channel_id') || null
    if (pluginId && channelId && channels.find(item => item.id === channelId)?.plugin_id !== pluginId) throw new Error('所选渠道与插件约束不匹配')
    const body = { public_model: publicModel, upstream_model: upstreamModel, pool_id: field(form, 'pool_id'), plugin_id: pluginId, channel_id: channelId, priority: numeric(form, 'priority'), weight: numeric(form, 'weight'), max_concurrency: numeric(form, 'max_concurrency'), capabilities: form.getAll('capabilities'), fallback_allowed: checked(form, 'fallback_allowed'), enabled: checked(form, 'enabled'), notes: field(form, 'notes') }
    if (route) await patch(`/routes/${route.id}`, body)
    else await post('/routes', body)
    await onDone(route ? '路由已更新。' : '路由已创建；可运行路由模拟验证候选。')
  }}>
    <div className="form-grid"><label>公开模型名称<input name="public_model" defaultValue={route?.public_model} required maxLength={160} /></label><label>上游模型 ID<input name="upstream_model" defaultValue={route?.upstream_model} required maxLength={160} /></label>
      <label>账号池<select name="pool_id" aria-label="账号池" defaultValue={route?.pool_id ?? ''} required><option value="" disabled>选择账号池</option>{pools.map(item => <option key={item.id} value={item.id}>{item.name}（{item.member_count} 个成员）</option>)}</select></label>
      <label>路由优先级<input name="priority" type="number" min="1" defaultValue={route?.priority ?? 100} required /></label><label>路由权重<input name="weight" type="number" min="1" defaultValue={route?.weight ?? 100} required /></label><label>路由并发（可选）<input name="max_concurrency" type="number" min="1" defaultValue={route?.max_concurrency} /></label>
    </div>
    <details className="form-details" open={Boolean(route?.plugin_id || route?.channel_id || route?.capabilities.length)}><summary>插件、渠道与模型能力约束</summary>
      <div className="form-grid"><label>插件约束<select name="plugin_id" defaultValue={route?.plugin_id ?? ''}><option value="">不限</option>{plugins.map(item => <option key={item.plugin_id} value={item.plugin_id}>{item.plugin_id}</option>)}</select></label><label>渠道约束<select name="channel_id" defaultValue={route?.channel_id ?? ''}><option value="">不限</option>{channels.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}</select></label></div>
      <p className="form-hint">不勾选时使用插件和账号共同支持的能力；勾选后仅保留选择的能力。</p>
      <div className="checkboxes">{[...new Set([...Object.keys(capabilities), ...route?.capabilities || []])].map(id => <label className="checkbox-row" key={id}><input type="checkbox" name="capabilities" value={id} defaultChecked={route?.capabilities.includes(id)} />{capabilities[id] ?? id}</label>)}</div>
    </details>
    <label>备注（可选）<input name="notes" defaultValue={route?.notes} maxLength={500} /></label>
    <div className="checkboxes"><label className="checkbox-row"><input name="enabled" type="checkbox" defaultChecked={route?.enabled ?? true} />启用路由</label><label className="checkbox-row"><input name="fallback_allowed" type="checkbox" defaultChecked={route?.fallback_allowed ?? true} />在安全条件满足时允许备用候选</label></div>
  </Modal>
}
