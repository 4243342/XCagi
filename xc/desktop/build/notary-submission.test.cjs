const { test } = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const os = require('node:os')
const path = require('node:path')
const { submissionId, submitOnce } = require('./notary-submission.cjs')
const id = '6314614c-2fbf-4739-a7a0-cce9de464044'
const other = '7314614c-2fbf-4739-a7a0-cce9de464044'
const url = (value) => `https://appstoreconnect.apple.com/notary/v2/submissions/${value}?`
const credentials = { key: '/private/key.p8', keyId: 'key-id', issuer: 'issuer' }
function fixture(t) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'notary-state-test-'))
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }))
  const file = path.join(dir, 'state.json')
  let submissions = 0
  return { file, count: () => submissions, options: {
    appPath: '/private/stage/XCAGI.app', sourceSha: 'a'.repeat(40), version: '1.0.1.3',
    stateFile: file, credentials,
    submit: async () => { submissions++; throw new Error(`NSURLErrorDomain Code=-1001 ${url(id)}`) },
  } }
}
test('only one unambiguous Apple submission URL is accepted', () => {
  assert.equal(submissionId(`${url(id)} ${url(id)}`), id)
  assert.equal(submissionId(`${url(id)} ${url(other)}`), null)
  assert.equal(submissionId(id), null)
  assert.equal(submissionId(`https://untrusted.example/${id}`), null)
})
test('timeout polls the original ID, staples and validates without another upload', async (t) => {
  const f = fixture(t); const calls = []
  await submitOnce({ ...f.options, run: async (args) => {
    calls.push(args)
    return { stdout: JSON.stringify({ id, status: 'Accepted' }) }
  } })
  assert.equal(f.count(), 1)
  assert.deepEqual(calls.map((args) => args.slice(0, 3)), [
    ['notarytool', 'wait', id], ['stapler', 'staple', '-v'], ['stapler', 'validate', '-v'],
  ])
  const raw = fs.readFileSync(f.file, 'utf8')
  assert.equal(JSON.parse(raw).status, 'accepted-and-stapled')
  assert.equal(fs.statSync(f.file).mode & 0o777, 0o600)
  assert.equal(raw.includes('/private'), false)
  assert.equal(raw.includes('key-id'), false)
})
for (const scenario of ['wrong-id', 'invalid-json', 'rejected', 'authentication', 'timeout', 'unknown-status', 'staple-failure']) {
  test(`${scenario} cannot approve or resubmit the app`, async (t) => {
    const f = fixture(t); let calls = 0
    await assert.rejects(submitOnce({ ...f.options, run: async (args) => {
      calls++
      if (scenario === 'authentication') throw new Error('401 unauthorized')
      if (scenario === 'timeout') throw new Error('NSURLErrorDomain Code=-1001')
      if (scenario === 'staple-failure' && args[0] === 'stapler') throw new Error('network unavailable')
      if (scenario === 'invalid-json') return { stdout: '{' }
      return { stdout: JSON.stringify({ id: scenario === 'wrong-id' ? other : id,
        status: scenario === 'rejected' ? 'Invalid' : scenario === 'unknown-status' ? 'Unknown' : 'Accepted' }) }
    } }))
    assert.equal(f.count(), 1)
    assert.equal(calls, scenario === 'timeout' ? 3 : scenario === 'staple-failure' ? 2 : 1)
    assert.notEqual(JSON.parse(fs.readFileSync(f.file)).status, 'accepted-and-stapled')
    await assert.rejects(submitOnce(f.options), /existing receipt/)
    assert.equal(f.count(), 1)
  })
}
for (const message of ['upload connection reset', `${url(id)} ${url(other)}`]) {
  test('unknown or ambiguous submission is preserved without polling', async (t) => {
    const f = fixture(t); let calls = 0
    await assert.rejects(submitOnce({ ...f.options, submit: async () => { throw new Error(message) },
      run: async () => { calls++ } }), /outcome unknown/)
    assert.equal(calls, 0)
    assert.equal(JSON.parse(fs.readFileSync(f.file)).status, 'unknown')
  })
}
test('normal SDK success is called once and records its completed result', async (t) => {
  const f = fixture(t); let calls = 0
  await submitOnce({ ...f.options, submit: async () => { calls++ }, run: async () => assert.fail('unexpected poll') })
  assert.equal(calls, 1)
  assert.equal(JSON.parse(fs.readFileSync(f.file)).status, 'accepted-and-stapled')
})
test('failure to persist intent prevents the SDK upload', async (t) => {
  const f = fixture(t)
  fs.writeFileSync(path.join(path.dirname(f.file), 'blocked'), 'file')
  await assert.rejects(submitOnce({ ...f.options, stateFile: path.join(path.dirname(f.file), 'blocked', 'state') }))
  assert.equal(f.count(), 0)
})

