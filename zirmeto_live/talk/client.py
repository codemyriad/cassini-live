#
# SPDX-FileCopyrightText: 2025 Nextcloud GmbH and Nextcloud contributors
# SPDX-License-Identifier: AGPL-3.0-or-later
#

import asyncio
import dataclasses
import json
import logging
import time
import weakref
from collections import deque
from collections.abc import Awaitable, Callable
from contextlib import suppress
from secrets import token_urlsafe
from urllib.parse import urlparse

from aiortc import RTCPeerConnection, RTCSessionDescription
from aiortc.rtcconfiguration import RTCConfiguration, RTCIceServer
from aiortc.sdp import candidate_from_sdp
from ..safety import ResourceRefused, TrackBudgetFull
from .audio_stream import AudioStream
from .constants import (
	CALL_LEAVE_TIMEOUT,
	HPB_PING_TIMEOUT,
	HPB_SHUTDOWN_TIMEOUT,
	ICE_GATHERING_TIMEOUT,
	MAX_TRANSCRIPT_SEND_TIMEOUT,
	MAX_TRANSLATION_SEND_TIMEOUT,
	MSG_RECEIVE_TIMEOUT,
	SEND_TIMEOUT,
	TIMEOUT_INCREASE_FACTOR,
)
from .types import (
	CallFlag,
	HPBSettings,
	ReconnectMethod,
	SigConnectResult,
	SpreedRateLimitedException,
	Target,
	Transcript,
	TranscriptTargetNotFoundException,
	TranslateInputOutput,
	TranslateLangPairException,
	VoskException,
)
from .meta_translator import MetaTranslator
from .models import LANGUAGE_MAP
from nc_py_api import AsyncNextcloudApp
from ..nc_client import close_client, nc_client
from ..transcriber import WhistleTranscriber
from ..transcriber import create as create_transcriber
from .utils import get_ssl_context, hmac_sha256, sanitize_websocket_url
from websockets import ClientConnection
from websockets import State as WsState
from websockets import connect
from websockets.exceptions import WebSocketException

LOGGER = logging.getLogger("lt.spreed_client")
# Participant names for the diagnostics (the video and the page): at most one Talk
# participants request per room every 10 s. Unjustified beyond "join bursts coalesce";
# names are cosmetic.
NAMES_REFRESH_S = 10

# Bounded in-memory transcript of the current call, kept so a late joiner can
# catch up on what was said before they arrived (D-830). Finals only; dropped
# when the call's client closes. ~5000 finals is a long meeting at a few
# hundred bytes each; the oldest are evicted first.
HISTORY_MAX = 5000


@dataclasses.dataclass
class PeerConnection:
	session_id: str
	pc: RTCPeerConnection


# How long to wait for an offer after sending a "requestoffer" before sending
# another request for the same session id. In seconds.
OFFER_REQUEST_COOLDOWN = 10


def speaker_label(participant: dict) -> str:
	"""Talk attendee -> the label the diagnostics page shows over that speaker's lane."""
	name = str(participant.get("displayName") or "").strip()
	if participant.get("actorType") in ("guests", "emails"):
		return f"Guest · {name}" if name else "Guest"
	return name or "Participant"


