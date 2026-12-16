### Changed
- The deploy options and all other environment variables now start with `ZIRMETO_` instead of `CASSINI_`, for example `ZIRMETO_TALK_SIGNALING_INTERNAL_SECRET` and `ZIRMETO_TALK_HPB_URL`. The old names are not read: register the app again with the new ones.
- The container image is now `ghcr.io/codemyriad/zirmeto-live`, the Python package is `zirmeto_live` and the repository is `codemyriad/zirmeto-nc-live`.
- Saved settings files on the app's volume start with `zirmeto-live-` instead of `cassini-live-`, and the old files are not read. An install that keeps its volume needs its Talk connection and speech engine entered again on the settings page. Downloaded models are kept.
