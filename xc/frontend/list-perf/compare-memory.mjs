import fs from 'node:fs'
import path from 'node:path'

const root = process.argv[2]
const shas = process.argv.slice(3)
const fullSha = value => typeof value === 'string' && /^[0-9a-f]{40}$/.test(value)
if (!root || (shas.length && (shas.length !== 2 || !shas.every(fullSha) || shas[0] === shas[1]))) {
  throw new Error('Usage: node compare-memory.mjs <UI_PERF_ROOT> [<distinct baseline SHA> <candidate SHA>]')
}
const expected = shas.length ? { baseline: shas[0], candidate: shas[1] } : null

function locate(dir, name) {
  if (!fs.existsSync(dir)) return []
  const found = []
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const file = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      found.push(...locate(file, name))
    } else if (entry.name === name) found.push(file)
  }
  return found
}
function read(side) {
  const files = locate(path.join(root, side, 'long-list'), 'memory-curve.json')
  if (files.length !== 1) throw new Error(side + ': expected exactly one measured memory-curve.json')
  const data = JSON.parse(fs.readFileSync(files[0], 'utf8'))
  if (expected && data.source_sha !== expected[side]) throw new Error(side + ': raw curve SHA differs from requested checkout')
  if (data.evidence_type !== 'measured' || !Array.isArray(data.points) || !data.points.length) {
    throw new Error(side + ': invalid/empty measured curve')
  }
  // Archived baseline runs predate selection sampling. A baseline that includes
  // any selection measurement must supply the entire sequence.
  const hasSelection = side === 'candidate' || data.points.some(p => typeof p?.label === 'string' && p.label.includes('selected-'))
  const required = new Map([['empty', 0]])
  for (const count of [1000, 10000]) {
    required.set('loaded-' + count, count)
    if (hasSelection) required.set('selected-' + count, count)
    required.set('cleared-' + count, 0)
  }
  const optional = new Map([['page-2-1000', 1000], ['page-2-10000', 10000]])
  for (let cycle = 1; cycle <= 30; cycle++) {
    required.set('soak-loaded-' + cycle, 10000)
    if (hasSelection) required.set('soak-selected-' + cycle, 10000)
    required.set('soak-cleared-' + cycle, 0)
  }
  if (data.completed !== true || data.baseline_or_candidate !== side ||
      !fullSha(data.source_sha) ||
      data.point_count !== data.points.length || !Array.isArray(data.page_errors) || data.page_errors.length) {
    throw new Error(side + ': incomplete run, invalid measurement identity, or page errors')
  }
  const labels = new Set()
  const numeric = value => typeof value === 'number' && Number.isFinite(value) && value >= 0
  const integer = value => Number.isSafeInteger(value) && value >= 0
  let previousTime = -1
  let requiredIndex = 0
  const sequence = [...required.keys()]
  for (const point of data.points) {
    if (!point || typeof point.label !== 'string' || labels.has(point.label)) {
      throw new Error(side + ': invalid or duplicate measurement label')
    }
    const count = required.get(point.label) ?? optional.get(point.label)
    const mounted = point.mounted_business_rows
    const selected = point.label.includes('selected-')
    if (count === undefined || point.loaded_records !== count ||
        (hasSelection && point.selected_records !== (selected ? count : 0)) ||
        (selected && !numeric(point.selection_ms)) ||
        !integer(point.at_ms) || point.at_ms < previousTime ||
        !integer(mounted) || !integer(point.total_nodes) || point.total_nodes < mounted ||
        !integer(point.chromium_heap_used_bytes) || point.chromium_heap_used_bytes === 0 ||
        (count === 0 ? mounted !== 0 : mounted === 0 || mounted > count) ||
        (side === 'candidate' && mounted > 100) ||
        (point.label.includes('loaded-') ? !numeric(point.mount_ms) : point.mount_ms !== null)) {
      throw new Error(side + ': invalid measurement point ' + point.label)
    }
    if (required.has(point.label) && point.label !== sequence[requiredIndex++]) {
      throw new Error(side + ': out-of-order required measurement ' + point.label)
    }
    if (optional.has(point.label) && sequence[requiredIndex - 1] !== 'loaded-' + count) {
      throw new Error(side + ': out-of-order page measurement ' + point.label)
    }
    previousTime = point.at_ms
    labels.add(point.label)
  }
  if (requiredIndex !== sequence.length) {
    throw new Error(side + ': incomplete 10k/30-cycle measurement sequence')
  }
  return data
}
const data = { baseline: read('baseline'), candidate: read('candidate') }
function readEnvironment(side) {
  const environment = JSON.parse(fs.readFileSync(path.join(root, side, 'environment.json'), 'utf8'))
  if (environment.source_sha !== expected[side] || environment.node !== data[side].runner?.node ||
      data[side].runner?.browser !== 'chromium' || !/^[0-9a-f]{64}$/.test(environment.lock_sha256)) {
    throw new Error(side + ': environment disagrees with the checkout or raw curve')
  }
  for (const key of ['node', 'chromium', 'platform', 'architecture']) {
    if (typeof environment[key] !== 'string' || !environment[key]) throw new Error(side + ': missing ' + key)
  }
  for (const key of ['run_id', 'attempt']) {
    if (typeof environment[key] !== 'string' || !/^[1-9][0-9]*$/.test(environment[key])) {
      throw new Error(side + ': invalid run identity ' + key)
    }
  }
  const viewport = data[side].runner?.viewport
  if (!['width', 'height'].every(key => Number.isSafeInteger(viewport?.[key]) && viewport[key] > 0)) {
    throw new Error(side + ': invalid or missing viewport')
  }
  return environment
}
let environments
if (expected) {
  environments = { baseline: readEnvironment('baseline'), candidate: readEnvironment('candidate') }
  for (const key of ['node', 'chromium', 'platform', 'architecture', 'run_id', 'attempt']) {
    if (environments.baseline[key] !== environments.candidate[key]) throw new Error('Different ' + key + ' across runs')
  }
  for (const key of ['width', 'height']) {
    if (data.baseline.runner.viewport[key] !== data.candidate.runner.viewport[key]) {
      throw new Error('Different viewport ' + key + ' across runs')
    }
  }
}
const baseline = new Map(data.baseline.points.map(p => [p.label, p]))
const candidate = new Map(data.candidate.points.map(p => [p.label, p]))
const labels = [...baseline.keys()].filter(label => candidate.has(label))
if (!labels.includes('loaded-10000') || !labels.includes('soak-cleared-30')) {
  throw new Error('Both sides must measure 10k rows and all 30 reopen cycles')
}
const metrics = ['mounted_business_rows', 'total_nodes', 'chromium_heap_used_bytes', 'mount_ms']
const pick = (side, label, name) => Number(data[side].points.find(p => p.label === label)?.[name] ?? NaN)
const format = (name, value) => Number.isFinite(value)
  ? name.includes('bytes') ? (value / 1024 / 1024).toFixed(2) + ' MiB'
    : name.includes('_ms') ? value.toFixed(1) + ' ms' : value.toFixed(0)
  : 'n/a'
