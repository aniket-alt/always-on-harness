# Submission checklist

## Artifacts
- [ ] Repo pushed and accessible to the grader (public, or shared)
- [ ] `README.md` renders correctly on the repo page (check the diagram)
- [ ] `tests/smoke.py` passes on a clean clone: `git clone … && python3 tests/smoke.py`
- [ ] `.env.example` present; `.env` **not** committed
- [ ] `var/` and `agent/memory/*.md` not committed (see `.gitignore`)
- [ ] `docs/architecture.md` included as the written design rationale

## Verify on a clean clone
```bash
git clone <url> /tmp/check && cd /tmp/check
python3 tests/smoke.py          # must be green with no setup at all
HARNESS_ENGINE=mock ./run.sh    # console comes up, /timers works
```

## Video
- [ ] Demo shows a timer the **agent** set, firing while nobody types
- [ ] Demo shows the worker **blocked** on an approval, then resuming
- [ ] Demo shows a **denial** being respected
- [ ] Memory shown surviving a process restart
- [ ] Known limits stated out loud
- [ ] Chapters in the description
- [ ] Repo link in the first line of the description

## Mapping to the brief — say this explicitly somewhere
| Required | Where |
|---|---|
| inbox | `harness/db.py` (`inbox` table, `claim_next`) |
| timers | `harness/scheduler.py` + `harness/cronlite.py` |
| memory | `agent/memory/`, `conversations` table, `remember`/`recall`, nightly dream |
| permissions | `harness/mcp_server.py` (`approve_tool`) + `--permission-prompt-tool` |
| outbox | `harness/db.py` (`outbox` table) + `channels/` |
| coding SDK | `harness/engine.py` → `claude -p` headless |
