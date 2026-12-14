import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import { test } from 'node:test'
import { fileURLToPath } from 'node:url'

// Synthetic parser fixtures only; never use these as browser/device evidence.
const comparator = fileURLToPath(new URL('./compare-memory.mjs', import.meta.url))
function fixture(side, selection = side === 'candidate') {
  const points = []
  const add = (label, count) => points.push({
    label, at_ms: points.length, loaded_records: count,
    mounted_business_rows: count ? Math.min(count, 100) : 0,
    total_nodes: 200, chromium_heap_used_bytes: 1234,
    mount_ms: label.includes('loaded-') ? 3 : null,
    ...(selection ? { selected_records: label.includes('selected-') ? count : 0 } : {}),
    ...(label.includes('selected-') ? { selection_ms: 4 } : {}),
  })
  add('empty', 0)
  for (const count of [1000, 10000]) {
    add('loaded-' + count, count)
    if (selection) add('selected-' + count, count)
    add('cleared-' + count, 0)
  }
  for (let i = 1; i <= 30; i++) {
    add('soak-loaded-' + i, 10000)
    if (selection) add('soak-selected-' + i, 10000)
    add('soak-cleared-' + i, 0)
  }
  return { evidence_type: 'measured', completed: true,
    runner: { node: process.version, browser: 'chromium', viewport: { width: 1440, height: 900 } },
    source_sha: (side === 'baseline' ? 'a' : 'b').repeat(40),
    baseline_or_candidate: side, point_count: points.length, points, page_errors: [] }
}
const referenceShas = ['a'.repeat(40), 'b'.repeat(40)]
function run(t, mutate, expected, mutateBaseline = () => {}, options = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'compare-memory-test-'))
  t.after(() => fs.rmSync(root, { recursive: true, force: true }))
  const baseline = fixture('baseline'), candidate = fixture('candidate')
  mutateBaseline(baseline)
  mutate(candidate)
  for (const [side, data] of [['baseline', baseline], ['candidate', candidate]]) {
    const dir = path.join(root, side, 'long-list')
    fs.mkdirSync(dir, { recursive: true })
    fs.writeFileSync(path.join(dir, 'memory-curve.json'), JSON.stringify(data))
    if (options.duplicate && side === 'candidate') {
      fs.mkdirSync(path.join(dir, 'old'))
      fs.writeFileSync(path.join(dir, 'old', 'memory-curve.json'), JSON.stringify(data))
    }
    if (options.shas) {
      const environment = { source_sha: data.source_sha, node: process.version, chromium: '123.0.0.0',
        platform: 'linux', architecture: 'x64', lock_sha256: 'a'.repeat(64), run_id: '123', attempt: '1' }
      Object.assign(environment, options.sharedEnvironment)
      if (side === 'candidate') Object.assign(environment, options.environment)
      fs.writeFileSync(path.join(root, side, 'environment.json'), JSON.stringify(environment))
    }
  }
  const result = spawnSync(process.execPath, [comparator, root, ...(options.shas ?? [])], { encoding: 'utf8' })
  assert.equal(result.status, expected, result.stderr)
  const output = path.join(root, 'long-list-comparison.json')
  assert.equal(fs.existsSync(output), expected === 0)
  if (expected === 0) {
    const report = JSON.parse(fs.readFileSync(output, 'utf8'))
    assert.equal(report.labels.length, baseline.points.length)
    assert.equal(report.raw.candidate.length, 97)
    const latency = report.rows.find(row => row.metric === 'selection_ms' && row.label === 'selected-10000')
    assert.equal(latency.candidate, 4)
    const modernBaseline = baseline.points.some(point => point.label === 'selected-10000')
    assert.equal(latency.baseline, modernBaseline ? 4 : null)
    assert.equal(latency.change_pct, modernBaseline ? 0 : null)
  }
}
test('accept complete 30-cycle measurements', t => run(t, () => {}, 0))
test('compare selection latency when both runs measured it', t => run(t, () => {}, 0,
  d => Object.assign(d, fixture('baseline', true))))