const compare = (name, label) => {
  const before = pick('baseline', label, name)
  const after = pick('candidate', label, name)
  return {
    label, metric: name, baseline: Number.isFinite(before) ? before : null,
    candidate: Number.isFinite(after) ? after : null,
    change_pct: Number.isFinite(before) && Number.isFinite(after) && before !== 0
      ? Number(((after / before - 1) * 100).toFixed(2)) : null,
  }
}
const rows = labels.filter(l => ['loaded-1000', 'loaded-10000', 'cleared-10000', 'soak-loaded-30', 'soak-cleared-30'].includes(l))
  .flatMap(label => metrics.map(metric => compare(metric, label)))
for (const label of ['selected-1000', 'selected-10000', 'soak-selected-30']) {
  rows.push(compare('selection_ms', label))
}
const output = {
  scope: 'real Vue DataTable with synthetic records in Chromium, 30 short reopen cycles',
  environments,
  baseline_sha: data.baseline.source_sha, candidate_sha: data.candidate.source_sha,
  labels, rows, raw: { baseline: data.baseline.points, candidate: data.candidate.points },
}
fs.writeFileSync(path.join(root, 'long-list-comparison.json'), JSON.stringify(output, null, 2))
const lines = [
  '# XCMAX 长列表基线/候选内存实测对比',
  '',
  '来源：Playwright Chromium + Chrome DevTools Protocol，固定合成数据与同一运行环境。每个堆采样前主动执行 GC。仅代表合成 Vue 组件，**不代表 Electron/Flutter 真机或 8h/72h 验收**。',
  '',
  'Baseline: `' + data.baseline.source_sha + '`',
  'Candidate: `' + data.candidate.source_sha + '`',
  '',
  '| 测量阶段 | 指标 | 基线 | 候选 | 变化 |',
  '|---|---|---:|---:|---:|',
  ...rows.map(r => '| ' + r.label + ' | ' + r.metric + ' | ' + format(r.metric, r.baseline) + ' | ' +
    format(r.metric, r.candidate) + ' | ' + (r.change_pct === null ? 'n/a' : r.change_pct + '%') + ' |'),
  '',
  '原始数据：`long-list-comparison.json`。如样本外使用量增长，不能仅凭本测试宣称不存在内存泄漏。',
]
fs.writeFileSync(path.join(root, 'long-list-comparison.md'), lines.join('\n') + '\n')
const values = labels.flatMap(label => ['baseline', 'candidate'].map(side =>
  pick(side, label, 'chromium_heap_used_bytes') / 1024 / 1024)).filter(Number.isFinite)
