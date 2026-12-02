# Nagios Dashboard — Developer reference

This is the architecture and test reference. Process and release rules are in [POLICY.md](POLICY.md),
runtime constraints in [`.cursorrules`](.cursorrules), release commands in [SAFE_RELEASE.md](SAFE_RELEASE.md),
and the deployed state in [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md). See the [README](README.md)
for setup and the [operator guide](USER_GUIDE.md) for UI workflows.

---

## Runtime architecture

Production is an Alpine Linux LXC (~2 GB RAM, no swap, OpenRC). Flask/Waitress is a **thin HTTP layer**. It must not fan out live Nagios CGI or `docker stats` on a browser request.

| OpenRC service | Process | Role |
|---|---|---|
| `dashboard-nagios` | `app.py` / Waitress (8 threads) | UI, LDAP, set-stage, Host Manager, ACK on resolve only |
| `nagios-poller` | `services/nagios_poller.py` | CGI poll ~30s → UPSERT `nagios_snapshot.db`; stage auto-detect; circuit breaker |
| `nagios-proxy` | `services/async_proxy.py` | One asyncio process; bind `0.0.0.0:(nagios_port+1000)` per container |

Iframe URL: `http://<host>:<proxy_port>/`. SIGTERM must wake the asyncio wait so OpenRC stop does not hang.

Poller credentials: `config/nagios_creds_<container>.json` (not the logged-in LDAP password).

`proxy.py` is unused leftover. Do not spawn per-container proxies. Extra processes, Redis, Postgres, and Node toolchains are out of scope.

**Intensive Monitoring is on HOLD** (see [`.cursorrules`](.cursorrules)). Uptime Kuma (`monitoring_intens.py`) is a different page.

---

## Environment layout

Use an isolated Git checkout and local fixtures for Development. The operator runbook defines
SSH access and installation roots for deployed environments. The app derives `APP_ROOT` from
`services/config.py`. Nagios volumes use the `/svr/<server>/` layout.

## Stack

Python 3.12, Flask 3, Waitress, ldap3, Flask-WTF, Fernet, `requests` (poller/ACK), aiohttp (multiplexer only), SQLite WAL, Jinja2 + project CSS + vanilla JS. No Node, no SPA build.

Settings stay in gitignored JSON. Stages and CGI snapshot are SQLite:

- `config/host_stages.db` — per-row UPSERT/DELETE (`stage_db.py`), plus `stage_comments`
- `config/nagios_snapshot.db` — poller snapshot + `container_health`

---

## Operational logging and health

The observability runtime starts its logger before application imports when launched by the existing
OpenRC entry scripts. Dashboard and collector write JSON lines to
`/var/log/nagios-observability/{dashboard,collector}.jsonl`. Each directory is service-owner mode
0700 and each file is mode 0600. Each process has one daemon
writer thread and a 512-event queue. Requests enqueue without waiting for disk or compression.
A full queue drops records. Storage failures drop records and delay disk retries for five seconds.
The worker reports both counters and keeps serving traffic. Normal process exits drain the queue for
up to one second. An abrupt stop can lose queued or unflushed records.

The Dashboard segment is 7 MiB and the collector segment is 4 MiB. Each retains seven gzip archives.
The combined logical budget is approximately 88 MiB plus gzip and filesystem overhead. Rotation
compresses into a temporary file after dropping the oldest segment, renames the archive, and opens a
new active file. A restarted writer removes an incomplete temporary archive. Keep the directory
private and use this application's rotation. The existing proxy log and publisher journal have
separate retention. The existing OpenRC collector stdout file is kept for historical records and
rollback. Plan its archival or removal separately.

Timing records report the UTC timestamp, HTTP method, Flask route template, status, application
duration to response creation, and a server-generated request ID also returned as `X-Request-ID`.
Healthy `/health` calls are omitted. About one in ten successful Dashboard statistics, Monitoring
data, and alarm polls are recorded. HTTP errors are retained subject to the bounded queue.
Python and Waitress warning or error records keep severity and code location. Exceptions add type
and stack frames. Record messages, traceback source text and local variables, headers, bodies,
and raw paths are excluded. Existing security and operator audit logs retain their separate purpose.

Administrators can read `GET /ops/health`. Anonymous requests get 401 and non-admins get 403.
Healthy snapshots return 200.
The endpoint reads a bounded private file written once per collector cycle under
`/run/nagios-observability` and one read-only query of the existing `container_health` rows for that
cycle. It reports collector process identity validity, cycle duration, fetch attempts and outcomes,
per-instance collection/SQLite/stage duration, partial CGI sources, backoff skips, last successful
snapshot and age, and writer failures. A partial fetch can count as both a host fetch success and a
partial CGI failure. Stale, unhealthy or missing snapshots return 503. There is no extra CGI polling
or SQLite schema change. State is rebuilt after the first cycle following startup.

## Collector snapshots

A validated host listing can advance while object addresses or service data are unavailable. The collector preserves the last known values for failed sources and records the failed CGI in `container_health.last_error`. Each refreshed host has its own `updated_at`. The container's `last_success_at` advances only after all three CGI listings validate. Host removals require a matching object inventory. Failed host status and failed SQLite writes retain the previously committed snapshot.

