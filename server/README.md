# Second Brain sync API (milestones 1–5)

FastAPI + Postgres. Implements the todo slice of
[architecture-and-sync.md](../docs/mobile/architecture-and-sync.md): device
pairing, rotating refresh tokens, idempotent operation receipts, whole-entity
revision conflicts, and an ordered change log with epoch-scoped cursors.
Deployment: [deploy/selfhost](../deploy/selfhost/README.md).

```sh
uv sync
uv run python -m unittest discover -s tests -t .   # needs Docker; starts postgres:14-alpine
SB_DATABASE_URL=postgresql://... uv run python -m sb_server serve
SB_DATABASE_URL=postgresql://... uv run python -m sb_server pair "Test phone"
SB_DATABASE_URL=postgresql://... uv run python -m sb_server add-producer "Home PC"   # token for the Windows bridge
SB_DATABASE_URL=postgresql://... PYTHONPATH=. uv run python scripts/seed_demo.py --follow  # local only: synthetic data for the app
```

| Route | Notes |
|---|---|
| `POST /v1/pair` | `{code}` → device id, access (15 min) and refresh (90 days) tokens |
| `POST /v1/auth/refresh` | rotates; replaying a used refresh token revokes the device |
| `POST /v1/auth/revoke` | revokes the calling device |
| `GET /v1/bootstrap` | all live todos plus a cursor, from one snapshot |
| `GET /v1/changes?cursor=&limit=` | ordered entity snapshots; 410 after `new-epoch` |
| `POST /v1/operations` | ≤100 ops `create`/`set_title`/`set_state`; each commits alone |
| `POST /v1/worker/events` | producer token only; ≤100 `source`/`item`/`person`/`observation` records, deduplicated by id and hash; `data: null` is a tombstone; also records worker freshness |
| `GET /v1/pipeline`, `GET /v1/pipeline/records?kind=` | device token only; worker freshness, counts and latest records with their hash |
| `GET /`, `GET /status` | owner's HTML status page; requires `X-Forwarded-User`, set by Traefik's Google forward auth on every non-`/v1/` path |
| `POST /pair` | form from the status page (`name`); same login plus a same-origin `Origin`; returns a single-use code and a QR of `secondbrain://pair?server=…&code=…` (`no-store`) |
| `POST /v1/operations` with `entity_type: "command"` | speaker/clarification change (`assign`, `clear`, `discard`, `rename`, `forget`, `clarify`, `clarify_dismiss`); saved as `pending_worker`, outcome arrives via `/v1/changes` |
| `GET /v1/worker/commands`, `POST /v1/worker/commands/{id}/result` | producer token; pending commands in order; first result stands |
| `PUT /v1/worker/clips/{observation}/{n}` | producer token; WAV ≤ 2 MB with `X-Content-SHA256`; mismatched uploads are not stored |
| `GET /v1/clips/{observation}/{n}` | device token; 410 once confirmed, discarded, forgotten or older than 30 days |
| `PUT /v1/worker/task-clips/{item}` | producer token; where a router task was said (WAV ≤ 2 MB, `X-Content-SHA256`); 404 until its task item record arrives |
| `GET /v1/todos/clips`, `GET /v1/todos/{id}/clip` | device token; open todos with a task clip (`said_at`, `speaker`), and the WAV; 410 once the todo is not open. Pruned on each worker export |

Worker records are untrusted model output stored as inert JSON. Device and producer
tokens are separate tables, so neither can call the other's routes.

| `POST /v1/operations` with `entity_type: "memory"` | `set_text` (one line ≤ 2000, no `%%`/`<!--`) and `set_state` (`proposed`/`confirmed`/`archived`) with revision checks; memories are created only from worker items |
| `GET /v1/worker/memories?state=confirmed\|proposed` | producer token; confirmed memories for the vault projection, or proposed ones (with `worker_editable`) for consolidation |
| `POST /v1/worker/memories/consolidate` | producer token; ≤100 `{id, revision, text}` or `{id, revision, state: "archived"}`; applied only to proposed memories no person has edited (revision 1 or the worker's own last revision), otherwise `skipped` |
| worker `item` of kind `task` with `"promote": true` | after cutover, becomes an open todo `uuid5(LEGACY_NS, item id)` titled like the intake bullet; existing rows (done, dismissed, deleted) are never touched |
| `POST /v1/migration/todos` | producer token; idempotent import of `ToDos/Tasks.md` (`integrations/hermes/scripts/migrate-todos.py`); 409 after cutover |
| `GET /v1/worker/todos` | producer token; authority, last import hash and every todo, for the Tasks.md projection |

After a database restore run `python -m sb_server new-epoch`: phones and the Windows bridge
detect the epoch change and re-send what the backup is missing (drill: `apps/mobile`,
`npm run test:restore`).

`python -m sb_server authority [cutover|rollback]` shows or switches who owns imported todos;
`add-integration NAME` prints a long-lived device token for Hermes. Runbook:
[implementation-plan.md](../docs/mobile/implementation-plan.md#5-controlled-authority-migration).

Not yet: OpenAPI-generated client types, clip range requests, tombstone
retention/compaction, multi-owner scoping, multiple producers per command.
