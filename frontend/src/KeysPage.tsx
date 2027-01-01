import { useEffect, useState } from 'react'
import { Activity, Code2, KeyRound, Plus } from 'lucide-react'
import { del, get, patch, post, type Key, type Route } from './api'
import { Badge, Empty, Modal, PageHeader, Panel, SearchBox, StatCard, Table, errorMessage, field, formatTime, list, localDateTime, matches, numeric } from './console-ui'

const limits = [
  ['max_concurrency', '并发上限'], ['rpm', '每分钟请求数（RPM）'], ['tpm', '每分钟 Token（TPM）'],
  ['daily_token_limit', '每日 Token'], ['monthly_token_limit', '每月 Token'], ['daily_request_limit', '每日请求数'],
] as const

export default function KeysPage() {
  const [keys, setKeys] = useState<Key[]>([])
  const [models, setModels] = useState<string[]>([])
  const [editor, setEditor] = useState<Key | 'new' | null>(null)
  const [secret, setSecret] = useState('')
  const [search, setSearch] = useState('')
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [busy, setBusy] = useState(false)
  async function load() {
    setError('')
    try {
      const [managed, configured] = await Promise.all([get<{ keys: Key[] }>('/keys'), get<{ routes: Route[] }>('/routes')])
      setKeys(managed.keys); setModels([...new Set(configured.routes.filter(item => item.enabled).map(item => item.public_model))].sort())
    } catch (err) { setError(errorMessage(err)) }
  }
  useEffect(() => { void load() }, [])
  const mutate = async (operation: () => Promise<unknown>, message: string) => {
    setBusy(true); setNotice(''); setError('')
    try { await operation(); await load(); setNotice(message) } catch (err) { setError(errorMessage(err)) } finally { setBusy(false) }
  }
  const visible = keys.filter(item => matches(search, item.name, item.key_prefix, item.status))
  const item = editor === 'new' ? null : editor
  return <>
    <PageHeader eyebrow="GATEWAY / ACCESS" title="模型与 Key" description="下游应用使用网关 Key。可按公开模型、来源、到期时间和调用量限制访问。" onRefresh={() => void load()} action={<button className="primary-button" disabled={Boolean(secret) || busy} onClick={() => setEditor('new')}><Plus size={16} />创建 Key</button>} />
    {notice && <p className="inline-notice" role="status">{notice}</p>}
    {error && <p className="form-error inline-notice" role="alert">{error}</p>}
    <div className="key-summary"><StatCard label="活跃 Key" value={String(keys.filter(entry => entry.status === 'active' && (!entry.expires_at || Date.parse(entry.expires_at) > Date.now())).length)} note="已启用且未过期" icon={KeyRound} /><StatCard label="网关公开模型" value={String(models.length)} note={models.join('、') || '先到路由页配置'} icon={Code2} tone="purple" /><StatCard label="受限 Key" value={String(keys.filter(entry => entry.allowed_models != null).length)} note="限制了访问模型范围" icon={Activity} tone="green" /></div>
    <Panel title="访问 Key" subtitle="明文只在创建或轮换时显示；列表仅显示前缀。">
      <SearchBox placeholder="搜索 Key 名称或前缀" value={search} onSearch={setSearch} />
      {visible.length ? <Table headers={['名称', 'Key 前缀', '允许模型', 'RPM / TPM', '到期时间', '状态', '操作']}>
        {visible.map(entry => {
          const expired = entry.expires_at && Date.parse(entry.expires_at) <= Date.now()
          const revoked = entry.status === 'revoked'
          return <tr key={entry.id}><td><strong>{entry.name}</strong><small className="subline">最近使用：{formatTime(entry.last_used_at)}</small></td><td><code>{entry.key_prefix}</code></td><td>{entry.allowed_models == null ? '所有公开模型' : entry.allowed_models.join('、') || '不允许任何模型'}</td><td>{entry.rpm ?? '—'} / {entry.tpm ?? '—'}</td><td>{formatTime(entry.expires_at)}</td><td><Badge value={expired && entry.status === 'active' ? 'expired' : entry.status} /></td>
            <td><div className="row-actions"><button className="row-action" disabled={busy || revoked} onClick={() => setEditor(entry)}>编辑限制</button>
              {!revoked && <><button className="row-action" disabled={busy} onClick={() => void mutate(() => patch(`/keys/${entry.id}`, { status: entry.status === 'active' ? 'disabled' : 'active' }), entry.status === 'active' ? 'Key 已停用。' : 'Key 已启用。')}>{entry.status === 'active' ? '停用' : '启用'}</button>
                <button className="row-action" disabled={Boolean(secret) || busy} onClick={() => { if (window.confirm(`轮换「${entry.name}」后，旧 Key 立即失效。继续吗？`)) void mutate(async () => { const replacement = await post<Key>(`/keys/${entry.id}/rotate`); setSecret(replacement.api_key || '') }, 'Key 已轮换。') }}>轮换</button>
                <button className="danger-link" disabled={busy} onClick={() => { if (window.confirm(`吊销「${entry.name}」？应用需改用其他 Key。`)) void mutate(() => del(`/keys/${entry.id}`), 'Key 已吊销。') }}>吊销</button></>}
            </div></td>
          </tr>
        })}
      </Table> : <Empty text={search ? '未找到匹配的 Key' : '还未创建网关 Key'} />}
    </Panel>
    {editor && <Modal title={item ? '编辑 Key 限制' : '创建网关 Key'} onClose={() => setEditor(null)} submitLabel={item ? '保存 Key' : '创建 Key'} onSubmit={async form => {
      const name = field(form, 'name')
      if (!name) throw new Error('Key 名称必填')
      const permitted = list(field(form, 'allowed_models'))
      const modelPolicy = field(form, 'model_policy')
      if (!modelPolicy) throw new Error('请选择模型权限范围')
      if (modelPolicy === 'allowlist' && !permitted.length) throw new Error('选择白名单时至少填写一个公开模型')
      const expiresAt = field(form, 'expires_at')
      const limitFields = Object.fromEntries(limits.map(([key]) => [key, numeric(form, key)]).filter(([key, value]) => key !== 'max_concurrency' || value != null))
      const body = { name, ...limitFields, allowed_models: modelPolicy === 'all' ? null : modelPolicy === 'none' ? [] : permitted, allowed_ips: list(field(form, 'allowed_ips')), expires_at: expiresAt ? new Date(expiresAt).toISOString() : null }
      if (item) await patch(`/keys/${item.id}`, body)
      else { const reply = await post<Key>('/keys', body); setSecret(reply.api_key || '') }
      setEditor(null); await load(); setNotice(item ? 'Key 限制已更新。' : '网关 Key 已创建。')
    }}>
      <div className="form-grid"><label>Key 名称<input name="name" required maxLength={120} defaultValue={item?.name} /></label><label>到期时间（本地时间，可选）<input name="expires_at" type="datetime-local" defaultValue={localDateTime(item?.expires_at)} /></label></div>
      <div className="form-grid"><label>模型权限<select name="model_policy" aria-label="模型权限" required defaultValue={!item ? '' : item.allowed_models == null ? 'all' : item.allowed_models.length ? 'allowlist' : 'none'}><option value="" disabled>请选择</option><option value="allowlist">仅白名单模型</option><option value="all">所有公开模型</option><option value="none">不允许任何模型</option></select></label>
      <label>允许的公开模型（逗号分隔）<input name="allowed_models" list="allowed-gateway-models" defaultValue={item?.allowed_models?.join(', ')} placeholder="例如 demo-chat" /><datalist id="allowed-gateway-models">{models.map(model => <option key={model} value={model} />)}</datalist></label></div>
      <label>来源 IP 或 CIDR（可选，逗号分隔）<input name="allowed_ips" defaultValue={item?.allowed_ips?.join(', ')} /></label>
      <details className="form-details" open={limits.some(([name]) => item?.[name] != null)}><summary>网关用量与频率限制（可选）</summary><p className="form-hint">并发留空时创建使用服务默认值，编辑保留当前值。其他限制留空表示不额外限定。</p><div className="form-grid">{limits.map(([key, title]) => <label key={key}>{title}<input type="number" min="1" name={key} defaultValue={item?.[key]} /></label>)}</div></details>
    </Modal>}
    {secret && <SecretModal secret={secret} onClose={() => setSecret('')} />}
  </>
}

function SecretModal({ secret, onClose }: { secret: string; onClose: () => void }) {
  const [notice, setNotice] = useState('')
  return <Modal title="复制新网关 Key" onClose={onClose}>
    <p className="form-hint">明文只显示一次。请先复制到安全位置，再关闭此窗口。</p>
    <label>新网关 Key<input readOnly value={secret} onFocus={event => event.currentTarget.select()} autoComplete="off" /></label>
    <button type="button" className="secondary-button" onClick={async () => {
      try { await navigator.clipboard.writeText(secret); setNotice('已复制。请妥善保管。') }
      catch { setNotice('无法访问剪贴板，请选中输入框内容手动复制。') }
    }}>复制 Key</button>{notice && <p className="form-hint" role="status">{notice}</p>}
  </Modal>
}
