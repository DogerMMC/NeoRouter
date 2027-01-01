import { useEffect, useState } from 'react'
import { CloudCog, Plus, ShieldCheck } from 'lucide-react'
import { get, patch, post, type Account, type Channel, type FormSchema, type Json, type Operation, type Plugin, type Task } from './api'
import { Badge, Empty, Modal, PageHeader, Panel, SchemaFields, SearchBox, Table, errorMessage, field, formatTime, matches, numeric, schemaValues } from './console-ui'

const oauthFields: FormSchema = { properties: {
  oauth_authorize_url: { title: 'OAuth 授权 URL', format: 'uri' },
  oauth_token_url: { title: 'OAuth 令牌 URL', format: 'uri' },
  oauth_client_id: { title: 'OAuth Client ID' },
  oauth_redirect_uri: { title: 'OAuth 回调 URL（可选）', format: 'uri' },
  oauth_scope: { title: 'OAuth Scope（可选）' },
} }

type Editor = { kind: 'channel'; item?: Channel } | { kind: 'account'; channelId?: string } | { kind: 'operations' | 'reauth'; account: Account }
const oauthConfigured = (item?: Channel) => Boolean(item?.config.oauth_authorize_url && item.config.oauth_token_url && item.config.oauth_client_id)

// Leave completion and challenges to the provider's authorized user flow.
function authorize(url: string) {
  const parsed = new URL(url)
  if (!['https:', 'http:'].includes(parsed.protocol)) throw new Error('授权链接协议无效')
  window.location.assign(parsed.href)
}

