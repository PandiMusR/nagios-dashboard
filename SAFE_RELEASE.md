# Safe Release Publisher

This document is the technical reference and command runbook for publishing to Production.
The [policy](POLICY.md) decides when a release is allowed and what evidence it needs. The
installed state is kept outside this repository. The versioned
implementation is `release_tools/phase_s3/`.

The publisher format is schema 13. Schema 11 and schema 12 recovery artifacts stay preserved
outside application releases. A restore package must not reinstate a revoked credential or
an older session signer.

## Enforced controls

These checks are implemented in code. Every control in this table is retained, and none of
them can be skipped by instruction.

| Control | Schema 11 location | Schema 13 location | Effect |
| --- | --- | --- | --- |
| Root-only fixed entry point | `scripts/nagios-release-approved` | same wrappers; `generic.main` routes | Callers cannot select paths or commands |
| Approval bound to exact digests | `approval_document()` | schema 13 `approval_document()` binds manifest and package digests | Tampered or unbound approvals are refused |
| Expected-before / inventory drift | `_matches()` | whole-tree inventory before/after digests | Unknown Production changes block publication |
| Artifact integrity and safe members | `artifact_files()` | `artifact_members()` (USTAR, no links, ownership/mode pinned) | Tampered archives are refused |
| Allowlist / protected paths | cohort file set | `writable()` / `PROTECTED` (no Intensive, no proxy module) | Paths outside managed runtime scope are refused |
| Dependency prerequisites | `_history_dependency()` | `installed_dependencies()` + bundled wheels | Missing or wrong versions block publication |
| Service scope | Dashboard, or Dashboard+collector for schemas 8/9 | import-closure mapping; proxy-affecting releases refused | Only affected managed services restart |
| Maintenance lease | `_maintenance()` | same attestation, written by the operator tool | No publication without drain attestation |
| Persistent lock, verified backups, one-time nonce, journaled phases, gated controller, automatic pre-commit rollback, startup guard | `Publisher` / `OpenRCServices` | `ManifestPublisher` / `ManifestServices` | Same safety properties |
| Operational data protection | backups cover only code paths | inventory excludes `config/`, databases, logs, caches, credentials | Data and secrets are never replaced by a release |

Publication never restarts `nagios-proxy`. Schema 13 refuses any release whose import
closure affects the proxy. Validation reads only `/login` and `/static/css/login.css` over
loopback, checks process continuity, credential metadata and snapshot advancement.

## Schema 13 model

- **Format 13** is the publisher format. It is separate from the release identity
  (`release_id`, monotonic `sequence`, `manifest_sha256`).
- The **manifest** carries predecessor identity, commit, artifact digest, inventory before
  and after, per-file before/after fingerprints, explicit additions and removals, dependency
  prerequisites, service scope and recovery information (`forward` or `restore`).
- The **approval** binds `manifest_sha256` and `package_sha256` (manifest + artifact +
  wheels). The artifact cannot grant privileges, expand the allowlist or override safety
  controls.
- **Post-commit recovery** is an ordinary authorized release with `recovery.kind=restore`.
  It keeps the monotonic sequence and journal history, preserves databases and records, and
  verifies dependency compatibility against the recorded target.
- Ordinary application releases do not require publisher source changes.

## Schema 13 release runbook

Production SSH uses the operator host and port. The login shell may not be a POSIX shell; pipe scripts through
`sh -s`.

### On Development

```sh
# Read-only Production snapshot (after schema 13 activation):
ssh -p <ssh-port> <operator>@<production-host> /usr/local/sbin/nagios-release-operator state > state.json

python3 -B -c 'import sys; sys.path.insert(0,"."); from release_tools.phase_s3.bundle import main; raise SystemExit(main())' \
  --repo . --base <installed-commit> --commit <release-commit> --state state.json \
  --release-id <id> --sequence <n> --output <release-artifacts>/<release> \
  [--wheel path.whl] [--dependency name==version] [--restore '<identity-json>']
```

### On Production (after activation)

```sh
scp -p -P <ssh-port> -r <release-artifacts>/<release> \
  <operator>@<production-host>:<release-directory>/<release>
ssh -p <ssh-port> <operator>@<production-host> sh -s <<'EOF'
set -eu; umask 077; cd <release-directory>/<release>
/usr/local/sbin/nagios-release-operator review .
/usr/local/sbin/nagios-release-operator approve . --minutes 60   # types first 12 of package digest
/usr/local/sbin/nagios-release-operator deploy .
/usr/local/sbin/nagios-release-operator status
EOF
```

`deploy` installs declared wheels and stages the upload before applying the ingress hold,
arms a detached tracked watchdog, drains with three quiet samples, writes the lease, runs
`/usr/local/sbin/nagios-release-approved`, requests cleanup and verifies the hold is gone.
Interrupted SSH sessions, agent termination or approval expiry release the hold once the
publisher is in a safe terminal state (`COMMITTED`, `ROLLED_BACK` or `ABORTED`), the lock is
free and loopback health passes. `MANUAL_INTERVENTION` keeps the hold. A root crontab line
runs `nagios-release-operator sweep` every minute as a backstop.

Do not generate independent approval on behalf of the release agent. Do not create
per-release watchdog scripts.

### Resume after interruption

```sh
/usr/local/sbin/nagios-release-operator resume --until YYYY-MM-DDTHH:MM:SSZ
```

