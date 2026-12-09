import { test } from 'node:test'
import assert from 'node:assert/strict'
import { createStore } from '../../src/store.js'

const final = (seq, sid, message, t = seq) => ({ seq, type: 'final', speakerSessionId: sid, message, langId: 'en', t })
const join = (seq, sid, t = seq) => ({ seq, type: 'join', speakerSessionId: sid, t })
const as = (entry, actorId, actorType = 'users') => ({ ...entry, actorType, actorId })
const texts = (store) => store.items.filter((i) => i.kind === 'block').flatMap((b) => b.lines.map((l) => l.text))

test('a contiguous live feed renders in order and advances the confirmed seq', () => {
  const store = createStore()
  store.applyLiveFinal(final(1, 'a', 'one'))
  store.applyLiveFinal(final(2, 'a', 'two'))
  assert.deepEqual(texts(store), ['one', 'two'])
  assert.equal(store.confirmedSeq, 2)
})

test('an out-of-order live final is held until the gap is filled, then flushes in order', () => {
  const store = createStore()
  store.applyLiveFinal(final(1, 'a', 'one'))
  store.applyLiveFinal(final(3, 'a', 'three')) // seq 2 missing → held
  assert.deepEqual(texts(store), ['one'])
  assert.equal(store.confirmedSeq, 1)
  // the poll fills the gap; the held entry then renders, in order
  store.applyPoll([final(2, 'a', 'two'), final(3, 'a', 'three')])
  assert.deepEqual(texts(store), ['one', 'two', 'three'])
  assert.equal(store.confirmedSeq, 3)
})

test('the live feed and the poll never double-count a shared seq', () => {
  const store = createStore()
  store.applyLiveFinal(final(1, 'a', 'one'))
  store.applyLiveFinal(final(2, 'a', 'two'))
  // the poll re-sends 1..2 and adds 3; only 3 is new
  store.applyPoll([final(1, 'a', 'one'), final(2, 'a', 'two'), final(3, 'a', 'three')])
  assert.deepEqual(texts(store), ['one', 'two', 'three'])
})

test('joins (poll-only) interleave with finals by seq', () => {
  const store = createStore()
  store.applyPoll([join(1, 's-al'), final(2, 's-al', 'hello'), join(3, 's-bob')])
  assert.deepEqual(
    store.items.map((i) => [i.kind, i.sid]),
    [
      ['join', 's-al'],
      ['block', 's-al'],
      ['join', 's-bob'],
    ],
  )
})

test('poll steps over entries the server has evicted (gap that will never fill)', () => {
  const store = createStore()
  store.applyLiveFinal(final(10, 'a', 'later')) // held: huge gap
  assert.deepEqual(texts(store), [])
  // the server's oldest available is 8 — 1..7 are gone; accept the gap
  store.applyPoll([final(8, 'a', 'eight'), final(9, 'a', 'nine'), final(10, 'a', 'later')])
  assert.deepEqual(texts(store), ['eight', 'nine', 'later'])
  assert.equal(store.confirmedSeq, 10)
})

test('entries without a seq are ignored on the timeline', () => {
  const store = createStore()
  store.applyLiveFinal({ type: 'final', speakerSessionId: 'a', message: 'no seq' })
  assert.deepEqual(texts(store), [])
})

test('consecutive same-speaker finals group into one block; a change opens a new one', () => {
  const store = createStore()
  store.applyPoll([final(1, 'a', 'hi'), final(2, 'a', 'again'), final(3, 'b', 'yo')])
  assert.deepEqual(
    store.items.map((i) => [i.sid, i.lines.map((l) => l.text)]),
    [
      ['a', ['hi', 'again']],
      ['b', ['yo']],
    ],
  )
})

test('partials are transient and a final clears the speaker partial', () => {
  const store = createStore()
  store.setPartial('a', 'typing some')
  assert.deepEqual(
    store.activePartials.map((p) => [p.sid, p.text, p.lang]),
    [['a', 'typing some', null]],
  )
  store.applyLiveFinal(final(1, 'a', 'typing some done'))
  assert.equal(store.partialFor('a'), null)
  assert.deepEqual(texts(store), ['typing some done'])
})

