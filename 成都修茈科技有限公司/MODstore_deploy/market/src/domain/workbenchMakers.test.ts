import { describe, expect, it } from 'vitest'
import {
  CREATOR_TABS,
  DEFAULT_MODULE_TYPE,
  MODULE_TYPE_TABS,
  isModuleType,
  normalizeCreatorQuery,
} from './workbenchMakers'

describe('workbenchMakers', () => {
  it('exposes exactly two creator tabs: employee and modules', () => {
    expect(CREATOR_TABS.map((t) => t.mode)).toEqual(['employee', 'modules'])
  })

  it('maps legacy focus values into module types', () => {
    expect(normalizeCreatorQuery({ focus: 'repository' })).toMatchObject({
      mode: 'modules',
      moduleType: 'repository',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'skill' })).toMatchObject({
      mode: 'modules',
      moduleType: 'workflow',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'workflow' })).toMatchObject({
      mode: 'modules',
      moduleType: 'workflow',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'code_skill' })).toMatchObject({
      mode: 'modules',
      moduleType: 'code_skill',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'integrations' })).toMatchObject({
      mode: 'modules',
      moduleType: 'integrations',
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'hybrid' })).toMatchObject({
      mode: 'employee',
      needsCanonicalRedirect: true,
    })
  })

  it('keeps canonical focus=modules&type=... without redirect', () => {
    for (const tab of MODULE_TYPE_TABS) {
      expect(normalizeCreatorQuery({ focus: 'modules', type: tab.type })).toMatchObject({
        mode: 'modules',
        moduleType: tab.type,
        needsCanonicalRedirect: false,
      })
    }
    expect(normalizeCreatorQuery({ focus: 'employee' })).toMatchObject({
      mode: 'employee',
      needsCanonicalRedirect: false,
    })
  })

  it('falls back to default module type for empty or unknown focus', () => {
    expect(normalizeCreatorQuery({})).toMatchObject({
      mode: 'modules',
      moduleType: DEFAULT_MODULE_TYPE,
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'unknown' })).toMatchObject({
      mode: 'modules',
      moduleType: DEFAULT_MODULE_TYPE,
      needsCanonicalRedirect: true,
    })
    expect(normalizeCreatorQuery({ focus: 'modules', type: 'bad' })).toMatchObject({
      mode: 'modules',
      moduleType: DEFAULT_MODULE_TYPE,
      needsCanonicalRedirect: true,
    })
  })

  it('validates module types', () => {
    expect(isModuleType('script')).toBe(true)
    expect(isModuleType('bad')).toBe(false)
    expect(isModuleType(undefined)).toBe(false)
  })
})
