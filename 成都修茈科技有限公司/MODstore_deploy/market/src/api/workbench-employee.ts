import { req, authHeaders } from './shared'

export const workbenchEmployee = {
  employeeBenchReport: (employeeId: string) =>
    req(`/api/workbench/employee-bench-report?employee_id=${encodeURIComponent(employeeId)}`),
  employeeBenchOptimize: (employeeId: string, dimension: string) => {
    const form = new FormData()
    form.append('employee_id', employeeId)
    form.append('dimension', dimension)
    return req('/api/workbench/employee-bench-optimize', {
      method: 'POST',
      body: form,
      timeoutMs: 600_000,
    })
  },
  employeeBenchTest: (employeeId: string, provider?: string, model?: string) =>
    req('/api/workbench/employee-bench-test', {
      method: 'POST',
      body: JSON.stringify({
        employee_id: employeeId,
        provider: provider || null,
        model: model || null,
      }),
      timeoutMs: 600_000,
    }),
  employeePublish: (employeeId: string, opts?: { price?: number; industry?: string; release_channel?: string }) =>
    req('/api/workbench/employee-publish', {
      method: 'POST',
      body: JSON.stringify({ employee_id: employeeId, ...(opts || {}) }),
    }),
  employeeSaveManifest: (manifest: unknown, employeeId?: string, opts?: { provider?: string; model?: string; registerSkills?: boolean }) =>
    req('/api/workbench/employee-save', {
      method: 'POST',
      body: JSON.stringify({
        manifest,
        employee_id: employeeId || null,
        provider: opts?.provider || null,
        model: opts?.model || null,
        register_skills: opts?.registerSkills !== false,
      }),
    }),
  employeeExportZip: async (manifest: unknown, employeeId?: string, opts?: { standalone?: boolean }): Promise<Blob> => {
    const headers = authHeaders() || {}
    headers['Content-Type'] = 'application/json'
    const res = await fetch('/api/workbench/employee-export', {
      method: 'POST',
      headers,
      body: JSON.stringify({
        manifest,
        employee_id: employeeId || null,
        standalone: opts?.standalone === true,
      }),
    })
    if (!res.ok) {
      const err = (await res.json().catch(() => ({}))) as Record<string, unknown>
      throw new Error(String(err?.detail || err?.error || `HTTP ${res.status}`))
    }
    return res.blob()
  },
  employeePushHost: (employeeId: string, fhdBaseUrl?: string) =>
    req('/api/workbench/employee-push-host', {
      method: 'POST',
      body: JSON.stringify({
        employee_id: employeeId,
        fhd_base_url: fhdBaseUrl || null,
      }),
      timeoutMs: 180_000,
    }),
  employeeBenchAutoFix: (employeeId: string) =>
    req('/api/workbench/employee-bench-auto-fix', {
      method: 'POST',
      body: JSON.stringify({ employee_id: employeeId }),
      timeoutMs: 300_000,
    }),
  employeeSyncTest: (employeeId: string, fhdBaseUrl?: string, provider?: string, model?: string, fixedTasks?: Array<Record<string, unknown>>) =>
    req('/api/workbench/employee-sync-test', {
      method: 'POST',
      body: JSON.stringify({
        employee_id: employeeId,
        fhd_base_url: fhdBaseUrl || null,
        provider: provider || null,
        model: model || null,
        ...(fixedTasks && fixedTasks.length ? { fixed_tasks: fixedTasks } : {}),
      }),
      timeoutMs: 600_000,
    }),
  employeeBindKnowledge: (
    employeeId: string,
    memories: Array<{ title: string; category: string; content: string }>,
    files: File[] = [],
  ) => {
    const form = new FormData()
    form.append('employee_id', employeeId)
    form.append('memories', JSON.stringify(memories || []))
    for (const f of files) form.append('files', f)
    return req('/api/workbench/employee-bind-knowledge', {
      method: 'POST',
      body: form,
      timeoutMs: 600_000,
    })
  },
}
