"""The stand-in for Talk's history route (nextcloud/spreed#20400): Talk's checks, Talk's
request to the provider, and Talk's reading of the provider's answer."""

import base64

import pytest
from fastapi.testclient import TestClient

from cassini_live.app import create_app
from cassini_live.call_access import CallReaders
from cassini_live.config import Config
from cassini_live.mock_talk_proxy import NativeApi, format_history, format_history_entry
from cassini_live.pool import WorkerPool
from cassini_live.service import CaptionService
from tests.test_mock_talk_proxy import over_http

ROUTE = "/mock_talk_proxy/live-transcription/room1/history"
ROOM = "/ocs/v2.php/apps/spreed/api/v4/room/room1"
ALICE = {"actorType": "users", "actorId": "alice", "sessionIds": ["s-alice"], "inCall": 7}
FINAL = {
    "seq": 1, "type": "final", "speakerSessionId": "sess-a", "t": 1794568794031,
    "message": "hello", "langId": "en", "actorType": "users", "actorId": "alice",
}
JOIN = {"seq": 2, "type": "join", "speakerSessionId": "sess-b", "t": 1794568801200}


class FakeNc:
    """Stands in for AsyncNextcloudApp: the room and its participants as Talk returns
    them to the acting user."""

    def __init__(self, room, participants, seen):
        self.room, self.participants, self.seen = room, participants, seen

    async def set_user(self, user):
        self.seen.append(("user", user))

    async def ocs(self, method, path):
        self.seen.append((method, path))
        answer = self.participants if path.endswith("/participants") else self.room
        if answer is None:
            raise RuntimeError("404 or 403 from Talk")
        return answer


class Call:
    """A captioned call, as far as the native history route looks at one."""

    def __init__(self, entries):
        self.entries = entries

    def history_snapshot(self, since=0):
        return [e for e in self.entries if e["seq"] > since]

    def history_head(self):
        return max((e["seq"] for e in self.entries), default=0)


def build(entries=(FINAL, JOIN), room=None, participants=(ALICE,)):
    seen, hops = [], []
    config = Config(None, 2, "secret", "")
    service = CaptionService(config)
    service.clients = {"room1": Call(list(entries))}
    room = {"attributes": 0} if room is None else room
    rows = None if participants is None else list(participants)
    app = create_app(
        config, WorkerPool(2), service, nc_factory=lambda: FakeNc(room or None, rows, seen)
    )
    app.state.native_api = NativeApi("cassini_live", over_http(app, hops))
    client = TestClient(app)
    client.hops = hops
    return client, service, seen


def test_reads_the_history_as_talk_would(headers):
    client, _, seen = build()
    res = client.get(ROUTE, headers=headers)
    assert res.status_code == 200
    assert res.json() == {"entries": [FINAL, JOIN], "head": 2}
    # Talk's checks, asked of Talk as the caller.
    assert seen == [("user", "alice"), ("GET", ROOM), ("GET", f"{ROOM}/participants")]
    (hop,) = client.hops
    # Talk's request to the provider: the parameters in the query, AppAPI's headers.
    assert (hop["method"], hop["path"]) == ("GET", "/api/v1/call/history?roomToken=room1&since=0")
    assert hop["body"] is None
    assert base64.b64decode(hop["headers"]["AUTHORIZATION-APP-API"]) == b"alice:test-exapp-secret"


def test_since_travels_on_and_head_tells_up_to_date(headers):
    client, _, _ = build()
    assert client.get(ROUTE + "?since=1", headers=headers).json() == {"entries": [JOIN], "head": 2}
    assert client.get(ROUTE + "?since=2", headers=headers).json() == {"entries": [], "head": 2}
    assert client.hops[-1]["path"].endswith("since=2")
    assert client.get(ROUTE + "?since=-1", headers=headers).status_code == 422


def test_a_call_without_captions_has_an_empty_history(headers):
    client, service, _ = build()
    service.clients = {}
    assert client.get(ROUTE, headers=headers).json() == {"entries": [], "head": 0}