export default function ChannelsPage() {
  const [channels, setChannels] = useState<Channel[]>([])
  const [accounts, setAccounts] = useState<Account[]>([])
  const [plugins, setPlugins] = useState<Plugin[]>([])
  const [tab, setTab] = useState<'channels' | 'accounts'>('channels')
  const [search, setSearch] = useState('')
  const [editor, setEditor] = useState<Editor | null>(null)
  const [busy, setBusy] = useState<string | null>(null)
  const [notice, setNotice] = useState('')
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const load = async () => {
    setError('')
    try {
      const [c, a, p] = await Promise.all([get<{ channels: Channel[] }>('/channels'), get<{ accounts: Account[] }>('/accounts'), get<{ plugins: Plugin[] }>('/plugins')])
      setChannels(c.channels); setAccounts(a.accounts); setPlugins(p.plugins)
    } catch (err) { setError(errorMessage(err)) } finally { setLoading(false) }
  }
  useEffect(() => { void load() }, [])
  const close = () => setEditor(null)
  const done = async (message: string) => { close(); await load(); setNotice(message) }
  const run = async (id: string, operation: () => Promise<unknown>, message: string, updateAfterFailure = false) => {
    if (busy) return
    setBusy(id); setError(''); setNotice('')
    try { await operation(); await load(); setNotice(message) } catch (err) { if (updateAfterFailure) await load(); setError(errorMessage(err)) } finally { setBusy(null) }
  }
  const switchTab = (next: typeof tab) => { setTab(next); setSearch('') }
  const channelRows = channels.filter(item => matches(search, item.name, item.plugin_id, item.region))
  const accountRows = accounts.filter(item => matches(search, item.name, item.channel_name, item.auth_status))
  const modalChannel = editor?.kind === 'reauth' ? channels.find(item => item.id === editor.account.channel_id) : undefined
  const canCreate = tab === 'channels' ? plugins.some(item => item.enabled && item.status === 'ready') : channels.some(item => item.enabled)

  return <>
    <PageHeader eyebrow="INGRESS / SOURCES" title="渠道与账号" description="管理上游渠道、账号凭据与授权健康。先创建渠道，再添加账号并测试连接。" onRefresh={() => void load()} action={
      <button className="primary-button" disabled={!canCreate || loading} onClick={() => setEditor(tab === 'channels' ? { kind: 'channel' } : { kind: 'account' })}><Plus size={16} />{tab === 'channels' ? '添加渠道' : '添加账号'}</button>
    } />
    {notice && <p className="inline-notice" role="status">{notice}</p>}
    {error && <p className="form-error inline-notice" role="alert">{error}</p>}
    <div className="tabs"><button className={tab === 'channels' ? 'active' : ''} onClick={() => switchTab('channels')}>渠道 <span>{channels.length}</span></button><button className={tab === 'accounts' ? 'active' : ''} onClick={() => switchTab('accounts')}>账号 <span>{accounts.length}</span></button></div>
    {tab === 'channels' ? <Panel title="渠道实例" subtitle="上游地址和插件配置；凭据仅在账号中提交。">
      <SearchBox placeholder="搜索渠道或插件" value={search} onSearch={setSearch} />
      {channelRows.length ? <Table headers={['渠道名称', '插件', '区域', '活跃 / 账号', '并发 / RPM', '状态', '操作']}>
        {channelRows.map(item => <tr key={item.id}>
          <td><div className="cell-primary"><div className="table-avatar"><CloudCog size={16} /></div><div><strong>{item.name}</strong><small>{String(item.config.base_url ?? '')}</small></div></div></td>
          <td><code>{item.plugin_id}</code><small className="subline">{item.plugin_version ? `v${item.plugin_version} · ` : ''}{item.plugin_status}</small></td>
          <td>{item.region}</td><td>{item.active_account_count} / {item.account_count}</td><td>{item.max_concurrency ?? '—'} / {item.rpm ?? '—'}</td>
          <td><Badge value={item.enabled ? 'enabled' : 'disabled'} /></td>
          <td><div className="row-actions"><button className="row-action" onClick={() => setEditor({ kind: 'channel', item })}>编辑渠道</button>{item.enabled && <button className="row-action" onClick={() => { switchTab('accounts'); setEditor({ kind: 'account', channelId: item.id }) }}>添加此渠道账号</button>}
            <button className="row-action" disabled={Boolean(busy)} onClick={() => void run(item.id, () => patch(`/channels/${item.id}`, { enabled: !item.enabled }), item.enabled ? '渠道已停用。' : '渠道已启用。')}>{item.enabled ? '停用' : '启用'}</button></div></td>
        </tr>)}
      </Table> : <Empty text={loading ? '正在加载渠道…' : search ? '没有匹配的渠道' : !canCreate ? '暂无可用插件，请检查系统状态' : '还没有渠道，请点击添加渠道'} />}
    </Panel> : <Panel title="上游账号" subtitle="授权就绪后才会参与模型路由。">
      <SearchBox placeholder="搜索账号或渠道" value={search} onSearch={setSearch} />
      {accountRows.length ? <Table headers={['账号名称', '渠道', '授权状态', '凭据', '最近检查', '状态', '操作']}>
        {accountRows.map(item => <tr key={item.id}>
          <td><div className="cell-primary"><div className="table-avatar green"><ShieldCheck size={16} /></div><div><strong>{item.name}</strong><small>{item.timezone}</small></div></div></td>
          <td>{item.channel_name || '—'}</td><td><Badge value={item.auth_status} />{item.last_error && <small className="subline" title={item.last_error}>{item.last_error.slice(0, 48)}</small>}{item.cooldown_reason && <small className="subline">冷却中</small>}</td>
          <td><code>{item.credential_hint || '—'}</code><small className="subline">{item.auth_type}</small></td><td>{formatTime(item.last_checked_at)}</td><td><Badge value={item.enabled ? 'enabled' : 'disabled'} /></td>
          <td><div className="row-actions"><button className="row-action" disabled={Boolean(busy)} onClick={() => void run(item.id, () => post(`/accounts/${item.id}/test`), `「${item.name}」连接测试通过。`, true)}>测试连接</button>
            <button className="row-action" onClick={() => setEditor({ kind: 'operations', account: item })}>站点操作</button><button className="row-action" onClick={() => setEditor({ kind: 'reauth', account: item })}>重新授权</button>
            <button className="row-action" disabled={Boolean(busy)} onClick={() => {
              if (!item.enabled || window.confirm('停用此账号会撤销网关中已绑定的会话。继续吗？')) void run(item.id, () => patch(`/accounts/${item.id}`, { enabled: !item.enabled }), item.enabled ? '账号已停用。' : '账号已启用。')
            }}>{item.enabled ? '停用' : '启用'}</button></div></td>
        </tr>)}
      </Table> : <Empty text={loading ? '正在加载账号…' : search ? '没有匹配的账号' : channels.length ? '还没有账号，请点击添加账号' : '请先创建并启用渠道'} />}
    </Panel>}
    {editor?.kind === 'channel' && <ChannelModal key={editor.item?.id ?? 'new-channel'} item={editor.item} plugins={plugins} onClose={close} onDone={done} />}
    {editor?.kind === 'account' && <AccountModal channels={channels.filter(item => item.enabled)} channelId={editor.channelId} onClose={close} onDone={done} />}
    {editor?.kind === 'operations' && <OperationsModal key={editor.account.id} account={editor.account} onClose={close} onDone={done} />}
    {editor?.kind === 'reauth' && <Modal title={`重新授权 · ${editor.account.name}`} onClose={close} submitLabel={editor.account.auth_type === 'oauth' ? '前往上游授权' : '提交新凭据'} onSubmit={async form => {
      const account = editor.account
      if (account.auth_type === 'oauth') {
        if (!oauthConfigured(modalChannel)) throw new Error('请先配置该渠道的 OAuth 授权 URL、令牌 URL 和 Client ID')
        const reply = await post<{ authorize_url?: string }>(`/accounts/${account.id}/reauth`)
        if (!reply.authorize_url) throw new Error('未返回 OAuth 授权链接')
        authorize(reply.authorize_url)
      } else {
        const newKey = field(form, 'api_key')
        if (!newKey) throw new Error('请输入上游 API Key')
        await post(`/accounts/${account.id}/reauth`, { credential: { api_key: newKey } })
        await done('已更新凭据，请执行连接测试以恢复路由。')
      }
    }}>
      {editor.account.auth_type === 'oauth' ? <p className="form-hint">在上游完成授权后，请返回本控制台刷新账号并测试连接。</p> : <label>新上游 API Key<input name="api_key" type="password" autoComplete="off" required /></label>}
    </Modal>}
  </>
}

