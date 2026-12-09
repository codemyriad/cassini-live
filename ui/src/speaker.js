/**
 * Who a transcript message or a history entry is from (nextcloud/spreed#20400).
 *
 * Both carry the speaker's signalling session id, and may carry Talk's actor for
 * that session: `actorType` and `actorId`, together or not at all. The session id
 * names one connection and changes when a participant rejoins the call; the
 * actor stays. So the actor, when sent, is who the speaker is, and the session
 * id only when it is not:
 *
 *   1. `actorType` + `actorId`  → the same for every viewer, survives a rejoin
 *   2. `speakerSessionId`       → this connection only
 *
 * `actorDisplayName` (optional, and allowed without the pair) is the name the
 * speaker had then. It is only a label of last resort (see names.js) and never
 * part of who the speaker is.
 */

const text = (value) => (typeof value === 'string' && value !== '' ? value : null)

export function speakerOf(entry) {
  const sid = text(entry?.speakerSessionId) || ''
  const type = text(entry?.actorType)
  const id = text(entry?.actorId)
  // Half an actor is no actor.
  const actor = type && id ? { type, id } : null
  return {
    sid,
    actor,
    actorDisplayName: text(entry?.actorDisplayName),
    // What lines are grouped by, and names are remembered under.
    key: actor ? `actor:${actor.type}/${actor.id}` : `sid:${sid}`,
  }
}