class SpreedClient:
	def __init__(
		self,
		room_token: str,
		hpb_settings: HPBSettings,
		room_lang_id: str,
		leave_call_cb: Callable[[str], Awaitable[None]] | None,  # room_token
	) -> None:
		self.id = 0
		self.backend_url: str | None = None
		self.admission = None
		self._track_leases = set()
		# Participants refused a caption track at the hard ceiling; asked again when a lease frees.
		self._refused_tracks: set[str] = set()
		self._video_only_sids: set[str] = set()
		self._offer_retries: set[asyncio.Task] = set()
		self._accepting_offers = set()
		self._shutdown_lock = asyncio.Lock()
		self._closing = False
		self._server: ClientConnection | None = None
		self._monitor: asyncio.Task | None = None
		self.peer_connections: dict[str, PeerConnection] = {}
		self.peer_connection_lock = asyncio.Lock()
		# sessions with an in-flight "requestoffer": {session_id: request time}
		self._offer_requested: dict[str, float] = {}
		self.targets: dict[str, Target] = {}
		self.target_lock = asyncio.Lock()
		self.nc_sid_map: dict[str, str] = {}  # {"nc_session_id": "session_id"}, use the same target lock
		# Talk's actor for each signaling session seen in the call, as Talk reports it in
		# the participants update: {"session_id": ("actorType", "actorId")}. Unlike the
		# session id it stays the same when a participant rejoins. Kept after the session
		# leaves, as the history is, so text that is still being transcribed is attributed.
		self.actors: dict[str, tuple[str, str]] = {}
		# Display names for the diagnostics, read as the latest Nextcloud user who enabled
		# captions here, only while someone holds them (diagnostics.NameHolds): a member of
		# this room watching the diagnostics page: {"nc_session_id": label}. Never logged.
		self.name_user: str | None = None
		self.names_shown = False
		self.speaker_names: dict[str, str] = {}
		self._names_at = 0.0
		self._names_again = False
		self._names_app: AsyncNextcloudApp | None = None
		self._names_task: asyncio.Task | None = None
		# the first target's Nextcloud session ID, used to defer the first target add until we join the call
		self._nc_sid_wait_stash: dict[str, None] = {}
		self.transcript_queue: asyncio.Queue = asyncio.Queue(maxsize=128)
		self._transcript_sender: asyncio.Task | None = None
		# Timeline of the current call, for late-joiner catch-up (D-830): finals
		# (every speaker, regardless of who subscribed) and participant joins,
		# each tagged with a monotonic seq so a client can poll incrementally.
		self.history: deque = deque(maxlen=HISTORY_MAX)
		self._history_seq = 0
		self.transcribers: dict[str, WhistleTranscriber] = {}
		self.transcriber_lock = asyncio.Lock()
		self.defunct = asyncio.Event()
		self._close_task: asyncio.Task | None = None
		self._deferred_close_task: asyncio.Task | None = None
		self._reconnect_task: asyncio.Task | None = None
		self.translate_queue_input: asyncio.Queue = asyncio.Queue(maxsize=128)
		self.translate_queue_output: asyncio.Queue = asyncio.Queue(maxsize=128)
		self.translated_text_sender: asyncio.Task | None = None
		self.should_translate = asyncio.Event()  # set if at least one target has translation enabled
		self.meta_translator = MetaTranslator(
			room_token,
			room_lang_id,
			self.translate_queue_input,
			self.translate_queue_output,
			self.should_translate,
		)

		self.resumeid = None
		self.sessionid = None

		self._websocket_url = sanitize_websocket_url(hpb_settings.server)
		self.secret = hpb_settings.secret

		self.room_token = room_token
		self.hpb_settings = hpb_settings
		self.room_lang_id = room_lang_id
		self.leave_call_cb = leave_call_cb


	async def _resume_connection(self) -> bool:
		"""
		Raises
		------
		SpreedRateLimitedException: when the HPB server rate limits the client during resume
		"""  # noqa
		try:
			await self.send_message({
				"type": "hello",
				"hello": {
					"version": "2.0",
					"resumeid": self.resumeid,
				}
			})
		except Exception as e:
			LOGGER.exception("Error resuming connection to HPB with short hello", exc_info=e, extra={
				"room_token": self.room_token,
				"tag": "short_resume",
			})
			return False

		msg_counter = 0
		# wait for the hello response with the new session ID
		while msg_counter < 10:
			message = await self.receive(MSG_RECEIVE_TIMEOUT)
			if message is None:
				LOGGER.error("No message received for %s secs while resuming, aborting...", MSG_RECEIVE_TIMEOUT, extra={
					"room_token": self.room_token,
					"tag": "short_resume",
				})
				return False

			if message.get("type") == "hello":
				self.sessionid = message["hello"]["sessionid"]
				LOGGER.info("Resumed connection with new session ID", extra={
					"sessionid": self.sessionid,
					"room_token": self.room_token,
					"tag": "short_resume",
				})
				return True

			if message.get("type") == "error":
				LOGGER.error(
					"Signaling error message received during a short resume", extra={
						"room_token": self.room_token,
						"msg_counter": msg_counter,
						"error_received": message,
						"tag": "short_resume",
					},
				)

				err_code = message.get("error", {}).get("code")
				if err_code == "no_such_session":
					LOGGER.info("Performing a full reconnect since the previous session expired", extra={
						"room_token": self.room_token,
						"msg_counter": msg_counter,
						"tag": "short_resume",
					})
					return False

				if err_code == "too_many_requests":
					LOGGER.error("Rate limited by the HPB during short resume, giving up", extra={
						"room_token": self.room_token,
						"msg_counter": msg_counter,
						"tag": "short_resume",
					})
					raise SpreedRateLimitedException()

				# some other error, do not retry
				return False

			msg_counter += 1

		# we did not receive the hello message for 10 messages
		return False

	async def connect(self, reconnect: ReconnectMethod = ReconnectMethod.NO_RECONNECT) -> SigConnectResult:  # noqa: C901
		if self._server and self._server.state == WsState.OPEN and reconnect != ReconnectMethod.FULL_RECONNECT:
			LOGGER.debug("Already connected to signaling server, skipping connect", extra={
				"room_token": self.room_token,
				"reconnect": reconnect,
				"tag": "connection",
			})
			return SigConnectResult.SUCCESS

		if reconnect == ReconnectMethod.FULL_RECONNECT:
			# Close the old socket before opening its replacement. Keep caption
			# recipients by Nextcloud ID; HPB session IDs can change after reconnect.
			receivers = set(self._nc_sid_wait_stash) | {
				nc_sid for nc_sid, sid in self.nc_sid_map.items() if sid in self.targets
			}
			callback, self.leave_call_cb = self.leave_call_cb, None
			self._reconnect_task = None
			try:
				await asyncio.wait_for(self.close(), HPB_SHUTDOWN_TIMEOUT)
			finally:
				self.leave_call_cb = callback
			self.targets.clear()
			self.nc_sid_map.clear()
			self._nc_sid_wait_stash = dict.fromkeys(receivers)
			self._close_task = None
			self._offer_requested.clear()
			self._video_only_sids.clear()

		self._closing = False
		websocket_host = urlparse(self._websocket_url).hostname
		ssl_ctx = get_ssl_context(self._websocket_url)
		try:
			self._server = await connect(
				self._websocket_url,
				**({
					"server_hostname": websocket_host,
					"ssl": ssl_ctx,  # type: ignore[arg-type]
				} if ssl_ctx else {}),
				ping_timeout=HPB_PING_TIMEOUT,
			)
		except Exception as e:
			LOGGER.exception("Error connecting to signaling server, retrying...", exc_info=e, extra={
				"room_token": self.room_token,
				"reconnect": reconnect,
				"tag": "connection",
			})
			if reconnect != ReconnectMethod.NO_RECONNECT:
				await asyncio.sleep(2)
				self._reconnect_task = asyncio.create_task(self.connect(reconnect=ReconnectMethod.FULL_RECONNECT))
			return SigConnectResult.RETRY

		if reconnect == ReconnectMethod.SHORT_RESUME:
			self._reconnect_task = None
			try:
				res = await self._resume_connection()
			except SpreedRateLimitedException:
				if not self._close_task:
					self._close_task = asyncio.create_task(self.close())
				return SigConnectResult.FAILURE
			except Exception as e:
				LOGGER.exception("Unexpected error during short resume, retrying connection", exc_info=e, extra={
					"room_token": self.room_token,
					"tag": "connection",
				})
				if reconnect != ReconnectMethod.NO_RECONNECT:
					self._reconnect_task = asyncio.create_task(self.connect(reconnect=ReconnectMethod.SHORT_RESUME))
				return SigConnectResult.RETRY

			if res:
				LOGGER.info("Resumed connection to signaling server for room token: %s", self.room_token, extra={
					"room_token": self.room_token,
					"tag": "connection",
				})
				self._monitor = asyncio.create_task(self.signalling_monitor(), name=f"signalling_monitor-{self.room_token}")
				# HPB keeps the session's room membership across a resume and
				# pushes a fresh participants update itself; re-joining the room
				# here provokes a fatal "already_joined" error.
				await self.send_incall()
				return SigConnectResult.SUCCESS

			LOGGER.info("Short resume failed, performing full reconnect for room token: %s", self.room_token, extra={
				"room_token": self.room_token,
				"tag": "connection",
			})
			if reconnect != ReconnectMethod.NO_RECONNECT:
				await asyncio.sleep(2)
				self._reconnect_task = asyncio.create_task(self.connect(reconnect=ReconnectMethod.FULL_RECONNECT))
			return SigConnectResult.RETRY


		await self.send_hello()

		msg_counter = 0
		while True:
			message = await self.receive(MSG_RECEIVE_TIMEOUT)
			if message is None:
				LOGGER.error("No message received for %s secs, aborting...", MSG_RECEIVE_TIMEOUT, extra={
					"room_token": self.room_token,
					"msg_counter": msg_counter,
					"tag": "connection",
				})
				return SigConnectResult.FAILURE

			if message.get("type") == "error":
				LOGGER.error(
					"Signaling error message received: %s\nDetails: %s", message.get("error", {}).get("message"),
					message.get("error", {}).get("details"), extra={
						"room_token": self.room_token,
						"msg_counter": msg_counter,
						"tag": "connection",
					},
				)

				message_code = message.get("error", {}).get("code")
				if message_code == "duplicate_session":
					LOGGER.error("Duplicate session found, aborting connection", extra={
						"room_token": self.room_token,
						"msg_counter": msg_counter,
						"tag": "connection",
					})
					return SigConnectResult.FAILURE
				if message_code == "room_join_failed":
					LOGGER.error("Room join failed, retrying...", extra={
						"room_token": self.room_token,
						"msg_counter": msg_counter,
						"tag": "connection",
					})
					if reconnect != ReconnectMethod.NO_RECONNECT:
						await asyncio.sleep(2)
						self._reconnect_task = asyncio.create_task(
							self.connect(reconnect=ReconnectMethod.FULL_RECONNECT),
						)
					return SigConnectResult.RETRY

				return SigConnectResult.FAILURE

			if message.get("type") == "bye":
				LOGGER.info("Received bye message, closing connection", extra={
					"room_token": self.room_token,
					"msg_counter": msg_counter,
					"tag": "connection",
				})
				return SigConnectResult.FAILURE

			if message.get("type") == "welcome":
				LOGGER.debug("Welcome message received", extra={
					"room_token": self.room_token,
					"msg_counter": msg_counter,
					"tag": "connection",
				})
				continue

			if message.get("type") == "hello":
				self.sessionid = message["hello"]["sessionid"]
				self.resumeid = message["hello"]["resumeid"]
				LOGGER.debug("Hello message received", extra={
					"sessionid": self.sessionid,
					"resumeid": self.resumeid,
					"room_token": self.room_token,
					"msg_counter": msg_counter,
					"tag": "connection",
				})
				break

			if msg_counter > 10:
				LOGGER.error(
					"Too many messages received without 'welcome', reconnecting...",
					extra={
						"room_token": self.room_token,
						"msg_counter": msg_counter,
						"tag": "connection",
					},
				)
				if reconnect != ReconnectMethod.NO_RECONNECT:
					await asyncio.sleep(2)
					self._reconnect_task = asyncio.create_task(self.connect(reconnect=ReconnectMethod.FULL_RECONNECT))
				return SigConnectResult.RETRY

		self.defunct.clear()
		self._monitor = asyncio.create_task(self.signalling_monitor(), name=f"signalling_monitor-{self.room_token}")

		# just to be safe, start the transcript sender if not already running, even in reconnects
		if self._transcript_sender is None or self._transcript_sender.done():
			self._transcript_sender = asyncio.create_task(
				self.transcipt_queue_consumer(),
				name=f"transcript_sender-{self.room_token}",
			)

		# just to be safe, start the translate sender if not already running, even in reconnects
		if self.translated_text_sender is None or self.translated_text_sender.done():
			self.translated_text_sender = asyncio.create_task(
				self.translated_text_consumer(),
				name=f"translated_text_sender-{self.room_token}",
			)

		if reconnect == ReconnectMethod.NO_RECONNECT:
			# leave the call if there are no targets after some time
			self._deferred_close_task = asyncio.create_task(
				self.maybe_leave_call(),
				name=f"deferred_close-{self.room_token}",
			)

		await self.send_incall()
		await self.send_join()
		LOGGER.info("Connected to signaling server", extra={
			"room_token": self.room_token,
			"tag": "connection",
		})
		return SigConnectResult.SUCCESS

	async def send_message(self, message: dict):
		if not self._server:
			LOGGER.error("No server connection, cannot send message", extra={
				"room_token": self.room_token,
				"send_message": message,
				"tag": "send_message",
			})
			return

		self.id += 1
		message["id"] = str(self.id)
		try:
			await self._server.send(json.dumps(message))
		except WebSocketException as e:
			LOGGER.exception("HPB websocket error, reconnecting...", exc_info=e, extra={
				"room_token": self.room_token,
				"send_message": message,
				"tag": "send_message",
			})
			if not self._reconnect_task or self._reconnect_task.done():
				self._reconnect_task = asyncio.create_task(self.connect(reconnect=ReconnectMethod.SHORT_RESUME))
			return
		except Exception as e:
			LOGGER.exception("Unexpected error send a message to HPB, ignoring", exc_info=e, extra={
				"room_token": self.room_token,
				"send_message": message,
				"tag": "send_message",
			})
			# ignore the exception, most probably TypeError which is not expected to happen anyway
			return

		LOGGER.debug("Message sent", extra={
			"id": self.id,
			"room_token": self.room_token,
			"sent_message": message,
			"tag": "send_message",
		})

	async def send_hello(self):
		nonce = token_urlsafe(64)
		async with nc_client(AsyncNextcloudApp) as nc:
			abs_url_res = await nc.ocs(
				"GET",
				"/ocs/v1.php/apps/app_api/api/v1/info/nextcloud_url/absolute",
				params={"url": ""},
			)
			nc_public_url = abs_url_res.get("absolute_url") or nc.app_cfg.endpoint
		self.backend_url = nc_public_url

		await self.send_message({
			"type": "hello",
			"hello": {
				"version": "2.0",
				"auth": {
					"type": "internal",
					"params": {
						"random": nonce,
						"token": hmac_sha256(self.secret, nonce),
						"backend": nc_public_url,
					}
				},
			},
		})

	async def send_incall(self):
		await self.send_message({
			"type": "internal",
			"internal": {
				"type": "incall",
				"incall": {
					"incall": CallFlag.IN_CALL,
				},
			},
		})

	async def send_join(self):
		await self.send_message({
			"type": "room",
			"room": {
				"roomid": self.room_token,
				"sessionid": self.sessionid
			}
		})

	async def send_offer_request(self, publisher_session_id):
		await self.send_message({
			"type": "message",
			"message": {
				"recipient": {
					"type": "session",
					"sessionid": publisher_session_id
				},
				"data": {
					"type": "requestoffer",
					"roomType": "video",
					# Ask for the audio we caption even when the publisher's
					# inCall media bits are stale, and never for video.
					"payload": {
						"audio": True,
						"video": False,
					},
				}
			}
		})

	async def send_offer_answer(self, publisher_session_id, offer_sid, sdp):
		await self.send_message({
			"type": "message",
			"message": {
				"recipient": {
					"type": "session",
					"sessionid": publisher_session_id
				},
				"data": {
					"to": publisher_session_id,
					"type": "answer",
					"roomType": "video",
					"sid": offer_sid,
					"payload": {
						"nick": "Zirmeto Live",
						"type": "answer",
						"sdp": sdp
					}
				}
			}
		})

	async def send_candidate(self, sender, offer_sid, candidate_str):
		await self.send_message({
			"type": "message",
			"message": {
				"recipient": {
					"type": "session",
					"sessionid": sender,
				},
				"data": {
					"to": sender,
					"type": "candidate",
					"sid": offer_sid,
					"roomType": "video",
					"payload": {
						"candidate": {
							"candidate": candidate_str,
							"sdpMLineIndex": 0,
							"sdpMid": "0",
						}
					}
				}
			}
		})

	async def send_bye(self):
		await self.send_message({
			"type": "bye",
			"bye": {}
		})

	def _record(self, entry: dict) -> dict:
		self._history_seq += 1
		recorded = {"seq": self._history_seq, **entry}
		self.history.append(recorded)
		return recorded

	def history_snapshot(self, since: int = 0) -> list[dict]:
		"""Timeline entries newer than `since`, oldest first, for catch-up."""
		return [e for e in self.history if e["seq"] > since]

	def history_head(self) -> int:
		"""The latest seq, so a poller can tell it is up to date on an empty delta."""
		return self._history_seq

	def note_actor(self, user_desc: dict) -> None:
		"""Remember the actor Talk reports for a session in the call."""
		session_id = user_desc.get("sessionId")
		actor_type, actor_id = user_desc.get("actorType"), user_desc.get("actorId")
		# Only as a pair of non-empty strings: the contract knows no half actor.
		if (
			isinstance(session_id, str) and session_id
			and isinstance(actor_type, str) and actor_type
			and isinstance(actor_id, str) and actor_id
		):
			self.actors[session_id] = (actor_type, actor_id)

	def actor_fields(self, session_id: str) -> dict:
		"""`actorType` and `actorId` of a session's speaker, both or neither
		(nextcloud/spreed#20400). Sent on transcript messages and history entries."""
		actor = self.actors.get(session_id)
		if actor is None:
			return {}
		return {"actorType": actor[0], "actorId": actor[1]}

	def record_join(self, user_desc: dict) -> None:
		"""Note a participant joining the call, for the timeline's join markers."""
		session_id = user_desc.get("sessionId")
		session_id = session_id if isinstance(session_id, str) else ""
		# Only the contract's fields: Talk passes on nothing else.
		self._record({
			"type": "join",
			"speakerSessionId": session_id,
			"t": int(time.time() * 1000),
			**self.actor_fields(session_id),
		})

	async def send_transcript(self, transcript: Transcript):
		# Buffer finals for late-joiner catch-up before the targets check, so the
		# record is complete even in the brief window with no caption receivers.
		# The buffer seq rides along on the HPB message so the panel's live feed
		# and its /history poll share one seq space (D-830): the raw signalling
		# "message" event in the browser keeps `seq` even though Talk's filtered
		# "transcript" event drops it.
		seq = None
		if transcript.final and transcript.message:
			seq = self._record({
				"type": "final",
				"speakerSessionId": transcript.speaker_session_id,
				"message": transcript.message,
				"langId": transcript.lang_id,
				"t": int(time.time() * 1000),
				**self.actor_fields(transcript.speaker_session_id),
			})["seq"]
		async with self.target_lock:
			if not self.targets:
				LOGGER.debug("No targets to send transcript to, skipping", extra={
					"room_token": self.room_token,
					"transcript": transcript,
					"tag": "transcript",
				})
				return
			sids = list(self.targets.keys())

		data = {
			"final": transcript.final,
			"langId": transcript.lang_id,
			"message": transcript.message,
			"speakerSessionId": transcript.speaker_session_id,
			"type": "transcript",
			# On partials too, unlike seq: every line names its speaker the same way.
			**self.actor_fields(transcript.speaker_session_id),
		}
		if seq is not None:
			data["seq"] = seq
		for sid in sids:
			await self.send_message({
				"type": "message",
				"message": {
					"recipient": {
						"type": "session",
						"sessionid": sid,
					},
					"data": data,
				}
			})

	async def send_translated_text(self, segment: TranslateInputOutput):
		for nc_sid in segment.target_nc_session_ids:
			if nc_sid not in self.nc_sid_map:
				continue
			await self.send_message({
				"type": "message",
				"message": {
					"recipient": {
						"type": "session",
						"sessionid": self.nc_sid_map[nc_sid],
					},
					"data": {
						"langId": segment.target_language,
						"message": segment.message,
						"speakerSessionId": segment.speaker_session_id,
						**self.actor_fields(segment.speaker_session_id),
						"final": True,
						# todo: change to "translate"?
						"type": "transcript",
					},
				}
			})

	def note_user(self, user_id: str | None):
		"""Read participant names as the latest Nextcloud user who enabled captions here."""
		if user_id and user_id != self.name_user:
			self.name_user = user_id
			self.refresh_names()

	def show_names(self, shown: bool):
		"""Names are read and kept only while a member of this room watches the
		diagnostics page (diagnostics.NameHolds)."""
		self.names_shown = shown
		if shown:
			self.refresh_names()
			return
		if self._names_task and not self._names_task.done():
			self._names_task.cancel()
		self._names_again = False
		self.speaker_names = {}

	def refresh_names(self):
		"""Coalesce participant changes into at most one names request per NAMES_REFRESH_S.
		A change while a request is out gets one more request after it."""
		if not self.name_user or not self.names_shown or self._closing or self.defunct.is_set():
			return
		if self._names_task and not self._names_task.done():
			self._names_again = True
			return
		self._names_task = asyncio.create_task(
			self._refresh_names(), name=f"participant_names-{self.room_token}"
		)

	async def _refresh_names(self):
		while True:
			await asyncio.sleep(max(0.0, self._names_at + NAMES_REFRESH_S - time.monotonic()))
			if not self.name_user or not self.names_shown:
				return
			# Changes from here on may be missing from this reply: they ask for another.
			self._names_again = False
			self._names_at = time.monotonic()
			await self._read_names(self.name_user)
			if not self._names_again:
				return

	async def _read_names(self, user_id: str):
		try:
			# One app per room: nc_py_api reads capabilities when its user changes, so
			# only the first request as a user costs a second one.
			if self._names_app is None:
				self._names_app = AsyncNextcloudApp()
			await self._names_app.set_user(user_id)
			participants = await self._names_app.ocs(
				"GET", f"/ocs/v2.php/apps/spreed/api/v4/room/{self.room_token}/participants"
			)
		except asyncio.CancelledError:
			raise
		except Exception as error:
			# Names are cosmetic: the video falls back to generic labels. No names logged.
			LOGGER.debug("Could not read participant names (%s)", type(error).__name__, extra={
				"room_token": self.room_token,
				"tag": "participants",
			})
			# Refused (left the room, lost access): the next user to enable captions
			# here is asked instead.
			if getattr(error, "status_code", None) in (403, 404) and self.name_user == user_id:
				self.name_user = None
			return
		if not self.names_shown:
			return
		names = {}
		for participant in participants if isinstance(participants, list) else []:
			label = speaker_label(participant)
			for nc_sid in participant.get("sessionIds") or []:
				if isinstance(nc_sid, str):
					names[nc_sid] = label
		self.speaker_names = names

	def speaker_name(self, session_id: str) -> str | None:
		"""The display label for a signaling session in this room, if known."""
		for nc_sid, sid in list(self.nc_sid_map.items()):
			if sid == session_id:
				return self.speaker_names.get(nc_sid)
		return None

	async def close(self):
		async with self._shutdown_lock:
			await self._close_connection()

	async def _close_connection(self):  # noqa: C901
		if self.defunct.is_set():
			LOGGER.debug("SpreedClient is already defunct, skipping close", extra={
				"room_token": self.room_token,
				"tag": "client",
			})
			return

		self._closing = True
		if self._names_task and not self._names_task.done():
			self._names_task.cancel()
		self.speaker_names = {}
		if self._names_app is not None:
			names_app, self._names_app = self._names_app, None
			await close_client(names_app)

		if self._deferred_close_task and not self._deferred_close_task.done():
			LOGGER.debug("Cancelling deferred close task", extra={
				"room_token": self.room_token,
				"tag": "deferred_close",
			})
			self._deferred_close_task.cancel()
		self._deferred_close_task = None

		if self._reconnect_task and not self._reconnect_task.done():
			LOGGER.debug("Cancelling reconnect task", extra={
				"room_token": self.room_token,
				"tag": "reconnect",
			})
			self._reconnect_task.cancel()
		self._reconnect_task = None

		app_closing = self._monitor.cancelled() if self._monitor else False

		with suppress(Exception):
			if self._monitor and not self._monitor.done():
				LOGGER.debug("Cancelling monitor task", extra={
					"room_token": self.room_token,
					"tag": "monitor",
				})
				# Cancel the monitor task if it's still running
				self._monitor.cancel()
		self._monitor = None

		with suppress(Exception):
			LOGGER.debug("Shutting down all transcribers", extra={
				"room_token": self.room_token,
				"tag": "transcriber",
			})
			await asyncio.gather(*(transcriber.shutdown() for transcriber in list(self.transcribers.values())))
			async with self.transcriber_lock:
				self.transcribers.clear()

		with suppress(Exception):
			for pc in self.peer_connections.values():
				if pc.pc.connectionState != "closed" and pc.pc.connectionState != "failed":
					LOGGER.debug("Closing peer connection", extra={
						"session_id": pc.session_id,
						"room_token": self.room_token,
						"tag": "peer_connection",
					})
					with suppress(Exception):
						await pc.pc.close()
			async with self.peer_connection_lock:
				self.peer_connections.clear()
			for lease in self._track_leases:
				lease.release()
			self._track_leases.clear()
			self.resumeid = None
			self.sessionid = None

		with suppress(Exception):
			await asyncio.wait_for(self.transcript_queue.join(), 3)

		with suppress(Exception):
			if self._transcript_sender and not self._transcript_sender.done():
				LOGGER.debug("Cancelling transcript sender task", extra={
					"room_token": self.room_token,
					"tag": "transcript",
				})
				self._transcript_sender.cancel()
			self._transcript_sender = None

		with suppress(Exception):
			self.should_translate.clear()
			await self.meta_translator.shutdown()
			if self.translated_text_sender and not self.translated_text_sender.done():
				LOGGER.debug("Cancelling translated text sender task", extra={
					"room_token": self.room_token,
					"tag": "translate",
				})
				self.translated_text_sender.cancel()
			self.translated_text_sender = None

		while not self.transcript_queue.empty():
			with suppress(Exception):
				self.transcript_queue.get_nowait()

		while not self.translate_queue_input.empty():
			with suppress(Exception):
				self.translate_queue_input.get_nowait()

		while not self.translate_queue_output.empty():
			with suppress(Exception):
				self.translate_queue_output.get_nowait()

		with suppress(Exception):
			await self.send_bye()

		with suppress(Exception):
			if self._server and self._server.state == WsState.OPEN:
				LOGGER.info("Closing WebSocket connection for room", extra={
					"room_token": self.room_token,
					"tag": "connection",
				})
				# Close the WebSocket connection if it's still open
				await self._server.close()
			self._server = None

		self.defunct.set()
		if not app_closing and self.leave_call_cb:
			await self.leave_call_cb(self.room_token)
		self.leave_call_cb = None

	async def receive(self, timeout: int = 0) -> dict | None:
		if not self._server:
			LOGGER.debug("No server connection, cannot receive message", extra={
				"room_token": self.room_token,
				"tag": "receive",
			})
			return None

		# caller handles the exceptions
		if timeout > 0:
			received_msg = await asyncio.wait_for(self._server.recv(), timeout)
		else:
			received_msg = await self._server.recv()

		message = json.loads(received_msg)
		LOGGER.debug("Message received", extra={
			"recv_message": message,
			"room_token": self.room_token,
			"tag": "receive",
		})
		return message

	async def add_target(self, nc_session_id: str):
		async with self.target_lock:
			if nc_session_id not in self.nc_sid_map:
				# stash the NC session IDs until we receive the participants update
				self._nc_sid_wait_stash[nc_session_id] = None
				LOGGER.debug("HPB session ID corresponding to Nextcloud session ID '%s' not found, deferring add",
					extra={
						"nc_session_id": nc_session_id,
						"room_token": self.room_token,
						"tag": "target",
					})
				return

			self._nc_sid_wait_stash.pop(nc_session_id, None)
			session_id = self.nc_sid_map[nc_session_id]
			if session_id not in self.targets:
				self.targets[session_id] = Target()
				LOGGER.info("Added transcript target", extra={
					"session_id": session_id,
					"nc_session_id": nc_session_id,
					"targets": self.targets,
					"room_lang_id": self.room_lang_id,
					"room_token": self.room_token,
					"tag": "target",
				})
			else:
				LOGGER.info("Transcript target already exists", extra={
					"session_id": session_id,
					"nc_session_id": nc_session_id,
					"targets": self.targets,
					"room_lang_id": self.room_lang_id,
					"room_token": self.room_token,
					"tag": "target",
				})
			if self._deferred_close_task:
				self._deferred_close_task.cancel()
				self._deferred_close_task = None

	async def is_target(self, nc_session_id: str):
		"""Check if the given Nextcloud session ID corresponds to an active transcript target."""
		async with self.target_lock:
			return nc_session_id in self.nc_sid_map or nc_session_id in self._nc_sid_wait_stash

	async def remove_target(self, nc_session_id: str):
		async with self.target_lock:
			self._nc_sid_wait_stash.pop(nc_session_id, None)
			if nc_session_id not in self.nc_sid_map:
				LOGGER.info("HPB session ID corresponding to Nextcloud session ID '%s' not found",
					nc_session_id,
					extra={
						"nc_session_id": nc_session_id,
						"room_token": self.room_token,
						"tag": "target",
					},
				)
				return

			session_id = self.nc_sid_map[nc_session_id]
			if session_id in self.targets:
				LOGGER.info("Removed transcript target", extra={
					"session_id": session_id,
					"nc_session_id": nc_session_id,
					"targets": self.targets,
					"room_lang_id": self.room_lang_id,
					"room_token": self.room_token,
					"tag": "target",
				})
				del self.targets[session_id]
				if len(self.targets) == 0:
					if self._deferred_close_task:
						self._deferred_close_task.cancel()
					self._deferred_close_task = asyncio.create_task(self.maybe_leave_call())
			else:
				LOGGER.info("Transcript target does not exist", extra={
					"session_id": session_id,
					"nc_session_id": nc_session_id,
					"targets": self.targets,
					"room_lang_id": self.room_lang_id,
					"room_token": self.room_token,
					"tag": "target",
				})

	async def remove_target_hpb_sid(self, session_id: str):
		async with self.target_lock:
			if session_id in self.targets:
				LOGGER.info("Removed transcript target", extra={
					"session_id": session_id,
					"targets": self.targets,
					"room_lang_id": self.room_lang_id,
					"room_token": self.room_token,
					"tag": "target",
				})
				del self.targets[session_id]
				if len(self.targets) == 0:
					if self._deferred_close_task:
						self._deferred_close_task.cancel()
					self._deferred_close_task = asyncio.create_task(self.maybe_leave_call())
			else:
				LOGGER.info("Transcript target does not exist", extra={
					"session_id": session_id,
					"targets": self.targets,
					"room_lang_id": self.room_lang_id,
					"room_token": self.room_token,
					"tag": "target",
				})

	async def signalling_monitor(self):  # noqa: C901
		"""Monitor the signaling server for incoming messages."""
		while True:
			try:
				message = await self.receive()
			except WebSocketException as e:
				LOGGER.exception("HPB websocket error, reconnecting...", exc_info=e, extra={
					"room_token": self.room_token,
					"tag": "monitor",
				})
				if not self._reconnect_task or self._reconnect_task.done():
					self._reconnect_task = asyncio.create_task(
						self.connect(reconnect=ReconnectMethod.SHORT_RESUME),
						name=f"close-{self.room_token}"
					)
				return
			except asyncio.CancelledError:
				LOGGER.debug("Signalling monitor task cancelled", extra={
					"room_token": self.room_token,
					"tag": "monitor",
				})
				if not self._closing and not self._close_task:
					self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
				raise
			except Exception as e:
				LOGGER.exception("Unexpected error in signalling monitor", exc_info=e, extra={
					"room_token": self.room_token,
					"tag": "monitor",
				})
				if not self._close_task:
					self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
				break

			if message is None:
				LOGGER.error("No signaling connection left to read from, closing", extra={
					"room_token": self.room_token,
					"tag": "monitor",
				})
				if not self._close_task:
					self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
				return

			try:
				keep_monitoring = await self._dispatch_message(message)
			except asyncio.CancelledError:
				raise
			except Exception as e:
				LOGGER.exception("Error handling signaling message, continuing", exc_info=e, extra={
					"room_token": self.room_token,
					"recv_message": message,
					"tag": "monitor",
				})
				continue
			if not keep_monitoring:
				return

	async def _dispatch_message(self, message: dict) -> bool:  # noqa: C901
		"""Handle one signaling message; a False return stops the monitor."""
		if message.get("type") == "error":
			LOGGER.error(
				"Error message received: %s\nDetails: %s",
				message.get("error", {}).get("message"),
				message.get("error", {}).get("details"),
				extra={
					"room_token": self.room_token,
					"recv_message": message,
					"tag": "monitor",
				},
			)
			if message.get("error", {}).get("code") == "processing_failed":
				# this is most probably related to a transcript reception failure on HPB side
				# we can try to continue
				return True
			if message.get("error", {}).get("code") == "client_not_found":
				# "No MCU client found to send message to."
				# transcript sent to a participant who is not in the call anymore
				return True
			if message.get("error", {}).get("code") == "already_joined":
				# the session is still joined to the room, e.g. after a short
				# resume; the membership is intact, so nothing to tear down
				return True

			# only close if the error is not recoverable
			if not self._close_task:
				self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
			return False

		if (
			message.get("type") == "event"
			and message["event"].get("target") == "room"
			and message["event"].get("type") == "leave"
		):
			had_participant = False
			for left_sid in message["event"].get("leave", []):
				async with self.transcriber_lock:
					transcriber = self.transcribers.pop(left_sid, None)
				if transcriber is not None:
					had_participant = True
					await transcriber.shutdown()
				if left_sid in self.targets:
					had_participant = True
				await self.remove_target_hpb_sid(left_sid)
				async with self.peer_connection_lock:
					peer = self.peer_connections.pop(left_sid, None)
					self._offer_requested.pop(left_sid, None)
					self._refused_tracks.discard(left_sid)
					self._video_only_sids.discard(left_sid)
				if peer is not None:
					had_participant = True
					with suppress(Exception):
						await peer.pc.close()
				async with self.target_lock:
					for nc_sid, sid in list(self.nc_sid_map.items()):
						if sid == left_sid:
							had_participant = True
							del self.nc_sid_map[nc_sid]
			if had_participant and not self.peer_connections and not self.targets:
				if not self._close_task:
					self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
				return False
			return True

		if (
			message["type"] == "event"
			and message["event"]["target"] == "participants"
			and message["event"]["type"] == "update"
		):
			LOGGER.info("Participants update received", extra={
				"room_token": self.room_token,
				"recv_message": message,
				"tag": "participants",
			})

			if message["event"]["update"].get("all") and message["event"]["update"].get("incall") == 0:
				LOGGER.info("Call ended for everyone, closing connection", extra={
					"room_token": self.room_token,
					"recv_message": message,
					"tag": "participants",
				})
				if not self._close_task:
					self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
				return False

			users_update = message["event"]["update"].get("users", [])
			if not users_update:
				return True

			for user_desc in users_update:
				if user_desc.get("internal", False):
					continue

				in_call = user_desc.get("inCall")
				if in_call is None:
					# Session present in the room without call state: neither a
					# join nor a leave, so change nothing for it.
					LOGGER.debug("Participants update entry without inCall flags, ignoring", extra={
						"user_desc": user_desc,
						"room_token": self.room_token,
						"tag": "participants",
					})
					continue

				if not in_call & CallFlag.IN_CALL:
					LOGGER.info("User disconnected", extra={
						"user_desc": user_desc,
						"room_token": self.room_token,
						"tag": "participants",
					})
					# the transcription should automatically stop when the audio track is closed
					# cleaning it up in this class
					async with self.transcriber_lock:
						if user_desc["sessionId"] in self.transcribers:
							await self.transcribers[user_desc["sessionId"]].shutdown()
							del self.transcribers[user_desc["sessionId"]]
					await self.remove_target_hpb_sid(user_desc["sessionId"])
					async with self.peer_connection_lock:
						peer = self.peer_connections.pop(user_desc["sessionId"], None)
						self._offer_requested.pop(user_desc["sessionId"], None)
						self._refused_tracks.discard(user_desc["sessionId"])
						self._video_only_sids.discard(user_desc["sessionId"])
					if peer is not None:
						with suppress(Exception):
							await peer.pc.close()
					async with self.target_lock:
						# "nextcloudSessionId" may not be present in the user_desc in call disconnects
						self.nc_sid_map.pop(user_desc.get("nextcloudSessionId", ""), None)
					continue

				# user connected, keep the actor Talk reports for the session
				self.note_actor(user_desc)
				# and a map of Nextcloud session IDs to HPB session IDs
				if user_desc.get("nextcloudSessionId") not in self.speaker_names:
					self.refresh_names()
				# A participant not yet mapped is a fresh join — note it on the
				# timeline (computed before the assignment below).
				nc_sid = user_desc.get("nextcloudSessionId")
				newly_joined = bool(nc_sid) and nc_sid not in self.nc_sid_map
				async with self.target_lock:
					# not sure why a KeyError is hit when the monitor task is cancelled,
					# adding a guard to prevent error logs
					if "nextcloudSessionId" in user_desc:
						# todo: get the userid for the session ids and maintain a map in "sid_translation_lang_map"
						# todo: use the ownerId of the room for the OCP translations, using talk api, or something.
						self.nc_sid_map[user_desc["nextcloudSessionId"]] = user_desc["sessionId"]
				if newly_joined:
					self.record_join(user_desc)

				# if this is one of the deferred targets, add it to the targets
				if (user_desc.get("nextcloudSessionId") in self._nc_sid_wait_stash):
					LOGGER.debug("Adding one of the deferred targets to the target dict", extra={
						"nc_session_id": user_desc["nextcloudSessionId"],
						"session_id": user_desc["sessionId"],
						"room_token": self.room_token,
						"tag": "target",
					})
					await self.add_target(user_desc["nextcloudSessionId"])

				# Subscribe on the in-call bit alone, like Go Cassini (D-365):
				# Talk's media bits can be stale (Nov 25: a device switch left
				# WITH_AUDIO off while audio flowed to Janus). Audio is requested
				# explicitly in the offer request instead.
				if in_call & CallFlag.WITH_AUDIO:
					# The flags claim audio again: worth asking a publisher that
					# previously offered none.
					self._video_only_sids.discard(user_desc["sessionId"])
				if user_desc["sessionId"] in self._video_only_sids:
					LOGGER.debug("Known video-only publisher, not requesting an offer", extra={
						"user_desc": user_desc,
						"room_token": self.room_token,
						"tag": "participants",
					})
					continue
				if in_call & CallFlag.IN_CALL:
					LOGGER.info("User in call, requesting audio", extra={
						"user_desc": user_desc,
						"room_token": self.room_token,
						"tag": "participants",
					})
					async with self.peer_connection_lock:
						if (
							user_desc["sessionId"] in self.peer_connections
							and self.peer_connections[user_desc["sessionId"]].pc.connectionState != "closed"
							and self.peer_connections[user_desc["sessionId"]].pc.connectionState != "failed"
						):
							LOGGER.info("Peer connection for user already exists, skipping offer request", extra={
								"user_desc": user_desc,
								"room_token": self.room_token,
								"tag": "participants",
							})
							continue
						last_request = self._offer_requested.get(user_desc["sessionId"])
						if (
							last_request is not None
							and time.monotonic() - last_request < OFFER_REQUEST_COOLDOWN
						):
							LOGGER.info("Offer request already in flight, skipping duplicate", extra={
								"user_desc": user_desc,
								"room_token": self.room_token,
								"tag": "participants",
							})
							continue
						self._offer_requested[user_desc["sessionId"]] = time.monotonic()
					await self.send_offer_request(user_desc["sessionId"])
					continue

			# Optional internal publishers are not human participants. Keep our
			# own session for the existing last-user-left comparison.
			users_update = [user for user in users_update
				if not user.get("internal", False) or user.get("sessionId") == self.sessionid]
			# the last user just left the call; only this caption client is left
			if (len(users_update) == 2):
				if (
					users_update[0].get("sessionId") != self.sessionid
					and users_update[1].get("sessionId") != self.sessionid
				):
					# false alarm, we are not the only one left
					return True

				# if we are the only one left, close the connection
				transcriber_index = 0 if users_update[0].get("sessionId") == self.sessionid else 1
				if (
					users_update[transcriber_index].get("inCall", 0) & CallFlag.IN_CALL
					and "inCall" in users_update[transcriber_index^1]
					and not users_update[transcriber_index^1]["inCall"] & CallFlag.IN_CALL
				):
					LOGGER.info("Last user left the call, closing connection", extra={
						"room_token": self.room_token,
						"transcriber_session_id": users_update[transcriber_index].get("sessionId"),
						"tag": "participants",
					})
					if not self._close_task:
						self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
					return False

		if message["type"] == "message" and message["message"]["data"]["type"] == "offer":
			# Only "video" offers carry the audio we caption. HPB pushes
			# unsolicited "screen" offers to every participant on a screen share.
			if message["message"]["data"].get("roomType", "video") != "video":
				LOGGER.debug("Ignoring offer for non-video room type", extra={
					"recv_message": message,
					"room_token": self.room_token,
					"tag": "offer",
				})
				return True
			LOGGER.debug("Received offer message", extra={
				"recv_message": message,
				"room_token": self.room_token,
				"tag": "offer",
			})
			await self.handle_offer(message)
			return True

		if message["type"] == "message" and message["message"]["data"]["type"] == "candidate":
			if message["message"]["data"].get("roomType", "video") != "video":
				LOGGER.debug("Ignoring candidate for non-video room type", extra={
					"recv_message": message,
					"room_token": self.room_token,
					"tag": "candidate",
				})
				return True
			LOGGER.debug("Received candidate message", extra={
				"recv_message": message,
				"peer_session_id": message["message"]["sender"]["sessionid"],
				"room_token": self.room_token,
				"tag": "candidate",
			})
			candidate = candidate_from_sdp(message["message"]["data"]["payload"]["candidate"]["candidate"])
			candidate.sdpMid = message["message"]["data"]["payload"]["candidate"]["sdpMid"]
			candidate.sdpMLineIndex = message["message"]["data"]["payload"]["candidate"]["sdpMLineIndex"]
			async with self.peer_connection_lock:
				if message["message"]["sender"]["sessionid"] not in self.peer_connections:
					return True
				await self.peer_connections[message["message"]["sender"]["sessionid"]].pc.addIceCandidate(candidate)
			return True

		if message["type"] == "bye":
			LOGGER.info("Received bye message, closing connection", extra={
				"room_token": self.room_token,
				"recv_message": message,
				"tag": "bye",
			})
			if not self._close_task:
				self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
		return True

	async def maybe_leave_call(self):
		"""Leave the call if there are no targets."""
		LOGGER.debug("Waiting to leave call if there are no targets", extra={
			"room_token": self.room_token,
			"tag": "maybe_leave_call",
		})
		await asyncio.sleep(CALL_LEAVE_TIMEOUT)

		if self.defunct.is_set():
			LOGGER.debug("SpreedClient is already defunct, clearing deferred close task and returning", extra={
				"room_token": self.room_token,
				"tag": "maybe_leave_call",
			})
			self._deferred_close_task = None
			return

		async with self.target_lock:
			len_targets = len(self.targets)
		if (
			len_targets == 0
			and not (self.should_translate.is_set() and await self.meta_translator.is_translating())
		):
			LOGGER.warning("No transcript/translation receivers for %s secs, leaving the call",
				CALL_LEAVE_TIMEOUT,
				extra={
					"room_token": self.room_token,
					"tag": "maybe_leave_call",
				}
			)
			if not self._close_task:
				self._close_task = asyncio.create_task(self.close(), name=f"close-{self.room_token}")
		self._deferred_close_task = None

	async def handle_offer(self, message):  # noqa: C901
		"""Handle incoming offer messages."""
		spkr_sid = message["message"]["sender"]["sessionid"]
		async with self.peer_connection_lock:
			self._offer_requested.pop(spkr_sid, None)
			if self._closing or self.defunct.is_set() or self._close_task or spkr_sid in self._accepting_offers:
				return
			if (
				spkr_sid in self.peer_connections
				and self.peer_connections[spkr_sid].pc.connectionState != "closed"
				and self.peer_connections[spkr_sid].pc.connectionState != "failed"
			):
				LOGGER.debug("Peer connection for user already exists, skipping offer request", extra={
					"session_id": spkr_sid,
					"room_token": self.room_token,
					"tag": "participants",
				})
				return

		lease = None
		if self.admission:
			try:
				lease = self.admission.reserve_track()
				self._track_leases.add(lease)
				self._refused_tracks.discard(spkr_sid)
			except TrackBudgetFull:
				# Only this participant goes without captions; the room and its speakers keep theirs.
				if spkr_sid not in self._refused_tracks:
					self._refused_tracks.add(spkr_sid)
					LOGGER.warning("Caption track budget reached; no captions for this participant until a track frees", extra={
						"session_id": spkr_sid,
						"room_token": self.room_token,
						"tag": "participants",
					})
				return
			except ResourceRefused:
				if not self._close_task:
					self._close_task = asyncio.create_task(self.close())
				return
		self._accepting_offers.add(spkr_sid)
		try:
			# One admitted track must never allocate several decoders.
			sdp = message["message"]["data"]["payload"]["sdp"]
			audio_tracks = sum(line.startswith("m=audio ") for line in sdp.splitlines())
			if audio_tracks == 0:
				# A publisher with no audio to caption. Remember it so
				# participants updates stop re-requesting offers from it.
				self._video_only_sids.add(spkr_sid)
				LOGGER.info("Offer carries no audio track, ignoring publisher", extra={
					"session_id": spkr_sid,
					"room_token": self.room_token,
					"tag": "offer",
				})
				if lease:
					lease.release()
					self._track_leases.discard(lease)
				return
			if audio_tracks != 1:
				raise ValueError("Exactly one audio track is supported per offer")
			await self._accept_offer(message, spkr_sid, lease)
		except BaseException:
			if lease:
				lease.release()
				self._track_leases.discard(lease)
			peer = self.peer_connections.pop(spkr_sid, None)
			if peer:
				await peer.pc.close()
			raise
		finally:
			self._accepting_offers.discard(spkr_sid)

	def retry_refused_tracks(self):
		"""A caption track lease freed: ask each participant refused one to offer again."""
		if self._closing or self.defunct.is_set() or self._close_task or not self._refused_tracks:
			return
		for sid in list(self._refused_tracks):
			if sid not in self.peer_connections and sid not in self._accepting_offers:
				self._offer_requested[sid] = time.monotonic()
				task = asyncio.create_task(self.send_offer_request(sid))
				self._offer_retries.add(task)
				task.add_done_callback(self._offer_retries.discard)

	async def _accept_offer(self, message, spkr_sid, lease):
		ice_servers = []
		for stunserver in self.hpb_settings.stunservers:
			ice_servers.append(
				RTCIceServer(urls=stunserver.urls)
			)
		for turnserver in self.hpb_settings.turnservers:
			ice_servers.append(
				RTCIceServer(
					urls=turnserver.urls,
					username=turnserver.username,
					credential=turnserver.credential,
				)
			)
		rtc_config = RTCConfiguration(iceServers=ice_servers)
		pc = RTCPeerConnection(configuration=rtc_config)
		self.peer_connections[spkr_sid] = PeerConnection(session_id=spkr_sid, pc=pc)
		weakself = weakref.ref(self)

		@pc.on("connectionstatechange")
		async def on_connectionstatechange():
			if lease and pc.connectionState in ("closed", "failed"):
				lease.release()
				if weakself():
					weakself()._track_leases.discard(lease)
			LOGGER.info("Peer connection state changed", extra={
				"session_id": spkr_sid,
				"connection_state": pc.connectionState,
				"room_token": weakself().room_token if weakself() else None,
				"tag": "peer_connection",
			})

			client = weakself()
			if not client:
				LOGGER.error("SpreedClient instance is gone, cannot handle connection state change", extra={
					"session_id": spkr_sid,
					"connection_state": pc.connectionState,
					"room_token": None,
					"tag": "peer_connection",
				})
				return

			if pc.connectionState in ("failed", "closed"):
				if pc.connectionState == "failed":
					await pc.close()
					LOGGER.warning("Peer connection state for '%s' is '%s'", spkr_sid, pc.connectionState, extra={
						"session_id": spkr_sid,
						"connection_state": pc.connectionState,
						"room_token": client.room_token,
						"tag": "peer_connection",
					})
				if not client._closing:
					async with client.peer_connection_lock:
						current = client.peer_connections.get(spkr_sid)
						if current is not None and current.pc is pc:
							del client.peer_connections[spkr_sid]
						client._offer_requested.pop(spkr_sid, None)
					async with client.transcriber_lock:
						transcriber = client.transcribers.pop(spkr_sid, None)
					if transcriber is not None:
						with suppress(Exception):
							await transcriber.shutdown()

		pc.addTransceiver("audio", direction="recvonly")
		@pc.on("track")
		async def on_track(track):
			if track.kind == "audio":
				LOGGER.debug("Receiving %s track from %s", track.kind, spkr_sid, extra={
					"session_id": spkr_sid,
					"room_token": weakself().room_token if weakself() else None,
					"tag": "track",
				})

				if not weakself():
					LOGGER.error("SpreedClient instance is gone, cannot handle track", extra={
						"session_id": spkr_sid,
						"room_token": None,
						"tag": "track",
					})
					return

				stream = AudioStream(track)
				async with weakself().transcriber_lock:
					weakself().transcribers[spkr_sid] = create_transcriber(
						spkr_sid,
						weakself().room_lang_id,
						weakself().transcript_queue,
						weakself().should_translate,
						weakself().translate_queue_input,
					)

					try:
						await weakself().transcribers[spkr_sid].connect()
						await weakself().transcribers[spkr_sid].start(stream=stream)
					except Exception:
						LOGGER.exception("Could not start caption stream.",
							extra={

								"session_id": spkr_sid,
								"room_token": weakself().room_token,
								"tag": "vosk",
							},
						)
						if not weakself()._close_task:
							weakself()._close_task = asyncio.create_task(
								weakself().close(),
								name=f"close-{weakself().room_token}",
							)
						return

					LOGGER.info(
						"Started transcriber for %s in %s",
						spkr_sid,
						LANGUAGE_MAP.get(weakself().room_lang_id).name,
						extra={
							"session_id": spkr_sid,
							"room_lang_id": weakself().room_lang_id,
							"room_token": weakself().room_token,
							"tag": "transcriber",
						},
					)

		await pc.setRemoteDescription(
			RTCSessionDescription(type="offer", sdp=message["message"]["data"]["payload"]["sdp"])
		)

		# Reject video in offers that include both media kinds. Captions need
		# audio only; unconsumed video tracks would otherwise waste memory/CPU.
		for transceiver in pc.getTransceivers():
			if transceiver.kind == "video":
				transceiver.direction = "inactive"

		answer = await pc.createAnswer()
		await pc.setLocalDescription(answer)
		await self.send_offer_answer(
			message["message"]["data"]["from"],
			message["message"]["data"]["sid"],
			answer.sdp,
		)
		LOGGER.debug("Sent answer for offer from %s", spkr_sid, extra={
			"session_id": spkr_sid,
			"answer": answer,
			"room_token": self.room_token,
			"tag": "offer",
		})

		# @pc.on("icecandidate") may not work as well so we wait for the gathering to complete
		# https://github.com/aiortc/aiortc/issues/1344
		waited_for = 0
		while pc.iceGatheringState != "complete" and waited_for <= ICE_GATHERING_TIMEOUT:
			await asyncio.sleep(0.2)
			waited_for += 0.2

		if waited_for > ICE_GATHERING_TIMEOUT and pc.iceGatheringState != "complete":
			LOGGER.warning("Timed out waiting for ice gathering to complete, continuing with the peer connection still")

		local_sdp = pc.localDescription.sdp
		LOGGER.debug("Local SDP for %s:", spkr_sid, extra={
			"session_id": spkr_sid,
			"room_token": self.room_token,
			"local_sdp": local_sdp,
			"tag": "offer",
		})

		candidates = []
		for line in local_sdp.splitlines():
			if line.startswith("a=candidate:"):
				candidates.append(line[2:])
				await self.send_candidate(
					message["message"]["sender"]["sessionid"],
					message["message"]["data"]["sid"],
					line[2:],
				)

		LOGGER.info("Sent candidates to the peer", extra={ "candidates": candidates })

	async def set_language(self, lang_id: str):
		excs = []
		async with self.transcriber_lock:
			transcribers = list(self.transcribers.values())
		try:
			for transcriber in transcribers:
				await transcriber.set_language(lang_id)
		except Exception as e:
			excs.append(e)
		if len(excs) > 1:
			LOGGER.error("Failed to set language for multiple transcribers", extra={
				"lang_id": lang_id,
				"room_token": self.room_token,
				"excs": excs,
				"tag": "transcriber",
			})
			raise VoskException(
				f"Failed to set language for multiple transcribers, first of which is: {excs[0]}",
				retcode=500,
			)
		if len(excs) == 1:
			raise VoskException(f"Failed to set language for one transcriber: {excs[0]}", retcode=500)
		self.room_lang_id = lang_id

	async def transcipt_queue_consumer(self):
		"""Deliver captions and acknowledge queue entries so close can flush."""
		while True:
			transcript = await self.transcript_queue.get()
			try:
				await asyncio.wait_for(self.send_transcript(transcript), SEND_TIMEOUT)
			except asyncio.CancelledError:
				raise
			except Exception:
				LOGGER.warning("Could not deliver a caption to Talk")
			finally:
				self.transcript_queue.task_done()

	async def set_target_language(self, nc_session_id: str, target_lang_id: str, new_call: bool = False):
		"""
		Raises
		------
			TranslateFatalException: If a fatal error occurs and all translators should be removed
			TranslateLangPairException: If the language pair is not supported
			TranslateException: If any other translation error occurs
			TranscriptTargetNotFoundException: If the transcript target is not found and new_call is False
		"""  # noqa

		if target_lang_id == self.room_lang_id:
			LOGGER.debug("Target language is the same as the original language, doing nothing", extra={
				"nc_session_id": nc_session_id,
				"target_lang_id": target_lang_id,
				"original_lang_id": self.room_lang_id,
				"room_token": self.room_token,
				"tag": "translate",
			})
			raise TranslateLangPairException(
				f"Target language '{target_lang_id}' is the same as the original language '{self.room_lang_id}'",
			)

		if (
			not new_call
			and not await self.is_target(nc_session_id)
			and not await self.meta_translator.is_translation_target(nc_session_id)
		):
			raise TranscriptTargetNotFoundException(
				f"Transcript target with Nextcloud session ID '{nc_session_id}' not found."
				" Transcription must be enabled for the target before setting the translation language.",
			)

		if not await self.meta_translator.is_target_lang_supported(target_lang_id):
			raise TranslateLangPairException(
				f"Target language '{target_lang_id}' is not supported",
			)

		await self.meta_translator.add_translator(target_lang_id, nc_session_id)
		# prevent original language transcripts from being sent to this target
		await self.remove_target(nc_session_id)

	async def remove_translation(self, nc_session_id: str, add_target_back: bool = False):
		await self.meta_translator.remove_translator(nc_session_id)
		if add_target_back:
			# add the target back to receive original language transcripts
			await self.add_target(nc_session_id)

	async def translated_text_consumer(self):
		"""Consume translated text segments from the queue and send them to the server."""
		LOGGER.debug("Starting the translated text queue consumer", extra={
			"room_token": self.room_token,
			"tag": "translate",
		})
		timeout = SEND_TIMEOUT
		timeout_count = 0
		while True:
			try:
				segment: TranslateInputOutput = await self.translate_queue_output.get()  # type: ignore[annotation-unchecked]

				await asyncio.wait_for(
					self.send_translated_text(segment),
					timeout=timeout,
				)
				timeout_count -= 1 if timeout_count > 0 else 0
				if timeout_count == 0 and timeout > SEND_TIMEOUT:
					timeout = max(SEND_TIMEOUT, int(timeout / TIMEOUT_INCREASE_FACTOR))
					LOGGER.debug("Decreased translated text send timeout to %d seconds", timeout, extra={
						"origin_language": segment.origin_language,
						"target_language": segment.target_language,
						"speaker_session_id": segment.speaker_session_id,
						"room_token": self.room_token,
						"tag": "translate",
					})
			except TimeoutError:
				LOGGER.debug("Timeout while sending a translated text", extra={
					"origin_language": segment.origin_language,
					"target_language": segment.target_language,
					"speaker_session_id": segment.speaker_session_id,
					"room_token": self.room_token,
					"tag": "translate",
				})

				if timeout > MAX_TRANSLATION_SEND_TIMEOUT:
					LOGGER.warning("Translation timeout too high (%d seconds), not increasing further", timeout, extra={
						"origin_language": segment.origin_language,
						"target_language": segment.target_language,
						"speaker_session_id": segment.speaker_session_id,
						"room_token": self.room_token,
						"tag": "translate",
					})
					continue

				timeout_count += 1
				if timeout_count >= 5:
					timeout = int(timeout * TIMEOUT_INCREASE_FACTOR)
					LOGGER.error("Multiple timeouts while sending translated texts, increasing to %d", timeout, extra={
						"origin_language": segment.origin_language,
						"target_language": segment.target_language,
						"speaker_session_id": segment.speaker_session_id,
						"room_token": self.room_token,
						"tag": "translate",
					})
					timeout_count = 0
				continue

			except asyncio.CancelledError:
				LOGGER.debug("Translated text consumer task cancelled", extra={
					"room_token": self.room_token,
					"tag": "translate",
				})
				raise
			except Exception as e:
				LOGGER.exception("Error while sending a translated text", exc_info=e, extra={
					"origin_language": segment.origin_language,
					"target_language": segment.target_language,
					"speaker_session_id": segment.speaker_session_id,
					"room_token": self.room_token,
					"tag": "translate",
				})
				continue