test('reject partial baseline selection measurements', t => run(t, () => {}, 1, d => {
  Object.assign(d, fixture('baseline', true))
  d.points = d.points.filter(p => p.label !== 'selected-1000')
  d.point_count = d.points.length
}))
const negatives = {
  'missing candidate selection measurements': d => Object.assign(d, fixture('candidate', false)),
  'missing selection duration': d => { delete d.points.find(p => p.label === 'selected-1000').selection_ms },
  'negative selection duration': d => { d.points.find(p => p.label === 'soak-selected-15').selection_ms = -1 },
  'wrong selected count': d => { d.points.find(p => p.label === 'selected-10000').selected_records = 100 },
  'selection retained after clear': d => { d.points.find(p => p.label === 'soak-cleared-30').selected_records = 1 },
  'missing one selection cycle': d => {
    d.points = d.points.filter(p => p.label !== 'soak-selected-15')
    d.point_count = d.points.length
  },
  'legacy 1k loop with six sampled pairs': d => {
    d.points = d.points.filter(p => !p.label.startsWith('soak-') || Number(p.label.split('-').at(-1)) % 5 === 0)
    for (const p of d.points) if (p.label.startsWith('soak-loaded-')) p.loaded_records = 1000
    d.point_count = d.points.length
  },
  'missing heap metric': d => delete d.points[1].chromium_heap_used_bytes,
  'missing SHA': d => { d.source_sha = '' },
  'duplicate label': d => { d.points.push(d.points[1]); d.point_count++ },
  'negative heap metric': d => { d.points[1].chromium_heap_used_bytes = -1 },
  'missing cycle sample': d => { d.points.splice(10, 1); d.point_count-- },
  'wrong side': d => { d.baseline_or_candidate = 'baseline' },
  'wrong point count': d => { d.point_count++ },
  'page error': d => { d.page_errors.push('error') },
  'wrong soak size': d => { d.points.find(p => p.label === 'soak-loaded-15').loaded_records = 1000 },
  'unmounted loaded rows': d => { d.points.find(p => p.label === 'soak-loaded-15').mounted_business_rows = 0 },
  'retained rows after clear': d => { d.points.find(p => p.label === 'soak-cleared-15').mounted_business_rows = 1 },
  'out-of-order points': d => { [d.points[9], d.points[10]] = [d.points[10], d.points[9]] },
  'too many candidate rows': d => { d.points[1].mounted_business_rows = 101 },
  'unfinished run': d => { d.completed = false },
}
for (const [name, mutate] of Object.entries(negatives)) {
  test('reject ' + name, t => run(t, mutate, 1))
}
test('reject baseline page error', t => run(t, () => {}, 1, d => d.page_errors.push('error')))

test('bind each curve to the requested commits and actual runtime', t =>
  run(t, () => {}, 0, undefined, { shas: referenceShas }))
test('reject swapped, syntactically valid commits', t =>
  run(t, () => {}, 1, undefined, { shas: [...referenceShas].reverse() }))
test('reject the same commit on both sides', t =>
  run(t, () => {}, 1, undefined, { shas: [referenceShas[0], referenceShas[0]] }))
test('reject multiple raw curves under one side', t =>
  run(t, () => {}, 1, undefined, { shas: referenceShas, duplicate: true }))
for (const [key, value] of Object.entries({ source_sha: referenceShas[0], chromium: '122.0',
  node: 'v18', run_id: '124', attempt: '2', platform: 'darwin', architecture: 'arm64', lock_sha256: 'x' })) {
  test('reject mismatched or invalid environment ' + key, t =>
    run(t, () => {}, 1, undefined, { shas: referenceShas, environment: { [key]: value } }))
}

test('accept different valid lock digests', t =>
  run(t, () => {}, 0, undefined, { shas: referenceShas, environment: { lock_sha256: 'b'.repeat(64) } }))
test('keep legacy offline comparisons without viewport', t =>
  run(t, d => { delete d.runner.viewport }, 0, d => { delete d.runner.viewport }))
test('reject missing baseline viewport with requested SHAs', t =>
  run(t, () => {}, 1, d => { delete d.runner.viewport }, { shas: referenceShas }))
for (const [name, mutate] of Object.entries({
  'different viewport width': d => { d.runner.viewport.width = 320 },
  'different viewport height': d => { d.runner.viewport.height = 480 },
  'missing viewport': d => { delete d.runner.viewport },
  'missing width': d => { delete d.runner.viewport.width },
  'zero width': d => { d.runner.viewport.width = 0 },
  'negative height': d => { d.runner.viewport.height = -1 },
  'fractional width': d => { d.runner.viewport.width = 1.5 },
  'string width': d => { d.runner.viewport.width = '1440' },
  'unsafe integer width': d => { d.runner.viewport.width = Number.MAX_SAFE_INTEGER + 1 },
})) {
  test('reject ' + name, t => run(t, mutate, 1, undefined, { shas: referenceShas }))
}
for (const [key, value] of [
  ['run_id', null], ['run_id', ''], ['run_id', 123], ['run_id', '0'],
  ['attempt', null], ['attempt', ''], ['attempt', '0'], ['attempt', 'x'], ['attempt', '1\n'],
]) {
  test('reject shared invalid run identity ' + key + ' ' + JSON.stringify(value), t =>
    run(t, () => {}, 1, undefined, { shas: referenceShas, sharedEnvironment: { [key]: value } }))
}
