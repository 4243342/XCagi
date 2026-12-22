import { describe, expect, it } from 'vitest'
import {
  CLIENT_WORKSHOPS,
  clientWorkshopNodeId,
  getClientWorkshop,
  listClientWorkshops,
  parseClientWorkshopNodeId,
  resolveClientWorkshopRoute,
  workshopsForArea,
} from './clientWorkshops'

describe('clientWorkshops', () => {
  it('seeds four enabled workshops without the retired materials entry', () => {
    expect(CLIENT_WORKSHOPS.length).toBe(4)
    expect(listClientWorkshops().length).toBe(4)
    expect(getClientWorkshop('wb-materials')).toBeUndefined()
  })

  it('retires the chat / make / voice gear entries into one smart chat entry', () => {
    for (const gear of ['direct', 'make', 'voice'] as const) {
      expect(getClientWorkshop(`wb-gear-${gear}`)).toBeUndefined()
    }
    const chat = getClientWorkshop('wb-chat')
    expect(chat?.label).toBe('智能对话')
    expect(chat?.kind).toBe('page')
    expect(resolveClientWorkshopRoute(chat!)).toMatchObject({
      name: 'workbench-home',
      query: undefined,
    })
  })

  it('workshopsForArea links smart chat to craft-workshop', () => {
    const linked = workshopsForArea('craft-workshop')
    expect(linked.some((w) => w.id === 'wb-chat')).toBe(true)
  })

  it('node id prefix round-trips', () => {
    const nid = clientWorkshopNodeId('wb-unified')
    expect(parseClientWorkshopNodeId(nid)).toBe('wb-unified')
    expect(parseClientWorkshopNodeId('intent-analyst')).toBeNull()
  })

  it('page workshops have unique destinations', () => {
    const destinations = listClientWorkshops()
      .filter((w) => w.kind === 'page')
      .map((w) => `${String(w.route?.name || '')}:${JSON.stringify(w.route?.query || {})}`)
    expect(new Set(destinations).size).toBe(destinations.length)
  })
})
