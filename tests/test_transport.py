"""Exercise the real Talk transport against a local signalling protocol fixture."""

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from websockets.asyncio.server import serve

from zirmeto_live.talk import client as transport
from zirmeto_live.talk.types import HPBSettings, ReconnectMethod, SigConnectResult, Transcript


async def test_handshake_targeting_reconnect_and_final_before_bye(monkeypatch):
    connections = []
    messages = []
    received = asyncio.Event()

    async def hpb(socket):
        connections.append(socket)
        await socket.send(json.dumps({"type": "welcome", "welcome": {}}))
        async for raw in socket:
            message = json.loads(raw)
            messages.append(message)
            if message["type"] == "hello":
                auth = message["hello"]["auth"]
                assert auth["type"] == "internal"
                expected = hmac.new(
                    b"test-hpb", auth["params"]["random"].encode(), hashlib.sha256
                ).hexdigest()
                assert auth["params"]["token"] == expected
                await socket.send(
                    json.dumps(
                        {"type": "hello", "hello": {"sessionid": "bot", "resumeid": "resume"}}
                    )
                )
            if message["type"] == "room":
                await socket.send(
                    json.dumps(
                        {
                            "type": "event",
                            "event": {
                                "target": "participants",
                                "type": "update",
                                "update": {
                                    "users": [
                                        {
                                            "sessionId": "alice-hpb",
                                            "nextcloudSessionId": "alice-nc",
                                            "inCall": 1,
                                        },
                                        {
                                            "sessionId": "bob-hpb",
                                            "nextcloudSessionId": "bob-nc",
                                            "inCall": 1,
                                            "actorType": "users",
                                            "actorId": "bob",
                                        },
                                        {"sessionId": "bot", "inCall": 1, "internal": True},
                                    ]
                                },
                            },
                        }
                    )
                )
            if (
                message["type"] == "message"
                and message["message"]["data"].get("type") == "transcript"
            ):
                received.set()

    nc = SimpleNamespace(
        ocs=AsyncMock(return_value={"absolute_url": "http://cloud.test"}),
        app_cfg=SimpleNamespace(endpoint="http://cloud.test"),
    )
    monkeypatch.setattr(transport, "AsyncNextcloudApp", lambda: nc)
    async with serve(hpb, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = HPBSettings(
            server=f"ws://127.0.0.1:{port}/spreed", stunservers=[], turnservers=[],
            secret="test-hpb",
        )
        client = transport.SpreedClient("room", settings, "en", None)
        try:
            assert await client.connect() == SigConnectResult.SUCCESS
            await client.add_target("alice-nc")
            async with asyncio.timeout(2):
                while "alice-hpb" not in client.targets:
                    await asyncio.sleep(0.01)
            await client.send_transcript(Transcript(False, "en", "hello", "bob-hpb"))
            await asyncio.wait_for(received.wait(), 2)
            # In-call participants now also get requestoffer messages; pick the
            # transcript specifically.
            caption = [
                m
                for m in messages
                if m["type"] == "message"
                and m["message"]["data"].get("type") == "transcript"
            ][-1]
            assert caption["message"]["recipient"]["sessionid"] == "alice-hpb"
            assert caption["message"]["data"] == {
                "final": False,
                "langId": "en",
                "message": "hello",
                "speakerSessionId": "bob-hpb",
                "type": "transcript",
                # The actor Talk reported for the speaker's session in the update.
                "actorType": "users",
                "actorId": "bob",
            }
            # Alice's update named no actor: nothing is guessed for her.
            assert client.actor_fields("alice-hpb") == {}
            # Explicit full reconnect uses a new socket and preserves opt-in receivers.
            assert await client.connect(ReconnectMethod.FULL_RECONNECT) == SigConnectResult.SUCCESS
            assert len(connections) == 2
            async with asyncio.timeout(2):
                while "alice-hpb" not in client.targets:
                    await asyncio.sleep(0.01)
            await client.transcript_queue.put(Transcript(True, "en", "last words", "bob-hpb"))
            await client.close()
            await asyncio.sleep(0.02)
            last_caption = next(
                i
                for i, m in enumerate(messages)
                if m.get("message", {}).get("data", {}).get("message") == "last words"
            )
            assert last_caption < len(messages) - 1
            assert messages[-1]["type"] == "bye"
        finally:
            await client.close()


async def test_last_human_leaving_closes_captions_with_internal_sessions_present():
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.sessionid = "captions"
    client.close = AsyncMock()
    client.remove_target_hpb_sid = AsyncMock()
    client.receive = AsyncMock(
        return_value={
            "type": "event",
            "event": {
                "target": "participants",
                "type": "update",
                "update": {
                    "users": [
                        {"sessionId": "human", "inCall": 0},
                        {"sessionId": "captions", "inCall": 1, "internal": True},
                        {"sessionId": "recorder", "inCall": 5, "internal": True},
                    ]
                },
            },
        }
    )
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task
    client.close.assert_awaited_once()


async def test_room_leave_event_closes_when_last_human_leaves():
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.sessionid = "captions"
    client.targets["human"] = transport.Target()
    client.nc_sid_map["human-nc"] = "human"
    transcriber = SimpleNamespace(shutdown=AsyncMock())
    client.transcribers["human"] = transcriber
    client.close = AsyncMock()
    events = iter(
        [
            {
                "type": "event",
                "event": {"target": "room", "type": "leave", "leave": ["diagnostic"]},
            },
            {
                "type": "event",
                "event": {"target": "room", "type": "leave", "leave": ["human"]},
            },
        ]
    )

    async def recv():
        return next(events)

    client.receive = recv
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task
    transcriber.shutdown.assert_awaited_once()
    assert "human" not in client.targets
    assert "human-nc" not in client.nc_sid_map
    client.close.assert_awaited_once()


async def test_monitor_survives_unexpected_handler_error(caplog):
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.sessionid = "captions"
    client.close = AsyncMock()
    client.remove_target_hpb_sid = AsyncMock()
    events = iter(
        [
            # Malformed signaling message: the offer check reads message.message.data.type.
            {"type": "message", "message": {"sender": {"sessionid": "human"}}},
            # A valid update that must still be processed after the error above.
            {
                "type": "event",
                "event": {
                    "target": "participants",
                    "type": "update",
                    "update": {
                        "users": [
                            {"sessionId": "human", "inCall": 0},
                            {"sessionId": "captions", "inCall": 1, "internal": True},
                        ]
                    },
                },
            },
        ]
    )

    async def recv():
        return next(events)

    client.receive = recv
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task
    client.close.assert_awaited_once()
    assert any("Error handling signaling message" in record.message for record in caplog.records)


def _call_ended_update():
    """A participants update that makes the monitor close and return."""
    return {
        "type": "event",
        "event": {
            "target": "participants",
            "type": "update",
            "update": {
                "users": [
                    {"sessionId": "human", "inCall": 0},
                    {"sessionId": "captions", "inCall": 1, "internal": True},
                ]
            },
        },
    }


async def test_screen_share_offer_ignored_for_unsubscribed_and_subscribed_peers():
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.sessionid = "captions"
    client.close = AsyncMock()
    client.remove_target_hpb_sid = AsyncMock()
    client.handle_offer = AsyncMock()
    client.peer_connections["human"] = SimpleNamespace(
        pc=SimpleNamespace(connectionState="connected")
    )

    def screen_offer(sender):
        return {
            "type": "message",
            "message": {
                "sender": {"sessionid": sender},
                "data": {
                    "type": "offer",
                    "roomType": "screen",
                    "payload": {"sdp": "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n"},
                },
            },
        }

    events = iter([screen_offer("stranger"), screen_offer("human"), _call_ended_update()])

    async def recv():
        return next(events)

    client.receive = recv
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task
    client.handle_offer.assert_not_awaited()


async def test_screen_share_candidates_ignored():
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.sessionid = "captions"
    client.close = AsyncMock()
    client.remove_target_hpb_sid = AsyncMock()
    add_candidate = AsyncMock()
    client.peer_connections["human"] = SimpleNamespace(
        pc=SimpleNamespace(connectionState="connected", addIceCandidate=add_candidate)
    )
    events = iter(
        [
            {
                "type": "message",
                "message": {
                    "sender": {"sessionid": "human"},
                    "data": {
                        "type": "candidate",
                        "roomType": "screen",
                        "payload": {
                            "candidate": {
                                "candidate": (
                                    "candidate:1 1 UDP 2122252543 192.168.1.1 54321 typ host"
                                ),
                                "sdpMid": "0",
                                "sdpMLineIndex": 0,
                            }
                        },
                    },
                },
            },
            _call_ended_update(),
        ]
    )

    async def recv():
        return next(events)

    client.receive = recv
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task
    add_candidate.assert_not_awaited()


async def test_short_resume_does_not_rejoin_or_close_room(monkeypatch):
    connections = []
    room_joins_after_resume = []
    resumed = asyncio.Event()

    async def hpb(socket):
        connections.append(socket)
        conn_no = len(connections)
        await socket.send(json.dumps({"type": "welcome", "welcome": {}}))
        async for raw in socket:
            message = json.loads(raw)
            if message["type"] == "hello":
                if "resumeid" in message["hello"]:
                    # Short resume: HPB keeps the room membership for the session.
                    await socket.send(
                        json.dumps({"type": "hello", "hello": {"sessionid": "bot2"}})
                    )
                    resumed.set()
                else:
                    await socket.send(
                        json.dumps(
                            {"type": "hello", "hello": {"sessionid": "bot", "resumeid": "resume"}}
                        )
                    )
            elif message["type"] == "room":
                if conn_no == 1:
                    # Drop the connection after the initial join to force a resume.
                    await socket.close()
                else:
                    room_joins_after_resume.append(message)
                    await socket.send(
                        json.dumps(
                            {
                                "type": "error",
                                "error": {
                                    "code": "already_joined",
                                    "message": "Already joined this room.",
                                },
                            }
                        )
                    )

    nc = SimpleNamespace(
        ocs=AsyncMock(return_value={"absolute_url": "http://cloud.test"}),
        app_cfg=SimpleNamespace(endpoint="http://cloud.test"),
    )
    monkeypatch.setattr(transport, "AsyncNextcloudApp", lambda: nc)
    async with serve(hpb, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        settings = HPBSettings(
            server=f"ws://127.0.0.1:{port}/spreed", stunservers=[], turnservers=[],
            secret="test-hpb",
        )
        client = transport.SpreedClient("room", settings, "en", None)
        try:
            assert await client.connect() == SigConnectResult.SUCCESS
            await asyncio.wait_for(resumed.wait(), 5)
            # Give the client time to (wrongly) re-join or tear down.
            await asyncio.sleep(0.3)
            assert not room_joins_after_resume
            assert client._close_task is None
            assert not client.defunct.is_set()
            assert len(connections) == 2
        finally:
            await client.close()


async def test_already_joined_error_is_not_fatal():
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.sessionid = "captions"
    client.close = AsyncMock()
    client.remove_target_hpb_sid = AsyncMock()
    events = iter(
        [
            {
                "type": "error",
                "error": {"code": "already_joined", "message": "Already joined this room."},
            },
            _call_ended_update(),
        ]
    )

    async def recv():
        return next(events)

    client.receive = recv
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task
    # The error must not stop the monitor: the update after it is still processed.
    client.remove_target_hpb_sid.assert_awaited()
    client.close.assert_awaited_once()


def _mock_client():
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.sessionid = "captions"
    client.close = AsyncMock()
    client.remove_target_hpb_sid = AsyncMock()
    client.send_offer_request = AsyncMock()
    return client


def _update(users):
    return {
        "type": "event",
        "event": {"target": "participants", "type": "update", "update": {"users": users}},
    }


async def _run_monitor(client, events):
    events = iter(events)

    async def recv():
        return next(events)

    client.receive = recv
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task


async def test_in_call_without_with_audio_flag_subscribes():
    # The Nov 25 case: inCall == 5 (IN_CALL | WITH_VIDEO), the audio bit stuck
    # off by Talk's device-switch race while audio actually flowed.
    client = _mock_client()
    await _run_monitor(
        client,
        [
            _update(
                [
                    {"sessionId": "silvio-hpb", "nextcloudSessionId": "silvio-nc", "inCall": 5},
                    {"sessionId": "captions", "inCall": 1, "internal": True},
                ]
            ),
            _call_ended_update(),
        ],
    )
    client.send_offer_request.assert_awaited_once_with("silvio-hpb")


async def test_disconnect_when_in_call_bit_clears():
    client = _mock_client()
    transcriber = SimpleNamespace(shutdown=AsyncMock())
    client.transcribers["human"] = transcriber
    client.peer_connections["human"] = SimpleNamespace(
        pc=SimpleNamespace(connectionState="connected", close=AsyncMock())
    )
    # inCall drops to WITH_VIDEO only: the session left the call but not the room.
    await _run_monitor(
        client,
        [
            _update(
                [
                    {"sessionId": "human", "inCall": 4},
                    {"sessionId": "captions", "inCall": 1, "internal": True},
                ]
            )
        ],
    )
    transcriber.shutdown.assert_awaited()
    assert "human" not in client.peer_connections
    client.close.assert_awaited_once()


async def test_participant_update_without_incall_is_ignored(caplog):
    client = _mock_client()
    transcriber = SimpleNamespace(shutdown=AsyncMock())
    client.transcribers["ghost"] = transcriber
    client.peer_connections["ghost"] = SimpleNamespace(
        pc=SimpleNamespace(connectionState="connected", close=AsyncMock())
    )
    await _run_monitor(
        client,
        [_update([{"sessionId": "ghost"}]), _call_ended_update()],
    )
    # Room presence without call state: neither a disconnect nor a subscription.
    transcriber.shutdown.assert_not_awaited()
    client.send_offer_request.assert_not_awaited()
    assert not any(
        "Error handling signaling message" in record.message for record in caplog.records
    )


def _offer(sender, sdp):
    return {
        "type": "message",
        "message": {
            "sender": {"sessionid": sender},
            "data": {"type": "offer", "roomType": "video", "payload": {"sdp": sdp}},
        },
    }


async def test_video_only_offer_releases_lease_and_is_not_rerequested():
    client = _mock_client()
    lease = Mock()
    client.admission = SimpleNamespace(reserve_track=Mock(return_value=lease))
    await client.handle_offer(_offer("ghost", "v=0\r\nm=video 9 UDP/TLS/RTP/SAVPF 96\r\n"))
    lease.release.assert_called_once()
    assert lease not in client._track_leases
    # Later participants updates must not hammer the publisher with requestoffer.
    await _run_monitor(
        client,
        [
            _update(
                [
                    {"sessionId": "ghost", "inCall": 5},
                    {"sessionId": "captions", "inCall": 1, "internal": True},
                ]
            ),
            _call_ended_update(),
        ],
    )
    client.send_offer_request.assert_not_awaited()


async def test_multiple_audio_tracks_still_rejected():
    client = _mock_client()
    with pytest.raises(ValueError):
        await client.handle_offer(
            _offer("twin", "v=0\r\nm=audio 9 X\r\nm=audio 9 X\r\nm=video 9 X\r\n")
        )


async def test_monitor_stops_when_receive_returns_none():
    settings = HPBSettings(server="ws://example.test/spreed", stunservers=[], turnservers=[])
    client = transport.SpreedClient("room", settings, "en", None)
    client.close = AsyncMock()
    client.receive = AsyncMock(return_value=None)
    await asyncio.wait_for(client.signalling_monitor(), 1)
    await client._close_task
    client.close.assert_awaited_once()
