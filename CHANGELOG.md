# Changelog

All notable user-facing changes to Zirmeto Live will be documented in this file.

This project follows semantic versioning for Nextcloud App Store releases. The
version in the manifest (`appinfo/info.xml`), its Docker image tag,
`pyproject.toml`, `zirmeto_live/__init__.py` and the release archive must
match; `scripts/check_manifest.py` checks it.

## [Unreleased]

Unreleased changes are collected as fragments in `changelog.d/`. Versioned
sections below are script-managed: `scripts/fold-changelog.sh` (run by
`scripts/prepare-release.sh`) folds those fragments into this file under the new
version and removes the consumed fragments. Edit released sections only to fix
mistakes; add new entries as fragments. See [`docs/release.md`](docs/release.md).

Versions before the first one listed here were internal builds, deployed by
hand and never published.
## [0.12.0] - 2026-12-18

### Added
- First release on the Nextcloud App Store. What Zirmeto Live does is listed under 0.12.0-alpha.1.

## [0.12.0-alpha.1] - 2026-12-18

### Added
- First public release. Earlier versions were internal builds; this entry sums up what they built.
- Live captions for Nextcloud Talk calls, recognised on your own server. Each speaker's words appear under their Talk name, and a participant who reloads or rejoins the call stays one speaker. Audio and captions stay on your infrastructure, and nothing is saved once a call's captions end.
- A transcript panel beside the call, opened from a bookmark. It starts captions, lets you scroll back, and shows people who join late what was said before they arrived. While captions can't start yet, it keeps trying and shows the server's reason. It needs a Nextcloud login; guests can't use it.
- A **Zirmeto Live** entry in Nextcloud's app menu. Every logged-in user picks up the "Live transcript" bookmark there, with a picture for each step. Administrators also see what is left to set up after installation and, once captions are ready, links to the settings and diagnostics pages.
- A choice of speech engine for the whole server. Whistle is bundled, runs on a CPU and recognises English, German, French, Spanish, Italian, Dutch and Polish. Three more accurate engines are downloaded when an administrator chooses one: Nemotron English, Nemotron Multilingual (34 languages) and Cohere Transcribe 2 Nano (14 languages, with punctuation). On our English meetings they make 8.6%, 12.8% and 5.3% word errors, against 19% for Whistle.
- An administrator settings page: a guide and comparison table for choosing an engine, download and switch progress, model removal, licenses, the live speaker count and an on-demand capacity measurement.
- A **Talk connection** section on the settings page for the HPB internal secret and an optional HPB URL override, with a check that the HPB accepts the secret. Nextcloud 34 and later install App Store ExApps without asking for deploy options, so the secret is entered here after installation. A value set in deploy options takes precedence.
- An administrator diagnostics page with live server and caption metrics.
- Protection for the call under load. Without container limits, Zirmeto Live sizes itself from a default budget (at most 4 CPUs and the engine's recommended memory, each capped at half the host), so an App Store install works without `docker update`. Limits an administrator sets win, and kernel-enforced limits remain the stronger protection. An engine that would not fit is refused, and the settings page says why and shows a `docker update` that fits the host: Whistle needs 3 CPUs and Nemotron 2, and Whistle is refused on a host with fewer than six cores and no CPU limit. After an out-of-memory kill or repeated engine crashes Zirmeto Live waits and recovers by itself. Per-speaker admission from live caption lag and memory headroom is measured and reported, but not yet enforced.
- Captions are refused, with a message saying why, while Talk's call end-to-end encryption is on: an end-to-end encrypted call reaches the server still encrypted, so there is nothing it can hear.
- Talk's caption provider API, answered as Nextcloud's `live_transcription` app answers it: the same routes, status codes and error messages. The translation routes say that Zirmeto Live does not translate, and `auto` is the one added language.
- The call history of the provider contract proposed in nextcloud/spreed#20400: `GET /api/v1/call/history`, announced as `live_transcription_history` in `/capabilities`. Captions and history entries name their speaker with Talk's actor (`actorType` and `actorId`).
- Routes that stand in for Talk while Talk cannot call this app id (nextcloud/spreed#20296): `/mock_talk_proxy/live-transcription/{token}` to start and stop captions, and its `/history` to read the call history. They make Talk's checks, then ask the native API what Talk would ask. The transcript panel uses them.
- App Store packaging: a signed store archive and a container image for amd64 and arm64.
- `docs/known-limitations.md`: what Zirmeto Live does not do, or does only partly.

