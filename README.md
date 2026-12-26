# session-vault (`srcvault`)

**A safe, agent-agnostic archive + search layer for AI coding-agent conversation history.**

Long-running agents keep every conversation in one SQLite file (`state.db` for Hermes Agent, JSONL
transcripts for Claude Code and Codex CLI). That file grows until the agent is slow, expensive to
back up, or refuses to start. `session-vault` moves old conversations out of the hot path *without
losing them*:

1. **capture** — export sessions to compressed, content-addressed blobs (`zstd`/`gzip`) + a
   `manifest.jsonl` with a `sha256` per blob.
2. **index** — build its own FTS5 index over the archived turns (no plaintext stored, incremental).
3. **search / show** — full-text search and inspection over the archive, across agents.
4. **gc / restore / purge-state-meta** — shrink the live store, *only* for sessions that already
   have a verified blob; restore any archived session back into the live store.

The core never writes to a live `state.db` unless you explicitly run `gc`, `restore` or
`purge-state-meta`, and those are dry-run by default and refuse to act without a verified blob.

## Why

- One giant `state.db` slows every session start and inflates every backup.
- Deleting old sessions loses the context that made the agent useful.
- Existing tooling is per-agent: Hermes' `sessions prune` knows nothing about Claude Code or Codex
  transcripts, and `auto_prune` deletes without archiving first.

`session-vault` keeps the history in a portable format you own, and gives the agent a tool to
search it.

## Install

No package to install — it is a stdlib-only checkout.

```sh
git clone https://github.com/TheBoomerDev/session-vault.git
cd session-vault
python3 -m srcvault --help          # requires python3.11+ with sqlite3 FTS5
python3 -m pytest -q                # 8 tests run anywhere, host-fixture tests skip
```

Compression uses the `zstd` binary when present, otherwise the stdlib `gzip` fallback.

## Usage

```sh
# 1. Survey a profile (read-only): size, legacy FTS copies, admission blobs, session counts
python3 -m srcvault doctor --agent hermes --profile <profile>

# 2. Capture what is eligible, by tier (dry-run by default; --apply writes blobs + manifest)
python3 -m srcvault capture --agent hermes --profile <profile> --dry-run
python3 -m srcvault capture --agent hermes --profile <profile> --apply

# 3. Build / refresh the FTS5 index (incremental, keyed by blob sha256)
python3 -m srcvault index

# 4. Search and inspect
python3 -m srcvault search "deployment checklist" --limit 5 --profile <profile>
python3 -m srcvault show <session_id>            # all turns
python3 -m srcvault show <session_id> --turn 12  # one 0-based turn

# 5. Shrink the live store (dry-run first; refuses without a verified blob)
python3 -m srcvault gc --agent hermes --profile <profile>
python3 -m srcvault gc --agent hermes --profile <profile> --apply
python3 -m srcvault purge-state-meta --profile <profile> --apply

# 6. Bring an archived session back
python3 -m srcvault restore <session_id> --agent hermes --profile <profile>
```

### Other agents

```sh
python3 -m srcvault capture --agent claude --apply   # ~/.claude/projects/**/*.jsonl
python3 -m srcvault capture --agent codex  --apply   # ~/.codex/sessions/**/rollout-*.jsonl
python3 -m srcvault index
python3 -m srcvault search "the phrase" --agent codex
python3 -m srcvault search "the phrase"              # no filter → hits from every agent
```

All three adapters emit the **same canonical turn shape** (`role`, `content`, `turn`, `timestamp`),
so one query covers Hermes, Claude Code and Codex transcripts.

## Retention tiers

`capture` never guesses. Sessions are classified before anything is written:

| Tier | What it is | Policy |
|---|---|---|
| **T1** | human conversations (`telegram`, `cli`, `tui`, `local`) | archive candidates |
| **T2** | automation (`cron`, `subagent`, `kanban`, `oneshot`) | short retention, **never archived** |
| **pinned / `project_id`** | explicitly kept sessions | **always archived before any delete** |

`gc` deletes a live session only when the matching blob exists and its `sha256` verifies.

## Safety guarantees

- `state.db` is opened **read-only** (`mode=ro`) for `doctor`, `capture`, `index`, `search`, `show`.
- Every blob row carries `sha256` + `rows`; `gc`/`restore`/`purge` verify before writing.
- `gc`, `restore` and `purge-state-meta` are **dry-run by default**; the write path needs `--apply`.
- Restore refuses when the session is already present (never overwrites live data).
- The vault lives outside the agent's store (`~/.session-vault`), so a broken agent install does not
  take the history with it.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `SRVAULT_HOME` | `~/.session-vault` | vault root (blobs, `manifest.jsonl`, `index.sqlite`) |
| `SRVAULT_HERMES_HOME` | `~/.hermes` | Hermes home used to resolve `profiles/<p>/state.db` |
| `SRVAULT_REPO` | auto-detected checkout | where the Hermes plugin finds `srcvault` |

## Layout

```
srcvault/
  common.py        paths, hashing, zstd/gzip helpers
  capture.py       tier classification + blob writing + manifest
  index.py         FTS5 schema (v2, contentless), rebuild/migrate, search, snippets
  gc.py            tier-aware deletion guarded by blob verification
  restore.py       re-inject a verified session into a state.db
  verify.py        blob/sha256 verification
  adapters/        hermes (SQLite), claude (JSONL), codex (JSONL), canonical turn shape
  commands/        one module per CLI subcommand
hermes-plugin/     Hermes Agent plugin: tool `session_vault_search`, hook `on_session_end`,
                   slash command `/session-vault` (status | search | show | restore)
scripts/           example operational helpers
tests/             pytest suite (host-fixture tests skip when no state.db is present)
```

## Hermes Agent plugin

`hermes-plugin/` is a standalone Hermes plugin (copy or symlink it to
`~/.hermes/plugins/session-vault`, then enable it):

```sh
hermes plugins validate ~/.hermes/plugins/session-vault
hermes config set plugins.enabled '["session-vault"]'   # merge into your existing list
```

It provides:

- tool `session_vault_search` — read-only FTS5 search over the vault index;
- hook `on_session_end` — marks the session as a capture candidate (one idempotent marker file);
- slash command `/session-vault` — `status`, `search <q>`, `show <sid>`, `restore <sid>`
  (`restore` only prints the command: it must be run with the target gateway stopped).

The plugin never touches `state.db`; a cron/daily `srcvault capture` consumes the candidates.

## Tests

```sh
python3 -m pytest -q
```

The suite copies real `state.db` files to a temp dir via `sqlite3` backup (read-only source). Those
tests skip when the expected fixtures are absent, so the suite is safe to run on any machine
(`SRVAULT_HERMES_HOME` points at the Hermes home to use).

## Limitations

- `search` matches FTS5 phrases, not regex or semantic similarity.
- `gc` removes whole sessions only; there is no per-turn pruning.
- `restore` writes with the target gateway stopped — a live gateway holds `state.db` open.
- Claude Code / Codex support is read-only capture of their JSONL transcripts; `gc`/`restore` apply
  to Hermes `state.db` only.

## License

MIT — see [LICENSE](LICENSE).