function ChannelModal({ item, plugins, onClose, onDone }: { item?: Channel; plugins: Plugin[]; onClose: () => void; onDone: (message: string) => Promise<void> }) {
  const usable = plugins.filter(plugin => (plugin.enabled && plugin.status === 'ready') || plugin.plugin_id === item?.plugin_id)
  const [pluginId, setPluginId] = useState(item?.plugin_id || usable[0]?.plugin_id || '')
  const plugin = usable.find(entry => entry.plugin_id === pluginId)
  return <Modal title={item ? '编辑渠道' : '添加渠道'} onClose={onClose} submitLabel={item ? '保存渠道' : '创建渠道'} onSubmit={async form => {
    const name = field(form, 'name')
    if (!name || !plugin) throw new Error('请输入有效的渠道名称并选择插件')
    const config: Json = { ...item?.config }
    for (const key of Object.keys({ ...plugin.manifest.config_schema.properties, ...oauthFields.properties })) delete config[key]
    Object.assign(config, schemaValues(form, plugin.manifest.config_schema, 'config_'), schemaValues(form, oauthFields, 'config_'))
    const body = { name, region: field(form, 'region') || 'default', max_concurrency: numeric(form, 'max_concurrency') || 16, rpm: numeric(form, 'rpm'), notes: field(form, 'notes'), config }
    if (item) await patch(`/channels/${item.id}`, body)
    else await post('/channels', { ...body, plugin_id: pluginId })
    await onDone(item ? '渠道已更新。' : '渠道已创建。下一步：添加账号并测试连接。')
  }}>
    <div className="form-grid"><label>渠道名称<input name="name" defaultValue={item?.name} required maxLength={120} /></label>
      <label>插件<select name="plugin_id" aria-label="插件" value={pluginId} onChange={event => setPluginId(event.target.value)} disabled={Boolean(item)} required>
        {usable.map(entry => <option key={entry.plugin_id} value={entry.plugin_id}>{entry.plugin_id}</option>)}
      </select></label>
      <label>区域<input name="region" defaultValue={item?.region || 'default'} maxLength={80} /></label>
      <label>渠道并发<input name="max_concurrency" type="number" min="1" defaultValue={item?.max_concurrency ?? 16} required /></label>
      <label>渠道 RPM（可选）<input name="rpm" type="number" min="1" defaultValue={item?.rpm} /></label>
      <label>备注（可选）<input name="notes" defaultValue={item?.notes} maxLength={500} /></label>
    </div>
    {plugin && <><p className="form-hint">{plugin.manifest.description}{pluginId === 'webchat-sim' ? ' 此适配器使用已授权的 HTTP 会话接口，不操作真实网页或浏览器 Cookie。' : ''}</p>
      <div className="form-grid" key={pluginId}><SchemaFields schema={plugin.manifest.config_schema} values={item?.config} prefix="config_" /></div>
      {plugin.manifest.auth_types?.includes('oauth') && <details className="form-details"><summary>OAuth 公开客户端配置（可选）</summary><p className="form-hint">使用支持 PKCE 的获准公开客户端。不得填写客户端密钥。回调默认使用本站 /admin/api/auth/oauth/callback。</p><div className="form-grid"><SchemaFields schema={oauthFields} values={item?.config} prefix="config_" /></div></details>}
    </>}
  </Modal>
}

