import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { Activity, AlertTriangle, Database, RefreshCw, Search, X } from 'lucide-react'
import type { FormSchema, Json, SchemaField } from './api'

const labels: Record<string, string> = {
  active: '正常', enabled: '已启用', disabled: '已停用', pending: '待处理',
  running: '运行中', success: '成功', failed: '失败', retry_wait: '等待重试',
  needs_confirmation: '待核对', requires_user_action: '需人工处理', needs_reauth: '需重授权',
  revoked: '已吊销', healthy: '健康', unavailable: '不可用', cooling_down: '冷却中',
  cancelled: '已取消', rejected: '已拒绝', unknown: '未知', ready: '就绪', expired: '已过期',
}

export const statusText = (value?: string) => labels[value || ''] || value || '未知'
export const formatNumber = (value?: number | null) => value == null ? '—' : new Intl.NumberFormat('zh-CN').format(value)
export const formatTime = (value?: string | null) => value ? new Date(value).toLocaleString('zh-CN', { hour12: false }) : '—'
export const errorMessage = (err: unknown) => err instanceof Error ? err.message : '请求失败'
export const matches = (search: string, ...values: (string | null | undefined)[]) => values.some(value => value?.toLowerCase().includes(search.trim().toLowerCase()))
export const field = (form: FormData, name: string) => String(form.get(name) || '').trim()
export const numeric = (form: FormData, name: string) => field(form, name) === '' ? null : Number(field(form, name))
export const checked = (form: FormData, name: string) => form.get(name) === 'on'
export const list = (value: string) => [...new Set(value.split(/[,，\n]/).map(item => item.trim()).filter(Boolean))]

export function PageHeader({ eyebrow, title, description, onRefresh, action }: { eyebrow: string; title: string; description: string; onRefresh?: () => void; action?: ReactNode }) {
  return <div className="page-header"><div><p className="eyebrow">{eyebrow}</p><h1>{title}</h1><p className="description">{description}</p></div><div className="header-actions">{onRefresh && <button className="secondary-button" onClick={onRefresh}><RefreshCw size={16} />刷新</button>}{action}</div></div>
}

export function StatCard({ label, value, note, icon: Icon, tone = 'blue' }: { label: string; value: string; note: string; icon: typeof Activity; tone?: string }) {
  return <div className="stat-card"><div className={`stat-icon ${tone}`}><Icon size={18} /></div><div><span>{label}</span><strong>{value}</strong><small>{note}</small></div></div>
}

export function Empty({ text = '暂无数据' }: { text?: string }) { return <div className="empty"><Database size={22} /><span>{text}</span></div> }
export function Panel({ title, subtitle, children, action }: { title: string; subtitle?: string; children: ReactNode; action?: ReactNode }) {
  return <section className="panel"><div className="panel-head"><div><h2>{title}</h2>{subtitle && <p>{subtitle}</p>}</div>{action}</div>{children}</section>
}
export function Table({ headers, children }: { headers: string[]; children: ReactNode }) { return <div className="table-wrap"><table><thead><tr>{headers.map(header => <th key={header} scope="col">{header}</th>)}</tr></thead><tbody>{children}</tbody></table></div> }

export function Badge({ value }: { value: string }) {
  const tone = ['active', 'success', 'enabled', 'ready', 'healthy'].includes(value) ? 'green'
    : ['failed', 'revoked', 'disabled', 'needs_reauth', 'unavailable', 'rejected'].includes(value) ? 'red'
    : ['pending', 'retry_wait', 'needs_confirmation', 'requires_user_action', 'cooling_down'].includes(value) ? 'amber' : 'blue'
  return <span className={`badge ${tone}`}><i />{statusText(value)}</span>
}

export function SearchBox({ placeholder, value, onSearch }: { placeholder: string; value: string; onSearch: (value: string) => void }) {
  return <div className="toolbar"><label className="search"><Search size={16} /><input type="search" aria-label={placeholder} placeholder={placeholder} value={value} onChange={event => onSearch(event.target.value)} /></label></div>
}