test('reset clears items, seq, pending and partials and emits a reset', () => {
  const store = createStore()
  const seen = []
  store.subscribe((c) => seen.push(c.type))
  store.applyLiveFinal(final(3, 'a', 'held'))
  store.applyPoll([join(1, 'a', 'A'), final(2, 'a', 'hi')])
  store.setPartial('a', 'typing')
  store.reset()
  assert.equal(store.items.length, 0)
  assert.equal(store.confirmedSeq, 0)
  assert.equal(store.activePartials.length, 0)
  assert.equal(seen.at(-1), 'reset')
  // usable again, seq restarts, no stale pending leaks through
  store.applyLiveFinal(final(1, 'b', 'fresh'))
  assert.deepEqual(texts(store), ['fresh'])
})

test('timestamps come from the entries', () => {
  const store = createStore()
  store.applyPoll([final(1, 'a', 'x', 1700)])
  assert.equal(store.items[0].lines[0].at, 1700)
  assert.equal(store.items[0].startedAt, 1700)
})


test('poll eviction releases an already pending first retained final and its successors', () => {
  const store = createStore()
  store.applyLiveFinal(final(3, 'a', 'three'))
  store.applyLiveFinal(final(4, 'a', 'four'))
  store.applyPoll([final(3, 'a', 'three')])
  assert.deepEqual(texts(store), ['three', 'four'])
  assert.equal(store.confirmedSeq, 4)
  store.applyPoll([final(3, 'a', 'three'), final(4, 'a', 'four')])
  assert.deepEqual(texts(store), ['three', 'four'])
})

test('a speaker is their actor: lines across a rejoin under a new session stay one block', () => {
  const store = createStore()
  store.applyPoll([
    as(final(1, 's-al-1', 'before'), 'alice'),
    as(join(2, 's-al-2'), 'alice'),
    as(final(3, 's-al-2', 'after'), 'alice'),
    as(final(4, 's-al-2', 'again'), 'alice'),
    as(final(5, 's-bob', 'hi'), 'bob'),
  ])
  const blocks = store.items.filter((i) => i.kind === 'block')
  assert.deepEqual(
    blocks.map((b) => [b.key, b.sid, b.lines.map((l) => l.text)]),
    [
      ['actor:users/alice', 's-al-1', ['before']],
      // the latest session is kept for naming
      ['actor:users/alice', 's-al-2', ['after', 'again']],
      ['actor:users/bob', 's-bob', ['hi']],
    ],
  )
  assert.deepEqual(store.items[1].actor, { type: 'users', id: 'alice' })
})

test('consecutive lines of one actor from two sessions share a block', () => {
  const store = createStore()
  store.applyPoll([as(final(1, 'phone', 'one'), 'alice'), as(final(2, 'laptop', 'two'), 'alice')])
  assert.deepEqual(store.items.map((i) => [i.sid, i.lines.length]), [['laptop', 2]])
})

test('the same id under another actor type is another speaker', () => {
  const store = createStore()
  store.applyPoll([as(final(1, 'a', 'one'), 'x', 'users'), as(final(2, 'b', 'two'), 'x', 'guests')])
  assert.equal(store.items.length, 2)
})

test('half an actor is no actor: the session id is the speaker', () => {
  const store = createStore()
  store.applyPoll([
    { ...final(1, 'a', 'one'), actorType: 'users' },
    { ...final(2, 'a', 'two'), actorId: 'alice' },
    { ...final(3, 'b', 'three'), actorType: 'users', actorId: '' },
  ])
  assert.deepEqual(store.items.map((i) => [i.key, i.actor]), [['sid:a', null], ['sid:b', null]])
})

test('actorDisplayName is kept as a label and is not who the speaker is', () => {
  const store = createStore()
  store.applyPoll([
    { ...final(1, 'a', 'one'), actorDisplayName: 'Ana' },
    { ...final(2, 'a', 'two'), actorDisplayName: 'Ana F.' },
  ])
  assert.equal(store.items.length, 1)
  assert.equal(store.items[0].actorDisplayName, 'Ana F.')
})

test('a partial carries the actor of its message', () => {
  const store = createStore()
  store.setPartial('s-al', 'typing', 'en', { actorType: 'users', actorId: 'alice' })
  store.setPartial('s-bob', 'also', 'en')
  assert.deepEqual(
    store.activePartials.map((p) => [p.sid, p.key, p.text]),
    [
      ['s-al', 'actor:users/alice', 'typing'],
      ['s-bob', 'sid:s-bob', 'also'],
    ],
  )
})
