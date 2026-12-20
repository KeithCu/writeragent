> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# A new outcome and its consumers

A new outcome hits consumers written without it. List each new outcome and trace every consumer across the process boundary:

| New outcome | Consumer that was not written for it |
|---|---|
| Kit answers `notfound` for a graphic (eviction) | Browser marks the checksum unavailable permanently; cell stays blank in that view |
| Slot can be hidden | Dispatch controller latches hidden state |
| Formula cell result is neither value nor string | [CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md) |
| Token holds an object that must die on the main thread | Every `Clone()` and result replacement on a calculation thread |
| `SetName` on a new object records undo | Every caller naming an object before insertion |

- **Cache and eviction accounting:** state reference owner and lifetime (each view, client, inactive tab), late-request outcome, and walk cost both empty and per push in a long session (walking every served row grows with the session; a per-entry count or `"names changed"` flag does not). Express grace periods in counted units (`"one more answer by any view of the document"`), not time or per client.
- **Multi-app shared components:** fixes in `VectorResourceTracker`, `Primitive2dJsonProcessor`, or `VectorResourceCache` name affected apps and stay scoped to Calc unless others need them.
- **Separate `notfound` eviction from decode failure:** the `"unavailable"` sink takes the cause (`notfound`, decode failure, no data) so reversible engine evictions never set a permanent flag. Clearing removes only `notfound` marks (re-ask when named), never decode-failure marks.