Requires the retained hold, an interactive `RESUME` confirmation and an owner-authorized
expiry inside the maximum window.

## Schema 13 activation (minimal) and rollback

Activation is a Level 3 publisher change. Production stays read-only until the owner
authorizes it. Preserve schema 11/12 artifacts.

**Package contents** (built from this branch): `generic.py`, `bundle.py`, `operator_tool.py`,
`operator_entry.py`, updated `entry.py` / `guard_entry.py`, `scripts/nagios-release-operator`,
`activation.py` and `SHA256SUMS`.

```sh
# On Production, after independent review of the activation package:
python3 -IB ./activation.py install --lan-address <lan-address> --probe-user <probe-user>
# Adds /etc/nagios-release/operator.json and a root crontab sweep line.
# Does not restart services. Startup guard must pass before and after.
```

**Rollback to schema 11 entry points** is allowed only while no schema 13 journal exists.
This was verified on Production before any schema 13 journal: rollback restored the schema
11 entry points, the startup guard passed, and no service restarted. Reinstall then
restored schema 13.

```sh
python3 -IB ./activation.py rollback
```

### Publisher-engine repair after the first schema 13 journal

This is repair of the publisher programs. It is not an application restore.

Do not run `activation.py rollback` after a schema 13 journal exists. The schema 11 guard
cannot read journal schema 2. Do not edit `current.json`, `sequence.json`, release records,
or `used/` receipts.

Repair by putting back the same checksum-pinned activation files:

```sh
cd <activation-package> && sha256sum -c SHA256SUMS
python3 -IB ./activation.py install --lan-address <lan-address> --probe-user <probe-user>
/usr/local/sbin/nagios-release-startup-guard
```

`install` is safe when the entry points are already the pinned schema 13 files, or are
still the exact schema 11 files saved at activation. If a file matches neither, replace
that file from this package after `sha256sum -c`, then run the startup guard. Leave the
services running. A failed guard means the engine files are still wrong; correct them
from the package before the next service start. The package's `operator_tool.py` runs
the startup guard before installing dependency wheels, matching the installed engine.

An ordinary application restore is a later schema 13 release with `recovery.kind=restore`.
It publishes previously approved application content and does not replace the publisher
engine.

## Schema 11 runbook (historical)

Schema 13 is the installed Production publisher. The schema 11 package under
`<release-artifacts>/phase-stage-history-recovery/`
remains the historical lineage. Current releases use the schema 13 runbook above.

## Recovery

**Before commit.** Automatic single rollback restores code bytes and metadata, starts the
scoped services, verifies them and records `ROLLED_BACK`. Persistent data is never restored.
A retry needs a fresh approval and the next free sequence number.

**After commit.** Build and publish an ordinary schema 13 restore package that reproduces the
recorded inventory of the target release. No separate recovery schema is required.

### `MANUAL_INTERVENTION`

Unknown code changes, failed backups, stop uncertainty, a failed rollback or an unresolved
service operation record `MANUAL_INTERVENTION`. Ingress stays held. Never edit the journal,
delete `used/` receipts or remove lock files. Follow the controller-recovery procedure below
only after proving lineage and quiescence.

```json
{"schema": 1, "approval_id": "<pending approval ID>", "operation_id": "<pending operation nonce>",
 "operation_sha256": "<sha256sum of state/service-operation.json>", "expires_at": 0,
 "quiescent": true, "dashboard_stopped": true, "uncertain_processes_terminated": true}
```

## Installed layout

| Path | Requirement |
| --- | --- |
| `/usr/local/libexec/nagios-release/` | Publisher package and entry points, root-owned, no group or other write |
| `/usr/local/sbin/nagios-release-{approved,startup-guard,operator}` | Fixed wrappers |
| `/etc/nagios-release/` (0700) | `approval.json`, `maintenance.json`, `operator.json`, `controller-recovery.json` |
| `/var/lib/nagios-release/state/` (0700) | Journal, staging, backups, receipts, events, release records, sequence |
| `/var/lib/nagios-release/ingress/` (0700) | Tracked hold attempts and watchdog receipts |
| `/var/lib/nagios-release/incoming/<probe-user>/` (0730, group `<probe-user>`) | Uploads named `<approval_id>.tar`, owned by the upload UID, mode 0600 |
| `/svr/dashboard-nagios/config/host_config_locks/` (0700) | Shared lock files. Never delete them. |

## Developing publisher changes

```sh
python3 -B -m unittest discover -s tests -p 'test_*release*.py'
sh -n scripts/nagios-release-approved && sh -n scripts/nagios-release-startup-guard
sh -n scripts/nagios-release-operator
# Isolated Alpine/OpenRC rehearsal (schema 13):
scripts/rehearse_manifest/run.sh /tmp/rehearse-manifest-evidence
```

## Remaining limitations

- Schema 13 is the installed Production publisher. Rollback to the schema 11 entry points
  is not available after the first schema 13 journal.
- Ingress holds remain mandatory for every release until an alternative drain guarantee is
  proven; the Dashboard restart cannot detect in-flight mutations or builds by itself.
- Proxy-affecting releases remain Level 3 / out of scope for the generic publisher.
- Intensive Monitoring paths stay protected and frozen.
- Failed attempts consume their sequence number; retries need the next sequence.
- Activation rollback to schema 11 is possible only before the first schema 13 journal.
