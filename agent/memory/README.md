# memory/

The agent's long-term store. One file per topic; the agent creates and rewrites
these itself. `notes.md` and `preferences.md` show up on their own as soon as it
learns something worth keeping.

Nothing in here is loaded automatically. The agent reads a file only when it
decides the file is relevant — which is why the nightly consolidation pass
matters: short, accurate files get read, sprawling ones get skipped.
