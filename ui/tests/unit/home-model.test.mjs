import assert from 'node:assert/strict'
import { test } from 'node:test'
import { viewModel } from '../../src/home/model.js'

const ready = {
  enabled: true, signallingConfigured: true, model: 'Whistle', activeRooms: 0, version: '0.11.0',
  resourceSafety: { state: 'ready', phase: 'ready', reason: '' },
}
const fresh = {
  enabled: false, signallingConfigured: false, model: 'Whistle', activeRooms: 0,
  resourceSafety: { state: 'blocked', phase: 'configuration', reason: 'Enter the Talk HPB internal secret', adminActionRequired: true },
}
const host = { cpuQuota: 4, memoryLimitBytes: 2 * 1024 ** 3 }
const talkOk = { secretConfigured: true, check: { state: 'passed', message: 'ok' } }

test('ready: green pill, no setup list, admin facts only for administrators', () => {
  const user = viewModel({ status: ready, admin: null })
  assert.deepEqual(user.pill, { kind: 'ready', text: 'Captions ready' })
  assert.equal(user.setup, null)
  assert.equal(user.facts, null)
  const admin = viewModel({ status: { ...ready, activeRooms: 2 }, admin: { talk: talkOk, panel: { host } } })
  assert.equal(admin.setup, null)
  assert.deepEqual(admin.facts, { engine: 'Whistle', talk: { text: 'Connected', tone: 'good' }, calls: '2 calls' })
})

test('right after install an administrator sees both tasks open and the engine waiting', () => {
  const model = viewModel({ status: fresh, admin: { talk: { secretConfigured: false, check: null }, panel: { host: {} } } })
  assert.equal(model.pill.text, 'Setup needed')
  assert.deepEqual(model.setup.map((s) => [s.id, s.done]), [['talk', false], ['limits', false], ['engine', false]])
  assert.equal(model.setup[2].state, 'Waiting')
  // The facts and links take the setup list's place once captions are ready.
  assert.equal(model.facts, null)
})

test('a failed check and a refused container are named in their steps', () => {
  const failed = viewModel({
    status: fresh,
    admin: { talk: { secretConfigured: true, check: { state: 'failed', message: 'The HPB refused the internal secret' } }, panel: { host } },
  })
  assert.equal(failed.setup[0].done, false)
  assert.match(failed.setup[0].detail, /did not pass: The HPB refused the internal secret\./)
  const refused = viewModel({
    status: { ...fresh, enabled: true, signallingConfigured: true,
      resourceSafety: { state: 'blocked', phase: 'configuration', reason: 'Set finite cgroup v2 CPU, memory and PID limits' } },
    admin: { talk: talkOk, panel: { host } },
  })
  assert.deepEqual(refused.setup.map((s) => s.done), [true, false, false])
  assert.equal(refused.setup[1].detail, 'Set finite cgroup v2 CPU, memory and PID limits.')
})

test('with both steps done the engine step says it is loading', () => {
  const model = viewModel({
    status: { ...fresh, enabled: true, signallingConfigured: true, resourceSafety: { state: 'recovering', phase: 'loading', reason: '' } },
    admin: { talk: talkOk, panel: { host } },
  })
  assert.equal(model.pill.text, 'Starting')
  assert.equal(model.setup[2].state, 'Loading')
})

test('other people are told to ask an administrator, or that captions are starting', () => {
  const blocked = viewModel({ status: fresh, admin: null })
  assert.equal(blocked.pill.text, 'Not set up yet')
  assert.match(blocked.userNote, /An administrator needs to finish setting up/)
  const starting = viewModel({ status: { ...fresh, resourceSafety: { state: 'recovering', phase: 'loading' } }, admin: null })
  assert.equal(starting.pill.text, 'Starting')
})

test('no answer from the app is said plainly', () => {
  const model = viewModel({ status: null, admin: null })
  assert.equal(model.pill.kind, 'off')
  assert.match(model.userNote, /isn't responding/)
})

test('without container limits the card reads like a configured install', () => {
  // D-930: limits are advice, so a bare install shows the same pill and engine state.
  const admin = (resourceSafety) => viewModel({
    status: { ...fresh, enabled: true, signallingConfigured: true, resourceSafety },
    admin: { talk: talkOk, panel: { host: {} } },
  })
  const loading = admin({ state: 'recovering', phase: 'loading', reason: '' })
  assert.equal(loading.pill.text, 'Starting')
  assert.equal(loading.setup[1].done, false)
  assert.equal(loading.setup[2].state, 'Loading')
  const oom = admin({ state: 'recovering', phase: 'backoff', reason: 'The caption memory limit was exceeded' })
  assert.equal(oom.pill.text, 'Starting')
  assert.equal(oom.setup[2].detail, 'The caption memory limit was exceeded.')
  // A configuration refusal still blocks and names itself.
  const refused = admin({ state: 'blocked', phase: 'configuration', reason: 'Whistle needs 3 CPUs' })
  assert.equal(refused.pill.text, 'Setup needed')
  assert.equal(refused.setup[1].detail, 'Whistle needs 3 CPUs.')
})

test('a CPU refusal sends the administrator to settings for the fix', () => {
  const reason = 'Whistle needs 3 CPUs: 2 for the engine and 1 for Cassini Live itself'
  const status = { ...fresh, enabled: true, signallingConfigured: true,
    resourceSafety: { state: 'blocked', phase: 'configuration', reason, adminActionRequired: true } }
  const engines = [{ id: 'whistle', active: true, reasons: [{ code: 'cpu_quota', message: `${reason}.` }] }]
  const model = viewModel({ status, admin: { talk: talkOk, panel: { host: {}, engines } } })
  assert.equal(model.pill.text, 'Setup needed')
  assert.equal(model.setup[1].title, 'Set container limits')
  assert.equal(model.setup[1].action, 'settings')
  assert.equal(model.setup[1].detail, `${reason}.`)
  // Any other configuration refusal keeps the install guide.
  const memory = viewModel({ status, admin: { talk: talkOk, panel: { host: {}, engines: [{ id: 'whistle', active: true, reasons: [] }] } } })
  assert.equal(memory.setup[1].action, 'limits-docs')
})