The collector publishes host rows, counts and health in one SQLite WAL transaction. Monitoring and Dashboard read host data and health from one snapshot transaction. Consecutive host-fetch failures use per-container backoff. A process lock in `config/nagios_poller.lock` prevents a second collector command from overlapping the active process.

## Monitoring pagination and alarms

The Monitoring page uses `GET /monitoring/<category>/data?v=2`. Omitting `v=2` keeps the S.1 list response for existing consumers. The page, v2 data and export, and alarm reads require Monitoring access and the category grant. For non-admin users, the v2 queries select mapped servers with a `nagios_<server>` grant. CR View Only limits the dataset to CR Verification before counts, sorting, searches, or pagination.

| v2 argument | Behavior |
|---|---|
| `page` | One-based, defaults to 1. When the dataset shrinks, the response returns the last available page. |
| `page_size` | 1–100, defaults to 50. The Monitoring page offers 25, 50, and 100. |
| `server`, `status`, `stage`, `detail`, `keyword` | Exact server, status and stage. Detail and keyword are case-insensitive literal substring filters. Keyword covers displayed host name, address, detail, stage note, and server. |
| `sort`, `direction` | Sort by `last_state_change` (default descending), `container`, `host_name`, `ip_address`, `status`, `stage`, `duration_str`, `last_check`, or `status_information`. Direction is `asc` or `desc`. Server and canonical hostname break ties. |

The response contains `hosts`, `total_down`, `counts`, `servers`, `errors`, `incomplete`, and `pagination`. `pagination` contains `page`, `page_size`, `total_matching`, and `total_pages`. `total_down` counts DOWN and UNREACHABLE across the full authorized category. `counts` breaks that total down by status and stage and includes the global new-host counts used by the wall view. Filters affect `total_matching` and the page rows. Invalid query parameters return 400. Unavailable storage returns 503 so the page can retain its last loaded rows. Partial CGI failures return available rows with an `incomplete` flag.

Alarm state is independent of table filters and pages. `GET /monitoring/<category>/alarm-state` returns up to 1,000 `[server, hostname, display_name]` triples, a revision, and `next_offset`. Send the last complete revision on the next poll for an unchanged response. Continuations require the revision and return 409 if the active set changed. The browser compares identities only after assembling the full set and suppresses alarms for incomplete views. The first view establishes a baseline. Large waves show five individual notifications per direction and a count of additional changes. Stage and batch actions use the canonical Nagios hostname. Checkbox selection covers the current page and survives refreshes of unchanged rows.

`GET /monitoring/<category>/export-csv?v=2` accepts the same filters and ordering and exports every matching authorized row. A dedicated read-only connection iterates the SQL cursor and closes before download. The server buffers the CSV itself, which bounds the WAL reader lifetime to query and formatting time.

The v2 SQL reader pins WAL views of the snapshot and stage databases in one short read transaction. Both the count and page query use those views. SQLite maintains separate WAL files, and the collector commits stage reconciliation after publishing host status. Aggregate and alarm caches invalidate on the corresponding SQLite data versions. The normal page query selects host identities before joining stage details for the page. Stage-aware filters join earlier. Both use the existing snapshot status index and stage primary key.

Stage reconciliation takes up to 128 host observations per transaction. It reads and applies the relevant stage transitions under the same write transaction and skips stage updates timestamped after the poll began. History is appended in batch order after a successful commit. Snapshot publication stays independent of stage or history failures.

Run the isolated benchmark from a checkout with application dependencies installed. It defaults to eight Waitress threads, a 100-connection limit, a 1,024-entry backlog, and 30-second polling. The legacy switch allows a matched comparison against S.1. Chromium verification uses loopback and optional screenshot output. Store new results outside the checkout.

```sh
python3 -B scripts/benchmark_collector.py
python3 -B scripts/benchmark_collector.py --hosts 5000 --users --sustained-users 50 --sustained-seconds 65
python3 -B scripts/benchmark_collector.py --hosts 10000 --users --browser /path/to/chromium --screenshot-dir /path/to/screenshots
```

Keep raw benchmark results and captures in access-controlled storage. Use synthetic Nagios
status, identities, and host names for repeatable public checks.

## Host configuration mutation

`services/host_config.py` coordinates application access to `/svr/<server>/etc/objects/localhost.cfg`. Every participating writer takes a nonblocking exclusive `flock` on a persistent file in `config/host_config_locks/`, keyed by the SHA-256 of the canonical configuration path. The lock is outside the server volume, so atomic replacement, server deletion, and recreation do not change its identity. Do not remove lock files while application processes are running.

| Participants | Protected operations |
|---|---|
| `blueprints/api.py` | Host add, batch add, rename, delete, and Bhome IP change |
| `blueprints/host_manager.py` | Host add, batch add, edit, delete, restore; backup copy/pruning and backup deletion |
| `blueprints/global_settings.py` | Archive backup reads and archive restore writes |
| `blueprints/servers.py` | Raw host-config editor, server creation/build, single and batch server deletion |

