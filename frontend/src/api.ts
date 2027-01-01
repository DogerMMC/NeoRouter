export type Json = Record<string, unknown>

export class ApiError extends Error {
  constructor(message: string, public readonly status: number, public readonly code?: string) {
    super(message)
  }
}

export async function api<T>(path: string, init?: RequestInit): Promise<T> {
  const headers = new Headers(init?.headers)
  if (init?.body && !headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  if (!['GET', 'HEAD', 'OPTIONS'].includes((init?.method || 'GET').toUpperCase())) {
    const token = document.cookie.split('; ').find(item => item.startsWith('neorouter_csrf='))
    if (token) headers.set('X-CSRF-Token', token.slice('neorouter_csrf='.length))
  }
  const response = await fetch(`/admin/api${path}`, { ...init, headers, credentials: 'same-origin', cache: 'no-store' })
  if (!response.ok) {
    let message = `请求失败 (${response.status})`
    let code: string | undefined
    try {
      const body = await response.json() as { error?: { message?: string; code?: string }; detail?: { message?: string } | string }
      message = body.error?.message || (typeof body.detail === 'string' ? body.detail : body.detail?.message) || message
      code = body.error?.code
    } catch { /* keep status message */ }
    if (response.status === 401 && path !== '/auth/login') window.dispatchEvent(new Event('neorouter:session-expired'))
    throw new ApiError(message, response.status, code)
  }
  return response.json() as Promise<T>
}

export const get = <T>(path: string) => api<T>(path)
export const post = <T>(path: string, body: Json = {}) => api<T>(path, { method: 'POST', body: JSON.stringify(body) })
export const patch = <T>(path: string, body: Json) => api<T>(path, { method: 'PATCH', body: JSON.stringify(body) })
export const del = <T>(path: string) => api<T>(path, { method: 'DELETE' })

export interface Overview { requests_today: number; success_today: number; error_rate_today: number; switched_today: number; active_keys: number; accounts_total: number; accounts_healthy: number; task_backlog: number; task_attention: number; auth_issues: { id: string; name: string; auth_status: string; last_error?: string }[]; quota_alerts: { message: string; severity: string }[]; sparkline: { requests: number; errors: number; start: string }[]; recent_requests: RequestRecord[]; worker_online: boolean }
export interface RequestRecord { request_id: string; public_model: string; status: string; duration_ms?: number; total_tokens?: number; usage_source?: string; switched: boolean; started_at?: string; error_message?: string; attempts?: { attempt_no: number; plugin_id: string; upstream_model: string; outcome: string; reason?: string; error_code?: string }[] }
export interface Channel { id: string; name: string; plugin_id: string; region?: string; enabled: boolean; account_count: number; active_account_count: number; plugin_status: string; plugin_version?: string; max_concurrency?: number; rpm?: number; notes?: string; config: Json }
export interface Account { id: string; name: string; channel_id: string; channel_name?: string; plugin_id?: string; auth_type: string; auth_status: string; enabled: boolean; priority: number; weight: number; max_concurrency: number; timezone: string; credential_hint?: string; last_error?: string; last_checked_at?: string; reauth_required?: boolean; entitlement?: Json; capabilities: string[]; cooldown_reason?: string }
export interface PoolMember { id: string; account_id: string; account_name: string; channel_name: string; health: string; enabled: boolean; priority: number; weight: number }
export interface Pool { id: string; name: string; description?: string; member_count: number; members: PoolMember[] }
export interface Route { id: string; public_model: string; upstream_model: string; pool_id: string; pool_name?: string; plugin_id?: string; channel_id?: string; priority: number; weight: number; enabled: boolean; fallback_allowed: boolean; capabilities: string[]; max_concurrency?: number; notes?: string }
export interface Key { id: string; name: string; key_prefix: string; status: string; allowed_models?: string[] | null; allowed_ips?: string[] | null; expires_at?: string | null; max_concurrency?: number; rpm?: number; tpm?: number; daily_token_limit?: number; monthly_token_limit?: number; daily_request_limit?: number; last_used_at?: string; created_at?: string; api_key?: string }
export interface SiteSession { id: string; account_name?: string; model: string; status: string; message_count: number; created_at?: string; last_used_at?: string; expires_at?: string }
export interface Task { id: string; task_type: string; operation_id?: string; account_name?: string; plugin_id?: string; status: string; trigger: string; attempts: number; max_attempts: number; scheduled_at?: string; created_at?: string; last_error?: string; result?: Json; task_attempts?: Json[] }
export interface AuditEntry { id: string; actor: string; action: string; target_type: string; target_id?: string; outcome: string; created_at: string; detail?: Json }
export interface SchemaField { type?: string; title?: string; format?: string; description?: string; default?: string | number | boolean; enum?: (string | number)[]; minimum?: number; maximum?: number }
export interface FormSchema { properties?: Record<string, SchemaField>; required?: string[] }
export interface Operation { operation_id: string; display_name: string; description: string; kind: string; input_schema: FormSchema; schedule_allowed: boolean; requires_confirmation: boolean }
export interface Plugin { plugin_id: string; version: string; enabled: boolean; status: string; contract_version: string; manifest: { description?: string; capabilities?: string[]; config_schema: FormSchema; auth_types?: string[]; operations: Operation[] } }
