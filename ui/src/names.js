/**
 * Speaker name resolution: a caption's speaker → display name.
 *
 * Who the speaker is comes with the caption (speaker.js): Talk's actor when the
 * provider sent one, else only the signalling session id. The name is looked up
 * here, in the order of nextcloud/spreed#20400:
 *
 *  1. what this Talk page knows now, for the actor or for the session:
 *     a. own speaker → the logged-in user's display name, marked `you`
 *     b. actor of type `users` → the signalling roster entry with that user id,
 *        whatever its session (so a name survives a rejoin)
 *     c. the session id → roster `connection.joinedUsers` ({sessionid: {userid,
 *        user:{displayname}}}, present for everyone in the call), SimpleWebRTC
 *        peers `.nick`, 'nick' events, the participant card in the DOM
 *  2. the last name step 1 found for this speaker, kept so a name does not
 *     vanish when the speaker leaves
 *  3. `actorDisplayName`, the name the provider sent with the caption
 *  4. a generic label: "Guest" for a guest actor, the user id for a user, a
 *     shortened session id when there is no actor
 *
 * Only step 1 and 2 count as `resolved`; the panel asks again for the others.
 *
 * Session ids need care: Talk's 'transcript' event re-emits the speaker id as a
 * SHORTER form than the session ids that peers, participant cards and the
 * signalling roster are keyed by: measured on Talk 25 + the standalone HPB, the
 * event id is a ~30-char prefix of the full ~43-char session id (`…A5` boundary
 * + a per-connection suffix). So session ids are matched prefix-aware.
 *
 * Everything is feature-detected; the worst case is a generic label.
 */

export function createNames({ tap }) {
  const known = new Map() // full-or-prefix sid -> name, filled from 'nick' events
  let nickWebrtc = null
  const nickHandler = (data) => {
    if (data && typeof data.id === 'string' && typeof data.name === 'string' && data.name) {
      known.set(data.id, data.name)
    }
  }

  function ensureNickListener() {
    const webrtc = tap.webrtc
    if (!webrtc || webrtc === nickWebrtc || typeof webrtc.on !== 'function') return
    if (nickWebrtc && typeof nickWebrtc.off === 'function') nickWebrtc.off('nick', nickHandler)
    nickWebrtc = webrtc
    webrtc.on('nick', nickHandler)
  }

  // The event id and the "real" session id may differ by a suffix (see header),
  // so treat either being a prefix of the other as a match. Guard against a
  // too-short id matching everything.
  function sidMatch(candidate, sid) {
    if (!candidate || !sid) return false
    if (candidate === sid) return true
    const min = Math.min(candidate.length, sid.length)
    if (min < 8) return false
    return candidate.startsWith(sid) || sid.startsWith(candidate)
  }

  function currentUser() {
    try {
      return window.OC?.getCurrentUser?.() || null
    } catch {
      return null
    }
  }

  function roster() {
    try {
      const users = tap.webrtc?.connection?.joinedUsers
      return users && typeof users === 'object' ? users : null
    } catch {
      return null
    }
  }

  // Returns { displayName, userId } for the roster entry whose session id
  // matches, or null.
  function fromRoster(sid) {
    const users = roster()
    if (!users) return null
    for (const key of Object.keys(users)) {
      if (!sidMatch(key, sid)) continue
      const entry = users[key] || {}
      const displayName = entry.user?.displayname || entry.user?.displayName || null
      return { displayName, userId: entry.userid || entry.userId || null }
    }
    return null
  }

  function fromPeers(sid) {
    try {
      const peers = tap.webrtc?.webrtc?.peers
      if (!Array.isArray(peers)) return null
      const peer = peers.find((p) => p && sidMatch(p.id, sid) && typeof p.nick === 'string' && p.nick)
      return peer ? peer.nick : null
    } catch {
      return null
    }
  }

  function fromNickEvents(sid) {
    for (const [id, name] of known) {
      if (sidMatch(id, sid)) return name
    }
    return null
  }

  function fromDom(sid) {
    try {
      // The card id carries the FULL session id, so an exact lookup misses the
      // shorter event id; scan and prefix-match instead.
      for (const card of document.querySelectorAll('.video-container[id]')) {
        const m = card.id.match(/^(?:placeholder-)?container_(.+)_video_incoming$/)
        if (!m || !sidMatch(m[1], sid)) continue
        const label = card.querySelector(
          '.video-container__user-name, .video-container__name, .displayname',
        )
        const text = label && label.textContent ? label.textContent.trim() : ''
        if (text) return text
      }
    } catch {
      /* fall through */
    }
    return null
  }

  function shortSid(sid) {
    return sid.length > 12 ? `${sid.slice(0, 6)}…${sid.slice(-4)}` : sid
  }

  // The current name of a Nextcloud user from any of their sessions in the roster.
  function fromRosterByUser(userId) {
    const users = roster()
    if (!users) return null
    for (const entry of Object.values(users)) {
      if (!entry || (entry.userid || entry.userId) !== userId) continue
      const displayName = entry.user?.displayname || entry.user?.displayName || null
      if (displayName) return displayName
    }
    return null
  }

  function isOwnSession(sid) {
    if (!sid) return false
    const ownSid = tap.ownSessionId()
    if (ownSid && sidMatch(ownSid, sid)) return true
    // Fall back to the roster: the entry matching sid is ours if its userid is
    // the logged-in user's. Covers builds where the own session id reported to
    // us differs from the caption's speaker id.
    const user = currentUser()
    const rosterHit = fromRoster(sid)
    if (user && rosterHit && rosterHit.userId && rosterHit.userId === user.uid) return true
    return false
  }

  function isOwn({ sid, actor }) {
    // A user actor is ours or not by its id alone, also for lines from before a
    // reload. Other actors (guests) can only be told by the session.
    if (actor && actor.type === 'users') return actor.id === currentUser()?.uid
    return isOwnSession(sid)
  }

  const remembered = new Map() // speaker key -> the last name Talk's data gave

  function genericName({ sid, actor }) {
    if (actor) return actor.type === 'guests' || actor.type === 'emails' ? 'Guest' : actor.id
    return fromRoster(sid)?.userId || shortSid(sid)
  }

  /**
   * @param {{ sid: string, actor: {type: string, id: string}|null, actorDisplayName: string|null, key: string }} speaker
   * @returns {{ name: string, own: boolean, resolved: boolean }}
   */
  function resolve(speaker) {
    ensureNickListener()
    const { sid, actor, key } = speaker
    const own = isOwn(speaker)

    const current =
      (own && currentUser()?.displayName) ||
      (actor && actor.type === 'users' && fromRosterByUser(actor.id)) ||
      (sid && (fromRoster(sid)?.displayName || fromPeers(sid) || fromNickEvents(sid) || fromDom(sid))) ||
      null
    if (current) {
      remembered.set(key, current)
      return { name: current, own, resolved: true }
    }
    if (remembered.has(key)) return { name: remembered.get(key), own, resolved: true }
    const name = speaker.actorDisplayName || (own ? 'You' : genericName(speaker))
    return { name, own, resolved: false }
  }

  function destroy() {
    if (nickWebrtc && typeof nickWebrtc.off === 'function') nickWebrtc.off('nick', nickHandler)
    nickWebrtc = null
    known.clear()
    remembered.clear()
  }

  return { resolve, destroy }
}
