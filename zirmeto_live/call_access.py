"""Whether a Nextcloud user may turn captions on or off for a Talk session.

Talk authorizes its caption button itself and then calls the provider's
/api/v1/call/transcribe server to server, which trusts it. Talk calls only the app id
live_transcription, so for this app the routes in mock_talk_proxy stand in for Talk: the
transcript panel calls them through the AppAPI proxy (USER). AppAPI only tells us who the
caller is; these are the checks Talk would otherwise have made, asked of Talk as that user:

- the caller is a participant of the room and past its lobby: Talk returns a room's
  participants only then;
- the session is the caller's own: otherwise any member could stop someone else's
  captions or push captions to their session;
- to turn captions on, the caller is in the call.

Answers are not cached: a toggle is rare, and whether a session is in the call changes.

Reading the history of a call's captions has Talk's checks for its own history route
(CallReaders): a participant past the lobby, in a call that is on, of a conversation that
is not classified. The panel polls that route, so those answers are kept for a short time.
"""

import re
import time
from collections.abc import Callable

from .nc_client import nc_client

# Talk room tokens are short alphanumerics; anything else never reaches the OCS path.
ROOM_TOKEN = re.compile(r"[A-Za-z0-9]{1,64}")


class CallSessions:
    def __init__(self, nc_factory: Callable):
        self.nc_factory = nc_factory

    async def may_toggle(self, username: str, room_token: str, session_id: str, enable: bool):
        """True if `session_id` is `username`'s own session in `room_token` (and, to
        enable, in its call). Any failure to ask Talk is a refusal."""
        if not username or not session_id or not ROOM_TOKEN.fullmatch(room_token or ""):
            return False
        try:
            async with nc_client(self.nc_factory) as nc:
                await nc.set_user(username)
                participants = await nc.ocs(
                    "GET", f"/ocs/v2.php/apps/spreed/api/v4/room/{room_token}/participants"
                )
        except Exception:
            return False
        for participant in participants if isinstance(participants, list) else []:
            if not isinstance(participant, dict):
                continue
            if participant.get("actorType") != "users" or participant.get("actorId") != username:
                continue
            if session_id not in (participant.get("sessionIds") or []):
                continue
            # Talk reports inCall per attendee (the union of its sessions' call flags).
            return not enable or bool(participant.get("inCall"))
        return False


# Talk's RoomAttributes::CLASSIFIED, in the `attributes` of a room.
CLASSIFIED = 4


class CallReaders:
    """Talk's checks for reading the history of a call's captions
    (LiveTranscriptionController::getHistory), asked of Talk as the caller.

    The panel polls, and one answer costs Talk two requests, so an answer is kept per
    (user, room): a yes for `ttl` seconds, as RoomMembership keeps its own, and a no for
    `refused_ttl`, short because a call that has just been joined is refused at first."""

    def __init__(self, nc_factory: Callable, ttl=30.0, refused_ttl=5.0, clock=time.monotonic):
        self.nc_factory, self.clock = nc_factory, clock
        self.ttl, self.refused_ttl = ttl, refused_ttl
        self._answers: dict[tuple[str, str], tuple[float, str | None]] = {}

    async def refusal(self, username: str, room_token: str) -> str | None:
        """None if `username` may read the history of the call in `room_token`. Otherwise
        why not: "participant" (not one, or held in the lobby), or Talk's own error for
        the route, "classified" or "in-call". Any failure to ask Talk is a refusal."""
        if not username or not ROOM_TOKEN.fullmatch(room_token or ""):
            return "participant"
        now = self.clock()
        self._answers = {k: kept for k, kept in self._answers.items() if kept[0] > now}
        key = (username, room_token)
        if key in self._answers:
            return self._answers[key][1]
        answer = await self._ask(username, room_token)
        self._answers[key] = (now + (self.refused_ttl if answer else self.ttl), answer)
        return answer

    async def _ask(self, username: str, room_token: str) -> str | None:
        base = f"/ocs/v2.php/apps/spreed/api/v4/room/{room_token}"
        try:
            async with nc_client(self.nc_factory) as nc:
                await nc.set_user(username)
                room = await nc.ocs("GET", base)
                # Talk returns a room's participants only to one of them past the lobby.
                participants = await nc.ocs("GET", f"{base}/participants")
        except Exception:
            return "participant"
        attributes = room.get("attributes") if isinstance(room, dict) else None
        if isinstance(attributes, int) and attributes & CLASSIFIED:
            return "classified"
        for participant in participants if isinstance(participants, list) else []:
            if not isinstance(participant, dict):
                continue
            if participant.get("actorType") == "users" and participant.get("actorId") == username:
                # inCall is the union of the attendee's sessions' call flags.
                return None if participant.get("inCall") else "in-call"
        return "participant"


class RateLimit:
    """At most `limit` requests per `window` seconds per key, as a sliding window. Starting
    captions opens a signalling connection and takes admission capacity."""

    def __init__(self, limit=10, window=60.0, clock=time.monotonic):
        self.limit, self.window, self.clock = limit, window, clock
        self._hits: dict[str, list[float]] = {}

    def retry_after(self, key: str) -> float:
        """0 and the request counted if allowed; otherwise seconds until it would be."""
        now = self.clock()
        horizon = now - self.window
        self._hits = {
            k: kept for k, hits in self._hits.items() if (kept := [t for t in hits if t > horizon])
        }
        hits = self._hits.setdefault(key, [])
        if len(hits) >= self.limit:
            return hits[0] - horizon
        hits.append(now)
        return 0.0