Authentication and existing permissions run before acquiring locks. A request guard releases all acquired descriptors on return or exception. Multi-server requests acquire all required canonical paths in sorted order before any host-config writes; duplicate paths are acquired once. Acquisition never waits: contention returns JSON `success: false` with HTTP 409, and lock setup failures return an operational error. Retry a rejected mutation after the active operation completes; refresh edit forms before retrying so stale submitted field values do not intentionally overwrite newer values. Successful response contracts are unchanged.

Locks cover reads used for mutation, backups, writes, validation, restoration, and the associated restart. Server creation reserves its lock before accepting the request and transfers release responsibility to its background thread. Archive restores extract into a private temporary directory, then acquire all destination locks before copying. Existing backup pruning/deletion participates so it cannot remove an active IP-change rollback backup.

Bhome IP changes capture UID, GID, and mode from the open original descriptor. Backup, replacement, and validation-failure restoration use exclusive temporary files in the destination directory. Each staged descriptor receives the original ownership (only if different) and mode, verifies both, and flushes to disk before atomic replacement. No elevated privileges are requested. Failure to preserve ownership or mode returns an explicit error before replacing the original; the staged file is removed. A restoration failure returns HTTP 500 with the retained backup path rather than claiming restoration succeeded. ACLs, extended attributes, and ownership mapping across container/user namespaces require deployment-specific review.

The protocol coordinates cooperating application processes running this implementation, not shell editors, manual `create-nagios/build.sh` runs, external automation, or older application versions. Those writers must be excluded during mutations or explicitly use the same lock protocol. Full-backup scripts only read the live host configuration and are not application writers. Host/service definition-building helpers only construct strings; their calling endpoints hold the mutation lock. Credential/settings files, plugins, stage databases, and collector snapshots are separate resources and are not covered by this lock.

The locking tests use temporary volumes, mocked integrations, cooperating threads, and local subprocesses. A real foreign-UID/GID test is skipped for non-root execution.

---

## Stage comments

Per-host comment thread in `stage_comments` (schema migration v2). Flask session user + server timestamp on Set Stage. Latest text is denormalized on `host_stages.note` for table/CSV.

- Opening Stage fetches `GET /monitoring/stage-info`
- Empty comment still changes stage (Resolved still requires text)
- `delete_stage` also deletes `stage_comments` (host recovered / resolved → clean slate next DOWN)
- Host rename: relocate comments **before** `delete_stage`
- CR auto-reset (`services/scheduler.py`) appends user `system (auto-reset)`, stage `new`, text `Auto-reset from CR Verification due to timeout`

Resolve records the local acknowledgement before clearing stage data. A collector fetch captures an acknowledgement revision before calling CGI. Newer manual acknowledgements survive snapshot publication and fence stage reconciliation in that cycle. A later successful poll retires the older marker and uses the current CGI status. Stage-history appends flush the JSONL file and directory before returning. SQLite stage updates and the history append have separate commit boundaries.

---

## Development and regression tests

Use Python 3.12 and the dependencies in `requirements.txt` in a Development virtual environment.
Use an isolated worktree for each change. Starting `app.py` initializes application state and can
start LDAP. Use a Development sandbox with local configuration or the existing synthetic fixtures.

```sh
python3 -B -m unittest discover -s tests -p 'test*.py' -v
sh -n scripts/nagios-release-approved
sh -n scripts/nagios-release-startup-guard
git diff --check
```

The unittest suite covers publication, recovery, locking, topology, navigation visibility, collector
reliability, Monitoring pagination and alarms, stage reconciliation, Stage History reporting and
observability. For Alpine/OpenRC verification use an isolated Development container with Git
history available, a separate init process, synthetic fixtures, and no Production mounts or network.
[QUALITY.md](QUALITY.md) lists the CI jobs and local commands. [POLICY.md](POLICY.md) says which checks
each risk level requires.

## Git workflow

Branch from the current application commit in [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md),
using one worktree per change. Held branches are rebased onto the current baseline only when the
owner resumes them. After a release commits, the released commit is merged to `main` and tagged
as part of the same authorization. `deploy_from_dev.sh` is retained only as a record and must not be
used against Production.

---

## Conventions

The runtime constraints are in [`.cursorrules`](.cursorrules). Additional UI conventions:

- Page CSS via `{% block extra_css %}` in `base.html` head
- Activity Logs UI is **Audit → Activity Logs** only
- Session passwords are Fernet-encrypted — never log them

---

## History (Record; git has the old plans)

- **2026-07:** Security Phases 1–4; settings UI redesign
- **2026-08:** Phase 1 stages JSON → SQLite; Phase 2 `nagios-poller`; Phase 3 multiplexer (replaced 14× `proxy.py`)
- **2026-09:** `stage_comments` thread; wipe on recovery; CR auto-reset comments

Former standalone files (`IMPROVEMENT_PLAN.md`, `MODERNIZATION_ROADMAP.md`, `TECH_STACK_AUDIT.md`, `INTENSIVE_MONITORING_PLAN.md`) were merged here and removed. Demo-only Nagios trends injection remains `TRENDS_DUMMY_GUIDE.md`.