def test_passes_on_only_the_fields_of_the_contract(headers):
    extra = {**JOIN, "displayName": "Bob", "userId": "bob", "actorDisplayName": "Bob"}
    client, _, _ = build(entries=[extra])
    assert client.get(ROUTE, headers=headers).json()["entries"] == [
        {**JOIN, "actorDisplayName": "Bob"}
    ]


@pytest.mark.parametrize(
    "entry",
    [
        {**FINAL, "actorId": None},  # half an actor
        {k: v for k, v in FINAL.items() if k != "actorType"},
        {**FINAL, "actorId": 7},
        {**FINAL, "actorDisplayName": 7},
        {**FINAL, "seq": "1"},
        {**FINAL, "seq": True},
        {**FINAL, "t": 1.5},
        {k: v for k, v in FINAL.items() if k != "speakerSessionId"},
        {k: v for k, v in FINAL.items() if k != "langId"},
        {**JOIN, "type": "leave"},
        "final",
    ],
)
def test_one_entry_talk_rejects_fails_the_whole_history(entry):
    assert format_history_entry(entry) is None
    assert format_history({"entries": [FINAL, entry], "head": 2}) is None


def test_a_history_talk_rejects_is_an_error_for_the_panel(headers):
    client, _, _ = build(entries=[FINAL, {**JOIN, "actorType": "users"}])
    assert client.get(ROUTE, headers=headers).status_code == 500


def test_an_actor_of_nulls_is_no_actor():
    entry = {**JOIN, "actorType": None, "actorId": None, "actorDisplayName": None}
    assert format_history_entry(entry) == JOIN


@pytest.mark.parametrize("history", [None, [], {"entries": []}, {"entries": {}, "head": 0},
                                     {"entries": [], "head": "0"}])
def test_a_wrong_structure_is_no_history(history):
    assert format_history(history) is None


def test_refuses_as_talk_does(headers):
    # Not a participant, or held in the lobby: Talk gives neither the room nor its people.
    client, _, _ = build(participants=None)
    assert client.get(ROUTE, headers=headers).status_code == 404
    assert client.hops == []
    # A classified conversation.
    client, _, _ = build(room={"attributes": 4 | 8})
    res = client.get(ROUTE, headers=headers)
    assert (res.status_code, res.json()) == (400, {"error": "classified"})
    # Not in the call.
    client, _, _ = build(participants=[{**ALICE, "inCall": 0}])
    res = client.get(ROUTE, headers=headers)
    assert (res.status_code, res.json()) == (400, {"error": "in-call"})
    assert client.hops == []
    # A guest with the same id is not the user.
    client, _, _ = build(participants=[{**ALICE, "actorType": "guests"}])
    assert client.get(ROUTE, headers=headers).status_code == 404


def test_a_provider_without_the_route_has_no_history(headers):
    client, _, _ = build()

    async def not_found(method, path, headers, body, timeout):
        return 404, {}, b'{"detail":"Not Found"}'

    client.app.state.native_api = NativeApi("cassini_live", not_found)
    res = client.get(ROUTE, headers=headers)
    assert (res.status_code, res.json()) == (400, {"error": "history"})


def test_refuses_a_token_that_is_not_a_talk_token(headers):
    client, _, seen = build()
    route = "/mock_talk_proxy/live-transcription/room1%2F..%2Fx/history"
    assert client.get(route, headers=headers).status_code == 404
    assert seen == []


async def test_answers_are_kept_a_yes_longer_than_a_no():
    seen, now = [], [0.0]
    rows = [{**ALICE, "inCall": 0}]
    readers = CallReaders(
        lambda: FakeNc({"attributes": 0}, rows, seen), ttl=30, refused_ttl=5, clock=lambda: now[0]
    )
    assert await readers.refusal("alice", "room1") == "in-call"
    assert await readers.refusal("alice", "room1") == "in-call"
    assert len(seen) == 3  # asked once
    rows[0]["inCall"] = 7
    now[0] = 6
    assert await readers.refusal("alice", "room1") is None
    rows[0]["inCall"] = 0
    now[0] = 35
    assert await readers.refusal("alice", "room1") is None  # still kept
    now[0] = 37
    assert await readers.refusal("alice", "room1") == "in-call"
    assert await readers.refusal("", "room1") == "participant"
