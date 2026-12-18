### Fixed
- Captions no longer stop for the whole room when a participant shares their screen.
- A signaling reconnect no longer tears down the caption room: after a successful resume the app keeps its room membership instead of re-joining and failing on "already joined".
- Participants are captioned based on being in the call, so a speaker whose audio flag Talk misreports (for example after switching to Bluetooth headphones mid-call) is no longer silently skipped.
- One malformed or unexpected signaling message can no longer silently stop caption delivery for the rest of the call.
