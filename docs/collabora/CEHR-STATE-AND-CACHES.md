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

For a cache or an eviction, also state: who holds a reference to an entry and for how long (each view, each client, across an inactive tab), what a late request gets, what the walk costs when the cache is empty, and what it costs per push in a long session (a walk over every row ever served grows with the session; a count per entry or a "names changed" flag does not). A grace period is described in the unit it is counted in ("one more answer by any view of the document"), so nobody reads it as a time or as per client.

A fix in a component several applications share (`VectorResourceTracker`, `Primitive2dJsonProcessor`, `VectorResourceCache`) says which applications it changes, and is scoped to Calc unless the others need it. Clearing a client's "unavailable" mark must separate "the kit no longer has it" (ask again when named) from "the browser could not decode it" (do not). The sink that records "unavailable" takes the cause (`notfound`, decode failure, no data), so a flag on a shared tracker is not set for causes the engine cannot reverse, and clearing removes only the `notfound` marks, never every unavailable mark.
