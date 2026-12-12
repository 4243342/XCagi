import { mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import { areas, management_professions } from '../../../config/duty_roster.json'
import DutyRunPanel from '../../../admin-console/src/components/workflow/dutyRoster/DutyRunPanel.vue'

describe('management task assignment', () => {
  it('assigns each planned employee to one of twelve professional groups', () => {
    const planned = Object.values(areas).flatMap(area => area.ids)
    const assigned = Object.values(management_professions).flat()
    expect(Object.keys(management_professions)).toHaveLength(12)
    expect(assigned).toHaveLength(12)
    expect(assigned.length).toBe(new Set(assigned).size)
    expect(new Set(assigned)).toEqual(new Set(planned))
  })

  it('emits the official employee ID and keeps custom employees selectable after a roster refresh', async () => {
    const startGraphRun = vi.fn()
    const wrapper = mount(DutyRunPanel, {
      props: {
        runTargetId: '', runMaxConcurrency: 1, runTaskBrief: '复核交付', runInputJson: '{}',
        runIncludeDependencies: false, runAllowHighRisk: false, showRunPanel: true,
        runBusy: false, runError: '', latestRun: null, startGraphRun,
        employees: [
          { id: 'test-qa-runner', name: '测试质量运行员' },
          { id: 'top-architect', name: '顶级架构师员工' },
          { id: 'tenant-custom', name: '自定义员工' },
        ],
      },
    })
    const target = wrapper.get('select')
    expect(target.findAll('optgroup').map(group => group.attributes('label')))
      .toEqual(['研发', '独立测试与验收', '其他员工'])
    expect(target.findAll('option').map(option => option.element.value))
      .toEqual(['', 'top-architect', 'test-qa-runner', 'tenant-custom'])
    await target.setValue('test-qa-runner')
    expect(wrapper.emitted('update:runTargetId')).toEqual([['test-qa-runner']])
    await wrapper.setProps({ runTargetId: 'test-qa-runner' })
    expect(wrapper.get('button').text()).toContain('派工确认')
    expect(wrapper.findAll('input[type=checkbox]')).toHaveLength(0)
    await wrapper.get('button').trigger('click')
    expect(startGraphRun).toHaveBeenCalledOnce()
    expect(wrapper.emitted('update:runAllowHighRisk')).toBeUndefined()
    await wrapper.setProps({ runTargetId: 'fhd-core-maintainer', employees: [
      { id: 'fhd-core-maintainer', name: '核心应用维护员（历史）' },
      { id: 'tenant-custom', name: '自定义员工' },
    ] })
    expect(target.findAll('option').map(option => option.element.value))
      .toEqual(['', 'tenant-custom'])
    expect(target.findAll('optgroup')).toHaveLength(1)
    expect(wrapper.get('button').element.disabled).toBe(true)
    await target.setValue('tenant-custom')
    await wrapper.setProps({ runTargetId: 'tenant-custom' })
    expect(wrapper.get('button').text()).toBe('开始运行')
    expect(wrapper.findAll('input[type=checkbox]')).toHaveLength(2)
    expect(wrapper.emitted('update:runTargetId')).toEqual([['test-qa-runner'], ['tenant-custom']])
  })
})
