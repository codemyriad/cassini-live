### Added
- Captions name their speaker with Talk's actor (`actorType` and `actorId`), on the `transcript` messages sent to the call and on the entries of the call history, as the provider contract proposed in nextcloud/spreed#20400 has it. Unlike the session id, the actor stays the same when a participant rejoins the call, so their lines stay one speaker's. Both fields are sent together, and neither when Talk named no actor for the session.

### Changed
- `join` entries of the call history carry only the fields of the contract: `displayName` and `userId` are gone, and the actor fields take their place.
