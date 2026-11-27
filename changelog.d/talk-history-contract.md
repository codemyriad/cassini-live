### Added
- The history route of the provider contract proposed in nextcloud/spreed#20400: `GET /api/v1/call/history?roomToken=&since=`, announced as `live_transcription_history` in `/capabilities`. It is a native route that Talk calls server to server after its own checks, and it serves the same per-call history as the panel's `/history`.
