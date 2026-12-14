### Changed
- The transcript panel tells speakers apart by Talk's actor when a caption carries one, and no longer by session alone: a participant who reloads or rejoins the call stays one speaker under one name, and your own earlier lines stay marked as yours. A speaker the Talk page no longer knows keeps the name it last had.
- The transcript panel reads the call history through the stand-in for Talk's history route, so it gets what a client of Talk would get. The history is now served only to participants who are in the call.

### Removed
- `GET /history`, the route the transcript panel read the call history from. The panel reads it through the stand-in for Talk's history route. A panel left open across the upgrade shows no catch-up history until the page is reloaded.
