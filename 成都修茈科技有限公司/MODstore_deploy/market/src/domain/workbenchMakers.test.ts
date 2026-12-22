import { describe, expect, it } from 'vitest'
import { CREATOR_TABS, normalizeCreatorQuery } from './workbenchMakers'

describe('workbenchMakers', () => {
  it('exposes exactly two creator tabs: employee and modules', () => {
    expect(CREATOR_TABS.map((t) => t.mode)).toEqual(['employee', 'modules'])
  })

  it('maps legacy focus values into modules without categories', () => {
    for (const focus of ['repository', 'skill', 'workflow', 'code_skill', 'integrations', 'script']) {
      expect(normalizeCreatorQuery({ focus })).toEqual({
        mode: 'modules',
        needsCanonicalRedirect: true,
      })
    }
    expect(normalizeCreatorQuery({ focus: 'hybrid' })).toEqual({
      mode: 'employee',
      needsCanonicalRedirect: true,
    })
  })

  it('keeps canonical focus values without redirect', () => {
    expect(normalizeCreatorQuery({ focus: 'modules' })).toEqual({
      mode: 'modules',
      needsCanonicalRedirect: false,
    })
    expect(normalizeCreatorQuery({ focus: 'employee' })).toEqual({
      mode: 'employee',
      needsCanonicalRedirect: false,
    })
  })

  it('strips legacy module category params on canonical links', () => {
    expect(normalizeCreatorQuery({ focus: 'modules', type: 'repository' })).toEqual({
      mode: 'modules',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'modules', type: 'script' })).toEqual({
      mode: 'modules',
      needsCanonicalRedirect: true,
    })
  })

  it('falls back to modules for empty or unknown focus', () => {
    expect(normalizeCreatorQuery({})).toEqual({
      mode: 'modules',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'unknown' })).toEqual({
      mode: 'modules',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'modules', type: 'bad' })).toEqual({
      mode: 'modules',
      needsCanonicalRedirect: true,
    })
  })
})
