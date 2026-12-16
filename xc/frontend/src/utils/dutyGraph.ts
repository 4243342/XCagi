import type { Edge, Node } from '@vue-flow/core'

export type EmpRow   = { id: string; name?: string; source?: 'catalog' | 'v1_catalog' | 'virtual'; industry?: string }
export type HealthSt = { total: number; success: number; rate: number; lastExecution?: string | null }
export type HealthLv = 'healthy' | 'warn' | 'idle' | 'unknown'
export type LlmActLv = 'activated' | 'no_key' | 'echo_only' | 'unknown'
export type RunNodeStatus = 'idle' | 'pending' | 'running' | 'success' | 'failed' | 'skipped'

interface GraphPorts {
  CENTER_ID: string
  NODE_W: number
  ALL_PLANNED_IDS: ReadonlySet<string>
  ALL_AREAS: Record<string, { label: string; ids: string[] }>
  AREA_COLORS: Record<string, string>
  HEALTH_COLOR: Record<HealthLv, string>
  LLM_ACT_COLOR: Record<LlmActLv, string>
  RUN_STATUS_COLOR: Record<RunNodeStatus, string>
  isDutyGraphMember: (row: EmpRow) => boolean
  isVirtualEmployee: (id: string) => boolean
  healthLevel: (id: string) => HealthLv
  llmActLevel: (id: string) => LlmActLv
  runStatusLevel: (id: string) => RunNodeStatus
  empAreaColor: (id: string) => string
  capabilityLevel: (id: string) => string
  capabilityColor: (id: string) => string
  buildDepEdges: (ids: Set<string>) => Edge[]
  applyAreaLayout: (nodes: Node[], edges: Edge[]) => void
  applyLayout: (nodes: Node[], edges: Edge[]) => void
}

