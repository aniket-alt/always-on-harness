# always-on-harness

A minimal always-on personal agent. The agent's brain is the
[Claude Code](https://claude.com/claude-code) CLI running headless; everything
around it — the inbox, timers, memory, permissions and outbox — is this repo.

Stdlib-only Python. No framework, no `pip install`, ~2,100 lines.

**[Watch the demo (13 min)](https://drive.google.com/file/d/1RSDVAvnylJygHTpFqQcPyiU3Z8l3tO0D/view?usp=sharing)** — architecture walkthrough, then a live run: the agent writes to memory, survives a restart, schedules its own wake-up, and blocks on a human approval before touching the filesystem.

```
                 ┌──────────────┐
    you ────────▶│   channel    │────────┐
  (telegram /    │ console /    │        │ writes
   console)      │ telegram     │◀───┐   ▼
                 └──────────────┘    │  ┌──────────────────────────┐
                                     │  │        inbox             │
                 ┌──────────────┐    │  │   (SQLite, durable)      │
                 │  scheduler   │───────▶└──────────────────────────┘
                 │ timers/cron  │    │              │ claim
                 └──────────────┘    │              ▼
                        ▲            │     ┌──────────────────┐
                        │ set_timer  │     │     worker       │
                        │            │     │  one turn at a   │
                 ┌──────────────┐    │     │      time        │
                 │ harness MCP  │◀─────────└──────────────────┘
                 │   server     │    │              │ spawns
                 │ say          │    │              ▼
                 │ set_timer    │    │     ┌──────────────────┐
                 │ remember     │    │     │   claude -p      │
                 │ recall       │    │     │  (the agent)     │
                 │ approve_tool │◀─────────│  own cwd, own    │
                 └──────────────┘    │     │  tool allowlist  │
                        │            │     └──────────────────┘
                   say  │            │
                        ▼            │
                 ┌──────────────┐    │
                 │    outbox    │────┘
                 └──────────────┘
```

Every arrow into the inbox is the same kind of row. A message you type, a timer
going off, a webhook — the worker cannot tell them apart, so there is only one
code path to maintain. That symmetry is the core design decision.

## The six pieces

| Piece | Where | What it does |
|---|---|---|
| **Inbox** | `harness/db.py` | Durable SQLite queue. Claiming a row is an atomic `UPDATE ... WHERE status='pending'`, so the lock is the database — no broker, no lease service. |
| **Timers** | `harness/scheduler.py`, `harness/cronlite.py` | One-shot and 5-field cron. Fires by writing an inbox row, never by calling the agent. Hand-rolled cron, ~50 lines. |
| **Memory** | `agent/memory/`, `conversations` table | Markdown files the agent reads and rewrites itself, plus a searchable turn log behind `recall`. A nightly "dream" pass consolidates them. |
| **Permissions** | `harness/mcp_server.py`, `harness/hook_gate.py` | Every non-allowlisted tool use is routed to a blocking gate, via `--permission-prompt-tool` or a `PreToolUse` hook. The agent process is genuinely suspended until a human answers. |
| **Outbox** | `harness/db.py`, `channels/` | Replies and approval requests queue here; a channel drains them. Channels hold zero agent logic. |
| **Engine** | `harness/engine.py` | The only module that knows a model exists. `ClaudeCodeEngine` spawns `claude -p`; `MockEngine` is a test double that speaks real MCP. |

## Quick start

No API key needed to see it work:

```bash
git clone <your-repo-url> && cd always-on-harness
python3 tests/smoke.py            # 25 checks across the whole loop
```

Run it for real:

```bash
npm install -g @anthropic-ai/claude-code
claude setup-token              # long-lived token for unattended runs
cp .env.example .env            # paste the token into CLAUDE_CODE_OAUTH_TOKEN
./run.sh
```

**On authentication.** An interactive `claude auth login` session reaches a
time limit and cannot be renewed — it fails with
`Failed to authenticate: this login reached its time limit`. For a harness that
is supposed to run while nobody is watching, that is a real design constraint,
not a setup detail: the agent will wake on a 3am timer long after any
interactive session has lapsed. `claude setup-token` issues a long-lived token;
the harness passes `CLAUDE_CODE_OAUTH_TOKEN` down to the engine subprocess
through the inherited environment, so `.env` is the only place it lives.

You get an interactive console. Try, in order:

```
> remember that I prefer short answers with no preamble
> remind me in 2 minutes to check whether the build passed
> ...walk away, come back...
> push the README fix to origin
```

The third one hits the permission gate: the agent stops, you get an
`Approval needed` block, and nothing happens until you type `/approve 1`.

Or with the test double, so nothing calls a model:

```bash
HARNESS_ENGINE=mock ./run.sh
```

## Windows

PowerShell has no `grep`, and `run.sh` is bash. Use:

```powershell
powershell -ExecutionPolicy Bypass -File .\run.ps1
```

That opens the worker and scheduler in their own windows and runs the console
chat in the current one. Python is normally `python` rather than `python3`, and
`run.ps1` works that out for itself.

Keep the repo **out of a OneDrive- or Dropbox-synced folder.** The sync client
takes file locks on `var/harness.db`, which surfaces as random
`database is locked` errors. `C:\Harness\` is fine.

## Telegram

```bash
# talk to @BotFather, then:
echo 'TELEGRAM_BOT_TOKEN=123:abc' >> .env
python3 channels/telegram.py      # send /start to your bot; it prints your chat id
echo 'TELEGRAM_CHAT_ID=<that id>' >> .env
```

Approvals arrive as inline Approve / Deny buttons. The buttons freeze once
tapped, so a request cannot be answered twice.

## Docker

```bash
docker compose up -d                              # worker + scheduler
docker compose --profile telegram up -d           # add the Telegram channel
docker compose exec worker python3 -m harness.agentctl status
```

## agentctl

```bash
agentctl status                     # queue counts at a glance
agentctl send "what is on my plate"
agentctl watch                      # tail the outbox
agentctl pending                    # approvals waiting on you
agentctl approve 3 / deny 3
agentctl timers
agentctl timer-add "stand-up notes" --cron "30 9 * * 1-5"
agentctl dream --cron "0 3 * * *"   # arm nightly memory consolidation
agentctl history --limit 20
```

## Design notes

**Why the inbox is durable.** The agent's work is slow and the process can die
mid-turn. If messages lived in memory, a crash would silently drop whatever the
agent was doing. In SQLite, a claimed-but-unfinished row is visible after
restart — you can see exactly what was in flight.

**Why the agent calls back through MCP instead of returning structured output.**
Returning JSON at the end of a turn would mean the agent can only act *once it
has finished thinking*. Real work is not shaped that way: it needs to tell you
something at minute two, set a timer at minute five, and ask permission at
minute nine, all inside one turn. MCP gives it tools that write to the queues
while the turn is still running. Drop that and `say` and the blocking approval
gate both become impossible.

**Why the worker is single-threaded.** Two concurrent turns would race over the
same memory files, and "what is the agent doing right now" would stop having a
single answer. Throughput is not the constraint for a personal agent; coherence
is.

**Why the scheduler writes rows instead of invoking the agent.** It keeps the
scheduler dumb and the worker singular. The scheduler needs no knowledge of
engines, prompts, sessions or approvals.

**Two routes to one gate.** Claude Code can be told to consult the gate two
ways, selected by `HARNESS_GATE`:

- `prompt-tool` (default) — `--permission-prompt-tool mcp__harness__approve_tool`.
- `hook` — a `PreToolUse` hook (`harness/hook_gate.py`) installed into the
  agent workspace's `.claude/settings.json`, with `--permission-prompts none`
  so anything the hook does not explicitly allow is denied rather than left
  hanging.

Both end at the same `approvals` row and the same blocking wait, so the human
experience is identical. The second exists because
`--permission-prompt-tool` is absent from `--help` on some CLI builds (2.1.341
documents it only inside the description of `--permission-prompts`), and a
graded demo should not hinge on one undocumented flag.

**Permission model.** `HARNESS_AUTO_ALLOWED` lists what the agent may do
unsupervised — reads, searches, harness tools. Everything else is gated. A
denial returns a message the agent can reason about rather than an error, so it
reports what it could not do instead of retrying blindly.

## Known limits

Honest list, since these came up while building:

- **No true mid-turn steering.** Messages sent while a turn is running are
  batched into the *next* turn. Interrupting a running `claude -p` cleanly needs
  the streaming input API; session continuity via `--resume` is what is here.
- **Approval timeout defaults to deny.** After `HARNESS_APPROVAL_TIMEOUT` the
  gate expires and the agent is told it was refused. Safe, but it means a
  request you miss overnight is gone.
- **Agent isolation is by convention.** The engine sets `cwd` to `agent/` and
  restricts tools; it is not a container boundary. Per-task containers would be
  the next hardening step.
- **`recall` uses SQL `LIKE`.** Fine at this scale, no ranking. SQLite FTS5
  would be a drop-in upgrade.
- **Secrets are environment variables.** No per-command secret injection.
- **A hard kill can orphan an engine subprocess.** The process tree is
  `worker -> claude -> mcp_server`. On `SIGTERM` the worker finishes its turn
  and everything exits cleanly, but `SIGKILL` can leave an MCP server still
  blocked on an approval poll, which will then write to the database after its
  worker is gone. Found this while testing; the fix is to start the engine in
  its own process group and kill the group, which is not done yet.
- **Claimed rows are never auto-retried.** A turn that dies mid-flight leaves
  its row in `claimed`, visible in `agentctl status` but not reprocessed. That
  is deliberate — re-running a turn that may already have sent an email is
  worse than stalling — but it does mean a human has to resolve it.

## Layout

```
harness/
  db.py          schema + every query; the spine
  worker.py      claims inbox rows, runs one turn
  scheduler.py   fires one-shot and cron timers into the inbox
  engine.py      ClaudeCodeEngine | MockEngine
  mcp_server.py  the agent's hands: say/set_timer/remember/recall/approve_tool
  mcpclient.py   70-line MCP client, used by the mock engine and tests
  cronlite.py    5-field cron matcher, no dependencies
  agentctl.py    operator CLI
channels/
  console.py     interactive terminal chat
  telegram.py    long-polling bot with approve/deny buttons
agent/
  CLAUDE.md      the agent's standing instructions
  memory/        its own files, which it rewrites
tests/smoke.py   end-to-end proof of the whole loop
docs/            architecture notes and the demo script
```
