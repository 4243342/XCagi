import { productReadAccountEpoch } from '@/utils/productReadAccountScope'
import { flushPromises, mount } from '@vue/test-utils'
import { describe, expect, it, vi } from 'vitest'
import EmployeeScheduleRegistration from './EmployeeScheduleRegistration.vue'
import market from '@/api/xcmaxMarketProxy'

vi.mock('@/api/xcmaxMarketProxy', () => ({
  default: { localEmployeeCronJobs: vi.fn(), localSetEmployeeCronRegistration: vi.fn() },
}))

describe('employee schedule window', () => {
  it('shows and confirms the current daily local plan when an old enrollment needs confirmation', async () => {
    const job = {
      job_id: 'tokyo',
      employee_id: 'mine',
      task: '开店核对',
      weekdays: [1, 3, 5],
      schedule_rule: 'current-plan',
      hour: 9,
      minute: 5,
      timezone: 'Asia/Tokyo',
      registration_enabled: false,
      registration_status: 'confirmation_required',
      next_run_at: '2027-01-04T09:05:00+09:00',
      effective_start: null,
      effective_end: null,
    }
    vi.mocked(market.localEmployeeCronJobs).mockResolvedValue({ jobs: [job] })
    vi.mocked(market.localSetEmployeeCronRegistration).mockResolvedValue({})
    const wrapper = mount(EmployeeScheduleRegistration, { props: { employeeId: 'mine' } })
    try {
      await flushPromises()
      expect(wrapper.text()).toContain('计划待重新确认')
      expect(wrapper.text()).toContain('星期 1、3、5 · 09:05（Asia/Tokyo）')
      expect(wrapper.text()).toContain('暂停新轮次；原任务和历史回执保留')
      expect(wrapper.text()).toContain(job.next_run_at)
      await wrapper.get('form').trigger('submit')
      await flushPromises()
      expect(market.localSetEmployeeCronRegistration).toHaveBeenCalledWith('tokyo', true, {
        notify_on_result_ready: false,
        schedule_rule: 'current-plan',
        effective_start: null,
        effective_end: null,
      })
    } finally {
      wrapper.unmount()
    }
  })

  it('shows the authoritative status and edits the selected employee without running work', async () => {
    const job = {
      job_id: 'daily',
      employee_id: 'mine',
      task: '月末盘点',
      registration_enabled: true,
      registration_status: 'expired',
      effective_start: null,
      effective_end: '2027-01-10T00:00:00Z',
    }
    vi.mocked(market.localEmployeeCronJobs)
      .mockResolvedValueOnce({ jobs: [job, { ...job, employee_id: 'other', task: '隐藏作业' }] })
      .mockResolvedValueOnce({ jobs: [{ ...job, registration_status: 'upcoming' }] })
    vi.mocked(market.localSetEmployeeCronRegistration).mockResolvedValue({})
    const wrapper = mount(EmployeeScheduleRegistration, { props: { employeeId: 'mine' } })
    await flushPromises()
    expect(wrapper.text()).toContain('已到期')
    expect(wrapper.text()).not.toContain('隐藏作业')
    await wrapper.findAll('input')[0].setValue('2027-01-02T08:30')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(market.localSetEmployeeCronRegistration).toHaveBeenCalledWith('daily', true, {
      notify_on_result_ready: false,
      effective_start: '2027-01-02T08:30:00.000Z',
      effective_end: '2027-01-10T00:00:00Z',
    })
    expect(wrapper.text()).toContain('待生效')
  })

  it('shows the local monthly plan and confirms its original rule without starting a run', async () => {
    const job = {
      job_id: 'twice',
      employee_id: 'mine',
      task: '月内复核',
      monthdays: [1, 15],
      monthly_rule: 'frozen',
      hour: 9,
      minute: 5,
      timezone: 'Asia/Shanghai',
      next_run_at: '2027-02-15T09:05:00+08:00',
      registration_enabled: false,
      effective_start: null,
      effective_end: null,
    }
    vi.mocked(market.localEmployeeCronJobs).mockResolvedValue({ jobs: [job] })
    vi.mocked(market.localSetEmployeeCronRegistration).mockResolvedValue({})
    const wrapper = mount(EmployeeScheduleRegistration, { props: { employeeId: 'mine' } })
    await flushPromises()
    expect(wrapper.text()).toContain('每月 1、15 日 09:05（Asia/Shanghai）')
    expect(wrapper.text()).toContain(job.next_run_at)
    expect(wrapper.get('button').text()).toContain('确认月度计划')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(market.localSetEmployeeCronRegistration).toHaveBeenCalledWith('twice', true, {
      notify_on_result_ready: false,
      monthly_rule: 'frozen',
      effective_start: null,
      effective_end: null,
    })
  })
})

it('links only a settled task identity without treating admission observations as runs', async () => {
  const job = {
    employee_id: 'mine',
    task: '定时对账',
    schedule: 'monthly',
    weekdays: [],
    monthdays: [1, 15],
    hour: 9,
    minute: 5,
    timezone: 'Asia/Shanghai',
  }
  vi.mocked(market.localEmployeeCronJobs).mockResolvedValueOnce({
    jobs: [
      { ...job, job_id: 'daily', result: { task_id: 'employee_cron_a' } },
      { ...job, job_id: 'waiting', admission_observation: { task_id: 'not-a-run' } },
      { ...job, job_id: 'invalid', result: { task_id: '   ' } },
    ],
  })
  const wrapper = mount(EmployeeScheduleRegistration, {
    props: { employeeId: 'mine' },
    global: {
      stubs: {
        RouterLink: {
          props: ['to'],
          template: '<a :data-task="to.query.task" :data-employee="to.query.employee" :data-route="to.name"><slot/></a>',
        },
      },
    },
  })
  await flushPromises()
  expect(
    wrapper
      .get('fieldset')
      .text()
      .match(/每月 1、15 日/g),
  ).toHaveLength(1)
  expect(wrapper.findAll('a')).toHaveLength(1)
  expect(wrapper.get('a').text()).toBe('历次运行')
  expect(wrapper.get('a').attributes()).toMatchObject({
    'data-task': 'employee_cron_a',
    'data-employee': 'mine',
    'data-route': 'employee-workbench',
  })
})

