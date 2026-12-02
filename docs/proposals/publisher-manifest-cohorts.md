# Proposal: manifest-bound publisher cohorts (schema 13)

Status: proposal only. This is a Level 3 change under [POLICY.md](../../POLICY.md). Nothing here
is implemented or installed.

## Problem

The installed publisher pins every release in code: schema number, cohort name, commit,
artifact SHA-256, file list, before-hashes and the exact predecessor (`cohorts.py`,
`approval_document()`, `_transition()`, `_prerequisites()`). As a result, every routine
release, including a CSS change, needs:

1. Bespoke publisher code and tests for the new schema.
2. A separate compatibility archive activated by root before the application can publish.
3. A second schema for post-commit rollback. Stage History needed schema 11 and recovery
   schema 12, each with its own archives and approval.
4. Schema numbers allocated across branches. Schema 10 is already taken by a held branch.

## Design

Add one approval schema, 13, next to the existing schemas. Existing schemas, journals and
the startup guard semantics are unchanged.

| Field | Meaning |
| --- | --- |
| `predecessor` | `{approval_id, artifact_sha256}` of the current journal, which must be `COMMITTED`. Replaces the hard-coded chain. |
| `files` | The current per-file entries (`sha256`, `size`, `uid`, `gid`, `mode`, `before`). A null target deletes the file, and only if its `before` matches. At most 64 files. |
| `baseline_sha256` | SHA-256 of the canonical runtime manifest (sorted path, hash, size and mode) of every file under the allowed roots. The publisher recomputes it before stopping. Replaces `_prerequisites()`. |
| `services` | `dashboard` or `dashboard+collector`. Required to be `dashboard+collector` when any file under `services/` or `utils/` changes. The proxy is never restarted. |
| `dependencies` | `[{name, version}]`, checked with `importlib.metadata` before stopping and by the startup guard. Generalizes `_history_dependency()`. Installation stays an operator step using hash-pinned wheels. |

**Allowed paths:** `app.py`, `requirements.txt`, `blueprints/*.py`, `services/*.py`,
`utils/*.py`, `templates/**/*.html`, and `static/**` with the extensions css, js, svg, png,
ico or woff2. Paths with `..`, hidden components or symlinks are refused.

**Always denied:** `release_tools/`, `scripts/`, `config/`, `*.initd`, and the Intensive
Monitoring files. Publisher, unit and configuration changes stay on the existing pinned
path.

**Revert.** A revert is an ordinary schema 13 approval with before and after swapped, and the
release being reverted as its predecessor. A tracked `release_tools/revert.py` builds it from
the previous commit's Git objects. Every Level 2 package then includes its recovery archive at
no extra cost, and no recovery schema is needed.

**Tracked operator tooling** is reviewed once and reused, replacing per-release scripts:

- `release_tools/operator.py` handles verify-bundle, draft-approval, draft-lease and upload
  placement.
- `release_tools/ingress_hold.py` applies the IPv4 and IPv6 hold, runs the independent
  watchdog, and cleans up.

`operator.py release --bundle DIR` runs runbook steps 3 and 4. It makes a single
confirmation that shows the hashes, the predecessor and the scope. The approval and the lease
remain separate files because they attest different facts: the artifact versus the drain.

## Trust change

Today a reviewer approves the file list as code. Under schema 13, the allowlist and deny list
bound it, and root still approves exact hashes for every file and its expected-before state.
Approving arbitrary Python remains root code execution, exactly as today. Publisher, startup
guard, unit, configuration and credential paths cannot be reached through schema 13.

## Failure modes

| Failure | Behaviour |
| --- | --- |
| Path outside the allowlist, or on the deny list | Refused at approval parsing, before any state change |
| Another release committed since the package was built | Predecessor mismatch; refused |
| Drift in an unrelated allowed file | Baseline mismatch; refused before stopping. Operator reconciles. |
| Dependency missing or a different version | Refused before stopping; the guard blocks a later start |
| Delete target whose bytes differ | Expected-before mismatch; refused |
| Backend change marked `dashboard` only | Refused by the scope rule |
| Crash during install or start | Unchanged: fsynced journal, recorded controller and startup guard |
| Revert out of order | Predecessor check refuses. Reverts unwind in order. |
| Schema 13 publisher activation interrupted | Existing compatibility helper restores the previous modules and refuses mixed module sets |
| Guard and publisher out of step | Both import the same three modules, activated as one set |

## Compatibility and rollout

1. Implement in `release_tools/phase_s3/` with unit tests for each failure mode above.
   Estimated at about 250 lines of publisher code plus tests.
2. Run an isolated Alpine/OpenRC rehearsal: schema 13 on top of committed schema 11, a CSS
   cohort, a revert, a dependency case, a collector-scope case, and the interrupted and
   `MANUAL_INTERVENTION` cases using the existing harness.
3. Do one Level 3 release that activates the schema 13 compatibility modules through the
   existing pinned path. The journal stays `COMMITTED` at schema 11 until the first schema 13
   publication.
4. Keep schemas 1–12 accepted for journal recovery. Retire nothing.

After rollout, a Level 1 or Level 2 release needs no publisher code, no compatibility
archive and no recovery schema. It ships one application archive with its revert archive.