const sdkFailure = (value, diagnostics = '') => {
  const raw = typeof value === 'string' ? value : JSON.stringify(value)
  return 'Failed to notarize via notarytool\n\n' + raw +
    (diagnostics ? '\n\nDiagnostics from notarytool log: ' + diagnostics : '')
}

test('the pinned SDK primary JSON result can supply the only original ID', async (t) => {
  const f = fixture(t)
  const calls = []
  let uploads = 0
  await submitOnce({ ...f.options,
    submit: async () => {
      uploads++
      throw new Error(sdkFailure({ id: id.toUpperCase(), status: 'In Progress' }, 'private diagnostic'))
    },
    run: async (args) => {
      calls.push(args.slice(0, 3))
      if (args[0] === 'notarytool') {
        const state = JSON.parse(fs.readFileSync(f.file))
        assert.equal(state.status, 'pending')
        assert.equal(state.submission_id, id)
        return { stdout: JSON.stringify({ id, status: 'Accepted' }) }
      }
    },
  })
  assert.equal(uploads, 1)
  assert.deepEqual(calls, [['notarytool', 'wait', id], ['stapler', 'staple', '-v'], ['stapler', 'validate', '-v']])
  assert.equal(fs.readFileSync(f.file, 'utf8').includes('private diagnostic'), false)
})

test('a rejected SDK result preserves the original identity without polling or reupload', async (t) => {
  const f = fixture(t)
  let uploads = 0
  const options = { ...f.options,
    submit: async () => {
      uploads++
      throw new Error(sdkFailure({ id, status: 'Invalid' }, 'private diagnostic'))
    },
    run: async () => assert.fail('must not wait or staple'),
  }
  await assert.rejects(submitOnce(options), /original submission rejected/)
  const state = JSON.parse(fs.readFileSync(f.file))
  assert.equal(state.status, 'rejected')
  assert.equal(state.submission_id, id)
  await assert.rejects(submitOnce(options), /existing receipt/)
  assert.equal(uploads, 1)
})

test('a primary ID cannot be inferred from unrelated, duplicate or conflicting diagnostics', () => {
  for (const message of [
    JSON.stringify({ id, status: 'Accepted' }),
    sdkFailure({ id: 'bad', status: 'Accepted' }),
    sdkFailure({ status: 'Invalid' }, url(id)),
    sdkFailure({ id, status: 'In Progress' }, url(other)),
    sdkFailure(`{"id":"${other}","id":"${id}","status":"In Progress"}`),
    sdkFailure({ nested: { id }, status: 'Accepted' }),
    sdkFailure({ id, status: 'unknown' }),
    sdkFailure({ id, status: 'In Progress' }, JSON.stringify({ jobId: other })),
  ]) assert.equal(submissionId(message), null)
})

for (const [message, reason] of [
  ['abortedUpload private-value', 'upload_interrupted'],
  ['deadlineExceeded private-value', 'deadline_exceeded'],
  ['Failed to staple your application with code: 1 private-value', 'staple_unconfirmed'],
  ['private-value', 'unclassified'],
]) {
  test(`unresolved ${reason} preserves only a bounded reason`, async (t) => {
    const f = fixture(t)
    let calls = 0
    await assert.rejects(submitOnce({ ...f.options,
      submit: async () => { calls++; throw new Error(message) },
      run: async () => assert.fail('cannot query without an original ID'),
    }), /outcome unknown/)
    const text = fs.readFileSync(f.file, 'utf8')
    assert.equal(calls, 1)
    assert.equal(JSON.parse(text).failure_kind, reason)
    assert.equal(JSON.parse(text).submission_id, null)
    assert.equal(text.includes('private-value'), false)
  })
}