export function Modal({ title, onClose, onSubmit, submitLabel = '保存', children, wide = false }: { title: string; onClose: () => void; onSubmit?: (data: FormData) => Promise<void>; submitLabel?: string; children: ReactNode; wide?: boolean }) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  useEffect(() => {
    const node = dialog.current
    node?.showModal()
    return () => { node?.close() }
  }, [])
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!onSubmit || busy) return
    const data = new FormData(event.currentTarget)
    setBusy(true)
    setError('')
    try { await onSubmit(data) } catch (err) { setError(errorMessage(err)) } finally { setBusy(false) }
  }
  return <dialog ref={dialog} className={`control-modal ${wide ? 'wide' : ''}`} aria-label={title} onCancel={event => { event.preventDefault(); if (!busy) onClose() }}>
    <div className="modal-heading"><h2>{title}</h2><button className="icon-button" type="button" aria-label="关闭" disabled={busy} onClick={onClose}><X size={19} /></button></div>
    <form onSubmit={submit}>
      <fieldset className="modal-body" disabled={busy}>{children}</fieldset>
      {error && <p className="form-error modal-error" role="alert"><AlertTriangle size={15} />{error}</p>}
      <div className="modal-actions"><button className="secondary-button" type="button" onClick={onClose} disabled={busy}>{onSubmit ? '取消' : '关闭'}</button>{onSubmit && <button className="primary-button" type="submit" disabled={busy}>{busy ? '提交中…' : submitLabel}</button>}</div>
    </form>
  </dialog>
}

export function SchemaFields({ schema, values = {}, prefix }: { schema: FormSchema; values?: Json; prefix: string }) {
  return <>{Object.entries(schema.properties || {}).map(([name, spec]) => {
    const formName = `${prefix}${name}`
    const required = schema.required?.includes(name)
    const current = values[name]
    const initial = spec.format === 'date-time' && typeof current === 'string' ? localDateTime(current) : String(current ?? '')
    return <label key={name}>{spec.title || name}{spec.type === 'boolean'
      ? <input type="checkbox" name={formName} defaultChecked={current === true} required={required} />
      : spec.enum ? <select name={formName} defaultValue={initial} required={required}><option value="">请选择</option>{spec.enum.map(value => <option key={value} value={value}>{value}</option>)}</select>
        : <input name={formName} defaultValue={initial} required={required} type={spec.format === 'uri' ? 'url' : spec.format === 'date-time' ? 'datetime-local' : spec.type === 'number' || spec.type === 'integer' ? 'number' : 'text'} placeholder={spec.default == null ? undefined : String(spec.default)} min={spec.minimum} max={spec.maximum} step={spec.type === 'number' ? 'any' : undefined} />}
      {spec.description && <small>{spec.description}</small>}
    </label>
  })}</>
}

export function schemaValues(form: FormData, schema: FormSchema, prefix: string): Json {
  return Object.fromEntries(Object.entries(schema.properties || {}).flatMap(([name, spec]): [string, unknown][] => {
    const inputName = `${prefix}${name}`
    if (spec.type === 'boolean') return [[name, checked(form, inputName)]]
    const raw = String(form.get(inputName) || '')
    if (!raw.trim()) return []
    return [[name, schemaValue(raw, spec)]]
  }))
}

function schemaValue(raw: string, spec: SchemaField) {
  if (spec.type === 'number' || spec.type === 'integer') return Number(raw)
  if (spec.format === 'date-time') return new Date(raw).toISOString()
  // Meaningful whitespace may be part of a plugin's authentication prefix.
  return spec.format === 'uri' ? raw.trim() : raw
}

export function localDateTime(iso?: string | null) {
  if (!iso) return ''
  const date = new Date(iso)
  if (!Number.isFinite(date.getTime())) return ''
  const pad = (value: number) => String(value).padStart(2, '0')
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}T${pad(date.getHours())}:${pad(date.getMinutes())}`
}