export function createDutyGraph(ports: GraphPorts) {
  const {
    CENTER_ID,
    NODE_W,
    ALL_PLANNED_IDS,
    ALL_AREAS,
    AREA_COLORS,
    HEALTH_COLOR,
    LLM_ACT_COLOR,
    RUN_STATUS_COLOR,
    isDutyGraphMember,
    isVirtualEmployee,
    healthLevel,
    llmActLevel,
    runStatusLevel,
    empAreaColor,
    capabilityLevel,
    capabilityColor,
    buildDepEdges,
    applyAreaLayout,
    applyLayout,
  } = ports

  function buildHubGraph(emps: EmpRow[]) {
    const rosterEmps = emps.filter(isDutyGraphMember)
    const idSet = new Set(rosterEmps.map((e) => e.id))

    const rawNodes: Node[] = [
      {
        id: CENTER_ID,
        type: 'input',
        label: 'MODstore 在岗',
        position: { x: 0, y: 0 },
        style: {
          background: 'var(--color-primary, #6366f1)', color: '#fff',
          fontWeight: '700', border: 'none', borderRadius: '10px',
          padding: '10px 20px', minWidth: '140px', textAlign: 'center',
        },
      },
      ...rosterEmps.map((e) => {
        const hl  = healthLevel(e.id)
        const al  = llmActLevel(e.id)
        const rs  = runStatusLevel(e.id)
        const aColor = empAreaColor(e.id)
        return {
          id: e.id,
          label: e.name || e.id,
          position: { x: 0, y: 0 },
          data: {
            ...e,
            healthLevel: hl,
            healthColor: HEALTH_COLOR[hl],
            areaColor: aColor,
            llmActLevel: al,
            llmActColor: LLM_ACT_COLOR[al],
            runStatus: rs,
            runStatusColor: RUN_STATUS_COLOR[rs],
            capLevel: capabilityLevel(e.id),
            capColor: capabilityColor(e.id),
          },
          style: {
            background: e.source === 'v1_catalog' ? 'var(--color-bg-elevated,#1e1e2e)' : 'var(--color-bg-card,#252535)',
            color: 'var(--color-text-primary,#e0e0e0)',
            border: `1.5px solid ${e.source === 'v1_catalog' ? '#f59e0b88' : aColor + '88'}`,
            borderRadius: '8px', padding: '8px 14px', minWidth: `${NODE_W}px`, fontSize: '0.82rem',
          },
        } satisfies Node
      }),
    ]

    const rawEdges: Edge[] = [
      ...rosterEmps.map((e) => ({
        id: `hub-${e.id}`,
        source: CENTER_ID,
        target: e.id,
        style: { stroke: 'var(--color-border-subtle,#555)', strokeWidth: 1.5 },
      })),
      ...buildDepEdges(idSet),
    ]

    applyLayout(rawNodes, rawEdges)
  }

  function buildAreaGraph(emps: EmpRow[]) {
    const rosterEmps = emps.filter(isDutyGraphMember)
    const deployedIds = new Set(rosterEmps.map((e) => e.id))
    const rawNodes: Node[] = []
    const rawEdges: Edge[] = []

    // Group nodes per area —— 只渲染本区中已在岗的员工；缺岗员工放右侧清单
    for (const [areaId, { label, ids }] of Object.entries(ALL_AREAS)) {
      const color = AREA_COLORS[areaId] ?? '#6366f1'

      // 本区在岗员工 IDs（按 ALL_AREAS 顺序保留稳定排序）
      const liveIds = ids.filter((empId) => deployedIds.has(empId))
      if (liveIds.length === 0) {
        // 整个区都没人在岗，跳过该分组节点，避免空盒子
        continue
      }

      // Parent group node
      rawNodes.push({
        id: areaId,
        type: 'group',
        label,
        position: { x: 0, y: 0 },
        style: {
          background: color + '12',
          border: `1.5px solid ${color}55`,
          borderRadius: '12px',
          padding: '32px 16px 16px',
          minWidth: '260px',
          color: color,
          fontWeight: '700',
          fontSize: '0.8rem',
        },
      })

      // Employee nodes as children（仅在岗）
      for (const empId of liveIds) {
        const emp = rosterEmps.find((e) => e.id === empId)
        const deployed = true
        const hl = healthLevel(empId)

        const al = llmActLevel(empId)
        const rs = runStatusLevel(empId)
        rawNodes.push({
          id: empId,
          label: emp?.name || empId,
          parentNode: areaId,
          extent: 'parent',
          position: { x: 0, y: 0 },
          data: {
            id: empId,
            name: emp?.name,
            source: emp?.source,
            deployed,
            healthLevel: hl,
            healthColor: HEALTH_COLOR[hl],
            areaColor: color,
            llmActLevel: al,
            llmActColor: LLM_ACT_COLOR[al],
            runStatus: rs,
            runStatusColor: RUN_STATUS_COLOR[rs],
            capLevel: capabilityLevel(empId),
            capColor: capabilityColor(empId),
          },
          style: {
            background: !deployed
              ? 'rgba(239,68,68,0.08)'
              : emp?.source === 'v1_catalog'
                ? 'var(--color-bg-elevated,#1e1e2e)'
                : 'var(--color-bg-card,#252535)',
            color: deployed ? 'var(--color-text-primary,#e0e0e0)' : '#ef444488',
            border: !deployed
              ? '1.5px dashed #ef444444'
              : `1.5px solid ${color}66`,
            borderRadius: '7px',
            padding: '6px 12px',
            minWidth: '200px',
            fontSize: '0.8rem',
          },
        })
      }
    }

    // Untracked running employees (not in any yuangon area, and not the virtual butler)
    const untracked = rosterEmps.filter(
      (e) => !ALL_PLANNED_IDS.has(e.id) && !isVirtualEmployee(e.id),
    )
    if (untracked.length) {
      rawNodes.push({
        id: '__untracked__',
        type: 'group',
        label: '游离员工（未在编制内）',
        position: { x: 0, y: 0 },
        style: {
          background: 'rgba(99,102,241,0.08)',
          border: '1.5px dashed #6366f144',
          borderRadius: '12px',
          padding: '32px 16px 16px',
          minWidth: '260px',
          color: '#6366f1',
          fontWeight: '700',
          fontSize: '0.8rem',
        },
      })
      for (const emp of untracked) {
        const hl = healthLevel(emp.id)
        const rs = runStatusLevel(emp.id)
        rawNodes.push({
          id: emp.id,
          label: emp.name || emp.id,
          parentNode: '__untracked__',
          extent: 'parent',
          position: { x: 0, y: 0 },
          data: {
            ...emp,
            healthLevel: hl,
            healthColor: HEALTH_COLOR[hl],
            runStatus: rs,
            runStatusColor: RUN_STATUS_COLOR[rs],
            capLevel: capabilityLevel(emp.id),
            capColor: capabilityColor(emp.id),
          },
          style: {
            background: 'var(--color-bg-card,#252535)',
            color: 'var(--color-text-primary,#e0e0e0)',
            border: '1.5px solid #6366f155',
            borderRadius: '7px', padding: '6px 12px', minWidth: '200px', fontSize: '0.8rem',
          },
        })
      }
    }

    rawEdges.push(...buildDepEdges(deployedIds))
    applyAreaLayout(rawNodes, rawEdges)
  }

  return { buildHubGraph, buildAreaGraph }
}
