### Changed
- `GET /capabilities` answers under the app's own id (`cassini_live` from the App Store) instead of always under `live_transcription`. Talk reads a provider's capabilities under the id of the app it is configured to ask (nextcloud/spreed#20517); under the old key it rejects the answer of an app registered as `cassini_live`.
