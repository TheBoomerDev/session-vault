# session-vault — Hermes Agent plugin

Thin Hermes adapter over the agnostic `srcvault` core in the parent directory.

## What it adds to Hermes

| Surface | Name | Behaviour |
|---|---|---|
| tool | `session_vault_search` | Read-only FTS5 search over `<vault>/index.sqlite`. Returns `session_id`, `turn`, `role`, `profile`, `agent`, `source`, `timestamp` and a snippet per hit. Filters: `agent`, `profile`, `source`, `since`, `limit` (max 50). |
| hook | `on_session_end` | Writes one idempotent marker file `<vault>/candidates/<sid>.json` per session. Does **not** capture or touch `state.db` — a scheduled `srcvault capture` consumes candidates. Fail-open: an error here can never break a turn. |
| command | `/session-vault` | `status` · `search <q>` · `show <sid> [--turn N]` · `restore <sid>` (prints the exact `srcvault restore` command; never runs it inline) |

## Install

```sh
git clone https://github.com/TheBoomerDev/session-vault.git
cp -r session-vault/hermes-plugin ~/.hermes/plugins/session-vault

hermes plugins validate ~/.hermes/plugins/session-vault
hermes config set plugins.enabled '["memory-guard","session-vault"]'   # keep your existing entries
```

The plugin is opt-in: a profile loads it only when listed in `plugins.enabled`.

Verify it registers the tool:

```sh
hermes plugins list --plain | grep session-vault
```

Restart the gateway (or start a new session) to load it: plugin discovery happens at boot.

## Environment

| Variable | Default | Meaning |
|---|---|---|
| `SRVAULT_REPO` | auto-detected checkout (`~/code/BoomerDev/grupo2/session-vault`, `~/code/session-vault`, `~/session-vault`, `/opt/session-vault`) | where the `srcvault` core lives |
| `SRVAULT_HOME` | `~/.session-vault` | vault root (must match the CLI's) |

## Safety

- `state.db` is never opened by the plugin.
- The only write is the candidate marker under `<vault>/candidates/`.
- Search opens the index read-only (`mode=ro`) and passes the query as an FTS5 phrase, never as raw
  SQL.
- `restore` never executes anything: it prints the command so you can run it with the target
  gateway stopped.
- Validates clean: `hermes plugins validate` → security scan safe, no core override, host isolation.