function AccountModal({ channels, channelId, onClose, onDone }: { channels: Channel[]; channelId?: string; onClose: () => void; onDone: (message: string) => Promise<void> }) {
  const [selected, setSelected] = useState(channelId ?? channels[0]?.id ?? '')
  const [authType, setAuthType] = useState('api_key')
  const channel = channels.find(item => item.id === selected)
  return <Modal title="添加账号" onClose={onClose} submitLabel={authType === 'oauth' ? '前往上游授权' : '创建账号'} onSubmit={async form => {
    const name = field(form, 'name')
    if (!name || !channel) throw new Error('请选择渠道并输入有效的账号名称')
    if (authType === 'oauth') {
      const reply = await post<{ authorize_url: string }>(`/channels/${channel.id}/oauth/begin`, { account_name: name })
      authorize(reply.authorize_url)
      return
    }
    const apiKey = field(form, 'api_key')
    if (!apiKey) throw new Error('请输入上游 API Key')
    const credential: Json = { api_key: apiKey }
    const subscriptionAccount = field(form, 'subscription_account_id')
    if (subscriptionAccount) credential.account_id = subscriptionAccount
    await post('/accounts', { name, channel_id: channel.id, auth_type: authType, credential, timezone: field(form, 'timezone'), max_concurrency: numeric(form, 'max_concurrency') })
    await onDone('账号已创建；请执行连接测试以激活账号。')
  }}>
    <div className="form-grid"><label>账号名称<input name="name" required maxLength={120} /></label><label>所属渠道<select name="channel_id" value={selected} onChange={event => { setSelected(event.target.value); setAuthType('api_key') }} required>
      {channels.map(item => <option key={item.id} value={item.id}>{item.name} · {item.plugin_id}</option>)}
    </select></label><label>授权方式<select name="auth_type" value={authType} onChange={event => setAuthType(event.target.value)}><option value="api_key">API Key</option>{oauthConfigured(channel) && <option value="oauth">OAuth（PKCE）</option>}</select></label></div>
    {authType === 'api_key' ? <div className="form-grid">
      <label>上游 API Key<input name="api_key" type="password" autoComplete="off" required /></label>
      {channel?.plugin_id === 'subscription-native' && <label>订阅账号 ID（可选）<input name="subscription_account_id" autoComplete="off" /></label>}
      <label>站点业务时区<input name="timezone" defaultValue="Asia/Shanghai" required /></label><label>账号并发<input name="max_concurrency" type="number" min="1" defaultValue="4" required /></label>
    </div> : <p className="form-hint">请在上游按其授权流程完成操作。看到授权完成页面后，可返回此页刷新账号并测试连接。</p>}
  </Modal>
}

function OperationsModal({ account, onClose, onDone }: { account: Account; onClose: () => void; onDone: (message: string) => Promise<void> }) {
  const [data, setData] = useState<{ operations: Operation[]; account_capabilities: string[]; recent_tasks: Pick<Task, 'id' | 'operation_id' | 'status' | 'result' | 'last_error'>[] } | null>(null)
  const [error, setError] = useState('')
  const [operationId, setOperationId] = useState('')
  useEffect(() => {
    let active = true
    get<NonNullable<typeof data>>(`/accounts/${account.id}/operations`).then(reply => {
      if (active) { setData(reply); setOperationId(reply.operations[0]?.operation_id ?? '') }
    }).catch(err => { if (active) setError(errorMessage(err)) })
    return () => { active = false }
  }, [account.id])
  const operation = data?.operations.find(item => item.operation_id === operationId)
  return <Modal title={`站点操作 · ${account.name}`} onClose={onClose} submitLabel="提交到 Worker" wide onSubmit={operation ? async form => {
    const params = schemaValues(form, operation.input_schema, 'param_')
    if (operation.requires_confirmation && !window.confirm(`确定执行高影响操作「${operation.display_name}」吗？`)) return
    const task = await post<{ task_id: string; created: boolean }>(`/accounts/${account.id}/operations/${operation.operation_id}`, { params })
    await onDone(`${task.created ? '已提交站点操作' : '本业务窗口已存在同一任务'} · ${task.task_id}。请在「任务与审计」查看。`)
  } : undefined}>
    {error && <p className="form-error" role="alert">{error}</p>}
    {!data && !error && <p className="form-hint">正在读取插件操作契约…</p>}
    <p className="form-hint">账号能力：{data?.account_capabilities.join('、') || '尚未同步'}</p>
    {account.entitlement && Object.keys(account.entitlement).length > 0 && <details className="form-details"><summary>授权与权益详情</summary><pre>{JSON.stringify(account.entitlement, null, 2)}</pre></details>}
    {operation && <><label>站点操作<select aria-label="站点操作" value={operationId} onChange={event => setOperationId(event.target.value)}>{data?.operations.map(item => <option key={item.operation_id} value={item.operation_id}>{item.display_name} · {item.operation_id}</option>)}</select></label>
      <p className="form-hint">{operation.description}</p><div className="form-grid" key={operationId}><SchemaFields schema={operation.input_schema} prefix="param_" /></div></>}
    {Boolean(data?.recent_tasks.length) && <details className="form-details"><summary>最近任务（{data?.recent_tasks.length}）</summary>{data?.recent_tasks.map(task => <div className="task-result" key={task.id}><code>{task.operation_id || task.id}</code> <Badge value={task.status} />{task.last_error && <p>{task.last_error}</p>}{task.result && <pre>{JSON.stringify(task.result, null, 2)}</pre>}</div>)}</details>}
  </Modal>
}
