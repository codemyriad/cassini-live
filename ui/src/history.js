/**
 * Polls the history of a call's captions (D-830): `{ entries: [{ seq, type, … },
 * …], head }`, the timeline newer than `since`, oldest first (finals from every
 * speaker, plus participant joins).
 *
 * Talk is to serve this, at GET /ocs/v2.php/apps/spreed/api/v1/live-transcription/
 * {token}/history?since= (nextcloud/spreed#20400). Until it does, the request goes
 * to the ExApp's stand-in for that route, which makes Talk's checks and passes on
 * what Talk passes on, the same body without the OCS envelope: see
 * cassini_live/mock_talk_proxy.py. Same-origin through the AppAPI proxy, so it
 * passes the Talk page's `connect-src 'self'`.
 *
 * Tolerant by design: any error (not in the call, app absent, network) yields
 * an empty delta so the panel keeps whatever it already has.
 */

import { proxyUrl } from './app-id.js'

function historyUrl(appId, token, since) {
  const route = `mock_talk_proxy/live-transcription/${encodeURIComponent(token)}/history`
  return proxyUrl(appId, route) + `?since=${since | 0}`
}

export async function fetchHistory(appId, token, since = 0) {
  if (!token) return { entries: [], head: 0 }
  try {
    const res = await fetch(historyUrl(appId, token, since), {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    })
    if (!res.ok) return { entries: [], head: 0 }
    const body = await res.json()
    return {
      entries: Array.isArray(body?.entries) ? body.entries : [],
      head: typeof body?.head === 'number' ? body.head : 0,
    }
  } catch {
    return { entries: [], head: 0 }
  }
}
