<img src="img/logo.svg" alt="" width="72" height="72">

# Zirmeto Live

> [!NOTE]
> Zirmeto Live was previously called **Cassini Live**.

Zirmeto Live adds live captions to Nextcloud Talk calls. Open the **Live transcript** tab to follow each speaker by name, including yourself. Speech recognition runs on your server, on the CPU.

![Four participants in a Talk call with speaker names, caption text and a “You joined here” divider in the right sidebar](img/screenshots/01-talk-transcript-panel.png)

**Joining late?** Scroll above “You joined here” to read recent lines from the current call. Zirmeto Live keeps a bounded history in memory and clears it when the call’s caption session ends. It processes the call’s available audio tracks and writes neither audio nor transcripts to disk. [Privacy details](docs/privacy.md)

## Getting captions on Nextcloud 33, 34 and 35

Zirmeto Live declares support for all three versions. On each, Talk’s **Show captions** button calls Nextcloud’s own `live_transcription` app. To use Zirmeto Live under its own app ID, signed-in participants start captions with a bookmarklet. Guests cannot open the panel. The project has verified captions in a Nextcloud 34 browser call. Test coverage across all three versions is incomplete. [App manifest](appinfo/info.xml) · [Verification](docs/verification.md) · [Known limitations](docs/known-limitations.md)

1. **Once per browser**, open **Zirmeto Live** in Nextcloud’s app menu. Drag **Live transcript** to the bookmarks bar. On a phone or tablet, use the page’s copy option and paste the address into a bookmark.
2. **In a Talk call**, click the bookmark. It opens the transcript in Talk’s right sidebar and starts captions for you.

**When can users skip the bookmarklet?**

- **For live captions**, the Talk team’s open PR would let an administrator set `live_transcription_app_id` to `zirmeto_live`. Participants could then click **Show captions** in Talk. As of 19 November 2026, the PR carries the **Next Patch (35)** milestone. A Nextcloud 36 harness is testing the proposed change. End-to-end confirmation and a release date are pending. [Provider request](https://github.com/nextcloud/spreed/issues/20296) · [Talk’s implementation PR](https://github.com/nextcloud/spreed/pull/20369)
- **For scrollable history**, the bookmarklet opens Zirmeto Live’s sidebar today. We’ve separately proposed a native Talk sidebar so participants could also catch up there. [Talk transcript history proposal](https://github.com/nextcloud/spreed/issues/20400)

## Deploying Zirmeto Live

Install the `zirmeto_live` external app from a checkout while the first App Store release is in preparation. [Installation guide](docs/install.md#from-a-checkout) · [App Store release status](docs/appstore-checklist.md)

| What to check | What your installation needs or provides |
| --- | --- |
| Talk connection | Working calls through Talk’s High-performance backend (HPB), its internal secret, and AppAPI with a Docker deploy daemon. |
| Host limits | Linux with cgroup v2. CPU, memory and process limits on the container are advised, with swap disabled. Without them Zirmeto Live keeps to a default budget of at most half the host. |
| Speech recognition | Whistle is bundled and runs offline. Allow about 2 GiB of container memory. It captions English, German, French, Spanish, Italian, Dutch and Polish in the spoken language. |
| Engine choice | Administrators select one engine for the server. Optional Nemotron English and Nemotron Multilingual models download on demand and need at least 2.25 GiB of container memory. [Engine comparison](docs/install.md#choose-a-speech-engine) |
| Operations | Administrators can measure simultaneous-speaker capacity and inspect caption lag and resource use during a call. [Capacity](docs/capacity.md) · [Live diagnostics](docs/diagnostics-page.md) |

## Architecture at a glance

![Three zones: browser, Nextcloud server and the Zirmeto Live container. The transcript sidebar starts captions through AppAPI and a temporary Talk proxy; the caption provider API joins the call. Talk's HPB sends WebRTC audio per speaker to the room manager, Silero VAD gates speech segments into Whistle or Nemotron, and caption text returns through the HPB to every participant. The API reads the in-memory call history for catch-up.](img/architecture.svg)

| Follow the code | Entry points |
| --- | --- |
| Start a caption session | The temporary proxy verifies the user’s call session, then sends the same HTTP start or stop request Talk would send to the native provider API. The room manager owns the signalling connection and subscriptions. [Proxy](zirmeto_live/mock_talk_proxy.py) · [API](zirmeto_live/app.py) · [Room manager](zirmeto_live/service.py) |
| Turn speech into text | The Talk client receives one audio track per speaker. The transcriber gates speech and feeds bounded audio queues to a pool of Whistle worker processes or one shared Nemotron process with a stream per speaker. [Talk transport](zirmeto_live/talk/) · [Transcriber](zirmeto_live/transcriber.py) · [Whistle pool](zirmeto_live/pool.py) · [Nemotron host](zirmeto_live/engine_host.py) |
| Render the transcript | The sidebar merges live HPB messages with finalized lines from the history endpoint, read through the temporary Talk proxy as Talk would pass it on. Shared sequence numbers let it fill gaps and catch up late joiners without duplicating lines, and Talk's actor on each line keeps a speaker who rejoins one speaker. [Panel code](ui/src/) · [UI design and tests](ui/README.md) |

[Architecture details](docs/architecture.md) · [Load and recovery](docs/capacity.md)

## Development

With Python 3.12 and uv, run the backend checks from the repository root:

~~~sh
uv sync --frozen
uv run python scripts/prepare_vad.py
uv run pytest -m 'not integration'
~~~

For recognition tests with real speech, run `uv run python scripts/prepare_model.py`, then `uv run pytest`. Both preparation scripts download from `dist.gocassini.com`. Rerun the same command to resume an interrupted download.

To exercise the full path in a Talk browser call, use the [development harness](docs/dev-harness.md). To inspect panel output from a recorded meeting, use the [replay viewer](docs/replay.md).

This project is substantially AI-assisted. [Verification record](docs/verification.md) · [Changelog](CHANGELOG.md) · [Release guide](docs/release.md) · [Third-party notices](NOTICE.md) · [AGPL-3.0-or-later](LICENSE)