const max = Math.max(1, ...values) * 1.15
const width = 1080, height = 480, left = 72, top = 45, right = 40, bottom = 85
const x = index => left + index * (width - left - right) / Math.max(1, labels.length - 1)
const y = value => height - bottom - value / max * (height - top - bottom)
const series = [['baseline', '#64748b'], ['candidate', '#2563eb']]
const polylines = series.map(([side, color]) =>
  '<polyline fill="none" stroke="' + color + '" stroke-width="3" points="' +
  labels.map((label, i) => {
    const mb = pick(side, label, 'chromium_heap_used_bytes') / 1024 / 1024
    return Number.isFinite(mb) ? x(i).toFixed(1) + ',' + y(mb).toFixed(1) : ''
  }).filter(Boolean).join(' ') + '"/>').join('\n')
const grid = Array.from({ length: 5 }, (_, i) => {
  const value = max * i / 4
  return '<line x1="' + left + '" x2="' + (width - right) + '" y1="' + y(value) + '" y2="' + y(value) +
    '" stroke="#e2e8f0"/><text x="' + (left - 8) + '" y="' + (y(value) + 4) +
    '" text-anchor="end" font-size="12">' + value.toFixed(1) + '</text>'
}).join('')
const marks = labels.map((label, i) => i % Math.max(1, Math.ceil(labels.length / 9)) === 0
  ? '<text x="' + x(i) + '" y="' + (height - bottom + 18) + '" transform="rotate(30 ' + x(i) + ' ' +
     (height - bottom + 18) + ')" font-size="10">' + label + '</text>' : '').join('')
const svg = '<svg xmlns="http://www.w3.org/2000/svg" width="' + width + '" height="' + height + '" viewBox="0 0 ' + width + ' ' + height + '">' +
  '<rect width="100%" height="100%" fill="#fff"/><text x="72" y="25" font-size="20" font-weight="bold">XCMAX Chromium GC 后堆内存曲线 (MiB)</text>' +
  grid + polylines + marks + '<text x="790" y="34" font-size="13" fill="#64748b">基线</text>' +
  '<text x="870" y="34" font-size="13" fill="#2563eb">候选</text>' +
  '<text x="72" y="460" font-size="12" fill="#64748b">30 轮短程循环，仅供同机合成回归；不代表 8h 设备稳定性</text></svg>'
fs.writeFileSync(path.join(root, 'long-list-memory-curve.svg'), svg)
process.stdout.write('Measured long-list comparison saved: ' + rows.length + ' metric rows / ' + labels.length + ' aligned samples\n')
