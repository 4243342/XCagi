import { shallowMount } from '@vue/test-utils'
import { nextTick, ref } from 'vue'
import { describe, expect, it, vi } from 'vitest'
import { Controls } from '@vue-flow/controls'
import { MiniMap } from '@vue-flow/minimap'
import DutyFlowGraph from '../../../admin-console/src/components/workflow/dutyRoster/DutyFlowGraph.vue'

const dimensions = ref({ width: 0, height: 600 })
const setViewport = vi.fn()
vi.mock('@vue-flow/core', async importOriginal => ({
  ...(await importOriginal<typeof import('@vue-flow/core')>()),
  useVueFlow: () => ({ dimensions, setViewport }),
}))

describe('employee roster graph viewport', () => {
  it.each([
    [390, true, 'top-left'],
    [1024, true, 'top-left'],
    [1200, true, 'top-right'],
    [1440, true, 'top-right'],
    [390, false, 'bottom-left'],
  ] as const)('places controls for width %i, department %s', async (width, department, position) => {
    dimensions.value.width = width
    setViewport.mockClear()
    const nodes = [{ id: 'dept', type: 'group', position: { x: 0, y: 0 }, style: { width: '492px' } }]
    const wrapper = shallowMount(DutyFlowGraph, {
      props: {
        department, flowNodes: nodes, flowEdges: [], flowBgPatternColor: '#eee',
        miniMapMaskColor: '#fff', nodeLoopActive: () => false, handleNodeClick: vi.fn(),
      },
      global: { renderStubDefaultSlot: true },
    })
    try {
      await nextTick()
      const controls = wrapper.getComponent(Controls)
      expect(controls.props('position')).toBe(position)
      expect(wrapper.getComponent(MiniMap).props('position')).toBe('top-right')
      if (department) {
        expect(setViewport).toHaveBeenCalledWith(expect.objectContaining({ y: width < 1200 ? 100 : 12 }))
      }
      setViewport.mockClear()
      await wrapper.setProps({ flowNodes: nodes.map(node => ({ ...node, label: 'updated' })) })
      expect(setViewport).not.toHaveBeenCalled()
    } finally {
      wrapper.unmount()
    }
  })
})
