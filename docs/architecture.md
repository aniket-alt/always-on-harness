# Architecture notes

Fuller version of the README's design section, for the write-up.

## One table, many producers

`inbox` rows have a `kind`: `message`, `timer`, or `system`. The producers are
a channel (you typed something), the scheduler (a timer fired), or an operator
(`agentctl send`). The consumer is one worker.

The alternative — a separate path for scheduled work — is what most first
attempts build, and it doubles every subsequent decision: does a scheduled run
get session continuity? Does it respect approvals? Does its output go to the
outbox or straight to a log? Collapsing both into one row type answers all of
those once.

## Claiming without a broker

```sql
UPDATE inbox SET status='claimed' WHERE id=? AND status='pending'
```

`rowcount == 1` means we won. This is optimistic concurrency, and it is enough:
SQLite serializes writes, so two workers cannot both see rowcount 1 for the
same row. We only run one worker, but the property means a second one is safe
to add without touching anything else.

Crash semantics: a row stuck in `claimed` is a turn that died mid-flight. It is
deliberately *not* auto-retried — re-running a turn that may already have sent
an email is worse than leaving it visible. `agentctl status` surfaces it.

## The MCP inversion

The usual shape is: harness calls model, model returns text, harness acts on
the text. That makes the model a function.

Here it is inverted. The harness starts a server; the model is a client holding
tools that mutate harness state mid-turn:

```
worker ──spawn──▶ claude -p ──stdio MCP──▶ harness.mcp_server ──SQL──▶ inbox/outbox/timers
```

Consequences worth stating:

- `say` can deliver at minute two of a twelve-minute turn.
- `set_timer` means autonomy is something the agent *chooses*, not something
  the harness schedules on its behalf.
- The approval gate can block. A function-call design cannot express "pause
  here, wait for a human, then continue the same reasoning".

The cost is process complexity: the MCP server is a third process in the tree
(worker → claude → mcp_server), and it needs the task context, which arrives
through environment variables the worker sets.

## The permission gate, precisely

1. Claude Code is launched with `--permission-prompt-tool mcp__harness__approve_tool`
   and `--allowedTools <allowlist>`.
2. Any tool use outside the allowlist causes Claude Code to call
   `approve_tool(tool_name, input)` on our server.
3. The handler inserts an `approvals` row and an `outbox` row carrying the
   approval id, then polls the row until its status leaves `pending`.
4. A channel renders Approve/Deny. The human's answer is an `UPDATE`.
5. The handler returns Claude Code's verdict shape:
   `{"behavior": "allow", "updatedInput": {...}}` or
   `{"behavior": "deny", "message": "..."}`.

The block in step 3 is a plain `time.sleep` loop. That is not a shortcut: the
agent process genuinely has nothing to do, and a polling loop against SQLite is
cheaper and far easier to reason about than a notification channel.

On timeout the row becomes `expired` and the verdict is deny — fail closed.

## Memory in two halves

**Files** (`agent/memory/*.md`) are the agent's own working notes. It edits
them with its ordinary file tools, or appends via `remember`. Nothing is
auto-loaded into context; the agent reads a file when it judges it relevant.
That is why the nightly consolidation matters — a tidy file gets read, a
sprawling one gets skipped.

**The log** (`conversations` table) is append-only and never edited. `recall`
searches both. The split is deliberate: the agent may revise its beliefs, but
it cannot revise the record of what was said.

## Why single-threaded

Two concurrent turns would interleave writes to the same memory files, and
"what is the agent doing" would stop having one answer. For a personal agent
the binding constraint is coherence, not throughput. Parallelism belongs inside
a turn (subagents the model spawns), not across turns.
