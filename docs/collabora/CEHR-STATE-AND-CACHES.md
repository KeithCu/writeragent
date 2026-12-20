> Part of the Collabora engine house rules. Read [collabora-engine-house-rules.md](collabora-engine-house-rules.md) first for the architecture and invariants.

# A new outcome and its consumers

When a change makes something possible that could not happen before, every consumer of that thing was written without it. List each new outcome and trace each consumer, across the process boundary:

| New outcome | Consumer that was not written for it |
|---|---|
| The kit can answer `notfound` for a graphic (eviction) | The browser marks the checksum unavailable for good, so the cell stays blank in that view |
| A slot can be hidden | The dispatch controller latches the hidden state |
| A formula cell result can be neither value nor string | [CEHR-RESULT-TYPES.md](CEHR-RESULT-TYPES.md) |
| A token can hold an object that must die on the main thread | Every `Clone()` and every result replacement on a calculation thread |
| `SetName` on a new object records undo | Every caller that names an object before inserting it |

- **Cache and eviction accounting:** state who holds a reference to an entry and for how long (each view, each client, across an inactive tab), what a late request gets, and the walk cost both when empty and per push in a long session (walking every row ever served grows with the session; a per-entry count or "names changed" flag does not). State grace periods in the unit counted (e.g. `"one more answer by any view of the document"`), not as time or per client.
- **Multi-app shared components:** a fix in `VectorResourceTracker`, `Primitive2dJsonProcessor`, or `VectorResourceCache` names which applications it changes and stays scoped to Calc unless others need it.
- **Separate `notfound` eviction from decode failure:** the sink recording `"unavailable"` takes the cause (`notfound`, decode failure, no data) so a reversible engine eviction never sets a permanent flag. Clearing removes only `notfound` marks (ask again when named), never decode-failure marks.