it('requires an explicit result opt-in and reads back the authoritative preference', async () => {
  const job = { job_id: 'daily', employee_id: 'mine', task: '核对', registration_enabled: true, effective_start: null, effective_end: null }
  vi.mocked(market.localEmployeeCronJobs)
    .mockResolvedValueOnce({ jobs: [job] })
    .mockResolvedValueOnce({ jobs: [{ ...job, notify_on_result_ready: true }] })
    .mockResolvedValueOnce({ jobs: [{ ...job, registration_enabled: false }] })
  vi.mocked(market.localSetEmployeeCronRegistration).mockResolvedValue({})
  const wrapper = mount(EmployeeScheduleRegistration, { props: { employeeId: 'mine' } })
  try {
    await flushPromises()
    expect((wrapper.get('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(false)
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(market.localSetEmployeeCronRegistration).toHaveBeenLastCalledWith('daily', true, {
      notify_on_result_ready: true,
      effective_start: null,
      effective_end: null,
    })
    expect((wrapper.get('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(true)
    expect(wrapper.text()).toContain('提醒不代表已读或签收')
    await wrapper.get('button[type="button"]').trigger('click')
    await flushPromises()
    expect(market.localSetEmployeeCronRegistration).toHaveBeenLastCalledWith('daily', false, undefined)
    expect((wrapper.get('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(false)
  } finally {
    wrapper.unmount()
  }
})

it('retains the unsaved explicit choice when the original enrollment rejects a stale request', async () => {
  vi.mocked(market.localEmployeeCronJobs).mockResolvedValue({
    jobs: [{ job_id: 'daily', employee_id: 'mine', task: '核对', registration_enabled: true }],
  })
  vi.mocked(market.localSetEmployeeCronRegistration).mockRejectedValue(Object.assign(new Error('登记已变更，请重新确认'), { status: 409 }))
  const wrapper = mount(EmployeeScheduleRegistration, { props: { employeeId: 'mine' } })
  try {
    await flushPromises()
    await wrapper.get('input[type="checkbox"]').setValue(true)
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.get('fieldset').element).toHaveProperty('disabled', false)
    expect(wrapper.get('[role="alert"]').text()).toContain('登记已变更')
    expect((wrapper.get('input[type="checkbox"]').element as HTMLInputElement).checked).toBe(true)
  } finally {
    wrapper.unmount()
  }
})

describe('recovering the original schedule registration', () => {
  const job = { job_id: 'daily', employee_id: 'mine', task: '核对', registration_enabled: true }
  const mountForm = () => mount(EmployeeScheduleRegistration, { props: { employeeId: 'mine' } })

  it.each(['initial', 'save', 'readback'])('bounds a stalled %s and rechecks without posting', async stage => {
    vi.useFakeTimers()
    const read = vi.mocked(market.localEmployeeCronJobs).mockReset()
    const write = vi.mocked(market.localSetEmployeeCronRegistration).mockReset()
    let finish!: (result: unknown) => void
    const delayed = new Promise(resolve => { finish = resolve })
    if (stage !== 'initial') read.mockResolvedValueOnce({ jobs: [job] })
    if (stage === 'save') write.mockReturnValueOnce(delayed)
    else {
      read.mockReturnValueOnce(delayed)
      write.mockResolvedValueOnce({ success: true })
    }
    read.mockResolvedValue({ jobs: [{ ...job, notify_on_result_ready: true }] })
    const wrapper = mountForm()
    try {
      await flushPromises()
      if (stage !== 'initial') {
        await wrapper.get('input[type="checkbox"]').setValue(true)
        await wrapper.get('form').trigger('submit')
        await wrapper.get('form').trigger('submit')
        await flushPromises()
      }
      await vi.advanceTimersByTimeAsync(30_000)
      expect(wrapper.text()).toContain('重新核对登记')
      if (stage !== 'initial') {
        expect(wrapper.text()).toContain('待核对')
        await wrapper.get('form').trigger('submit')
      }
      await wrapper.get('button.recheck').trigger('click')
      await flushPromises()
      finish({ jobs: [job] })
      await flushPromises()
      expect(wrapper.find('[role="alert"]').exists()).toBe(false)
      expect(wrapper.get('input[type="checkbox"]').element).toHaveProperty('checked', true)
      expect(write).toHaveBeenCalledTimes(stage === 'initial' ? 0 : 1)
    } finally {
      wrapper.unmount()
      vi.useRealTimers()
    }
  })

  it('does not let an old account replace the current registration', async () => {
    let finish!: (result: unknown) => void
    vi.mocked(market.localEmployeeCronJobs).mockReset()
      .mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
      .mockResolvedValue({ jobs: [{ ...job, task: '新账号的计划' }] })
    const wrapper = mountForm()
    try {
      const signal = vi.mocked(market.localEmployeeCronJobs).mock.calls[0][0]
      productReadAccountEpoch.value++
      expect(signal?.aborted).toBe(true)
      await flushPromises()
      finish({ jobs: [{ ...job, task: '旧账号的计划' }] })
      await flushPromises()
      expect(wrapper.text()).toContain('新账号的计划')
      expect(wrapper.text()).not.toContain('旧账号的计划')
    } finally {
      wrapper.unmount()
    }
  })
})
