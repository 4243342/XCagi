import { describe, expect, it } from 'vitest'
import { WORKBENCH_MODULES, isWorkbenchModuleActive } from './workbenchModules'

describe('workbenchModules', () => {
  it('registers all workbench modules with unique keys', () => {
    expect(WORKBENCH_MODULES).toHaveLength(6)
    expect(new Set(WORKBENCH_MODULES.map((m) => m.key)).size).toBe(6)
    expect(WORKBENCH_MODULES.map((m) => m.label)).toEqual([
      '智能对话',
      'AI 市场',
      'AI 员工制作',
      '模块制作',
      '我的员工',
      '我的交付',
    ])
  })

  it('each module exposes a route and lazy view loader', () => {
    for (const m of WORKBENCH_MODULES) {
      expect(m.route.name).toBeTruthy()
      expect(typeof m.loadView).toBe('function')
    }
  })

  it('splits employee and module maker into two standalone modules', () => {
    const employee = WORKBENCH_MODULES.find((m) => m.key === 'employee-maker')!
    const modules = WORKBENCH_MODULES.find((m) => m.key === 'module-maker')!
    expect(employee.route.name).toBe('workbench-employee')
    expect(modules.route.name).toBe('workbench-modules')
    expect(isWorkbenchModuleActive(employee, 'workbench-employee')).toBe(true)
    expect(isWorkbenchModuleActive(employee, 'workbench-modules')).toBe(false)
    expect(isWorkbenchModuleActive(modules, 'workbench-modules')).toBe(true)
    expect(isWorkbenchModuleActive(employee, 'workbench-home')).toBe(false)
  })
})
