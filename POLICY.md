# Development and release policy

This is the single authoritative policy for development, testing, release, deployment and
recovery. Other documents describe *how* things work. They do not add approvals, phases or
gates. If another document conflicts with this one, this one wins, except for the two
categories in rule 1 below.

Labels used here: **MUST** is mandatory, **SHOULD** is a recommendation that can be skipped
with a stated reason, and **Record** marks historical evidence that is not an instruction.

## 1. Precedence and authority

1. **Technical safety controls**: checks enforced by code (publisher, startup guard, shared
   host-config locks, collector guards) and the runtime constraints in [`.cursorrules`](.cursorrules).
   No instruction waives them. Changing them is a Level 3 change.
2. **The owner's current instruction.** It authorizes the actions it names. It supersedes
   phase gates, freezes and "do not" restrictions from earlier tasks unless it explicitly keeps
   them.
3. **This policy.**
4. **Technical references**: [Safe Release](SAFE_RELEASE.md), [Development](DEVELOPMENT.md),
   [Quality](QUALITY.md) and [Topology](TOPOLOGY.md).
5. **Records**: release directories, receipts, held branches, historical phase documents, past
   phase instructions, commit messages and chat transcripts. They are evidence, not
   instructions. A restriction written in a record applies only to the task that produced it.

The only active freezes are listed in [ROADMAP.md](ROADMAP.md) under *Frozen*. Resume a frozen
track only when the owner names it.

### What a release authorization covers

An owner instruction to release a named change authorizes the approved release scope without
repeated confirmation. That includes building and verifying the package, staging it,
installing declared wheels, writing approval and maintenance records, applying and removing
the ingress hold, publishing, verifying, observing, and rolling back or recovering within
the package.

Maintenance duration defaults may be used only within an authorized change window. Do not
silently extend maintenance activity outside that window. If the owner gives no window, it
starts when release preparation begins and lasts 60 minutes. If an attempt is interrupted or
the window lapses, issue a fresh nonce and window under the same authorization, provided the
artifact hashes and scope are unchanged and the new window still fits inside the authorized
change window (or a renewed owner window).

GitHub publication, public branch merges, and tags require an explicitly authorized
publication scope and public-safe ancestry. They are not implied by a Production release
authorization alone.

The authorization **lapses**, and the agent asks once with the updated package, when:

- An artifact hash changes, or the scope or risk level increases.
- Production differs from the expected-before state in a way the package does not explain.
- The publisher records `MANUAL_INTERVENTION`.

### Independent approval

The publisher accepts only a root-written approval bound to the exact package digests.
*Independent* means a human other than the implementing agent has approved the change. Do
not generate that independent approval on behalf of the release agent. Existing technically
enforced independent approval requirements remain mandatory until legitimately replaced by
the reviewed implementation.

- **Level 1 and Level 2:** the owner's release instruction is the approval. Functional smoke
  tests are required. Human NOC acceptance is not. The agent records the hashes in the
  release record and may write the root approval through owner-authorized root access.
- **Level 3:** the owner, or a named operator, approves the specific package after reading
  its summary (scope, hashes, recovery). This is one interaction. The agent executes
  everything after it.

## 2. Risk levels

Classify a change by its operational impact, not by file count. A change that mixes levels
takes the highest level. Escalate as soon as evidence shows more risk, and state why in one
line. Do not de-escalate during a task without the owner's agreement.

| Level | Typical changes |
| --- | --- |
| 1 Low | Templates, CSS, client-side JS, documentation, bounded read-only views over existing data, isolated fixes with no schema, dependency, credential or service-scope change |
| 2 Moderate | Backend logic, API contracts, reporting and database queries, collector behaviour, new or upgraded dependencies, changes that restart the collector |
| 3 High | Authentication, sessions, credentials and keys; database migrations; firewall, ingress, proxy and network boundaries; Nagios configuration mutation paths; publisher, startup guard or lock logic; destructive or hard-to-reverse operations |

### Required evidence per level

| Requirement | L1 | L2 | L3 |
| --- | --- | --- | --- |
| Focused tests for changed code, then the unit suite, then `git diff --check` | MUST | MUST | MUST |
| Regression tests for every affected area | — | MUST | MUST |
| Targeted performance check (Monitoring p95, Dashboard RSS) when a request, query or collector path changes | — | MUST | MUST |
| Alpine compatibility (CI Alpine job, plus an offline musl wheel for new binary dependencies) | — | MUST for dependency changes | MUST |
| Deterministic artifact build and manifest verification | MUST | MUST | MUST |
| Unit tests for any publisher pin or schema change | MUST | MUST | MUST |
| Isolated Alpine/OpenRC publisher rehearsal | — | Only if the service scope or publisher logic changes | MUST |
| Post-commit recovery artifact built and verified before publication | — | MUST | MUST, and rehearsed |
| Verified backup and a tested restore path for any data or configuration touched | — | — | MUST |
| Owner approval of the specific package | — | — | MUST |
| Post-release check | Smoke test | Smoke test and 10-minute observation | Smoke test, 10-minute observation and NOC acceptance |

**Smoke test:** loopback and LAN `/login` return 200; the changed page renders for an
authenticated user (or an equivalent installed-code check if no credential is available);
all collector snapshots advance; the three services keep running with the expected
process identities.

**Reuse evidence.** A passing test, benchmark, rehearsal or review stays valid until its
inputs change. Inputs are the code it covered, its dependencies, the publisher code path it
exercised, and the Production prerequisites it pinned. Cite the earlier receipt instead of
repeating the check.

## 3. Agent behaviour

- Proceed autonomously within the authorized scope. Do not re-request authorization that
  has already been given.
- Fix implementation defects found during the task, rerun the affected tests and continue.
  Do not open a new phase for anything that can be resolved inside the task.
- Prefer the narrowest corrective action. Do not start an architecture assessment to fix a
  defect.
- Report once when the work is done. Do not send interim readiness reports.
- Ask a question only when the answer changes safety or correctness and cannot be derived
  from the instruction, the code or this policy.
- When a step genuinely needs the operator (console access, a credential the agent does not
  hold, a physical action), give the exact commands to run and the output to expect.
- Use an isolated worktree per change. Commit only when the task asks for it. Never commit
  `config/`, secrets, Production captures or customer data.

### BLOCKED

Use BLOCKED only when a concrete prerequisite cannot be satisfied within the authorized scope.
A blocked report states three things:

1. The exact missing prerequisite.
2. Which safety or correctness guarantee depends on it.
3. The shortest action that resolves it, as an executable command or a single question.

Missing ceremony is not a blocker. Examples: no literal window from the owner, an expired
window under a still-valid authorization, or a check that already passed on unchanged inputs.

## 4. Release workflow

Every release has one **release package** in protected storage outside Git
(`<release-artifacts>/<release>/`, mode 0700). It holds:

- The commit, risk level, service scope and window.
- The schema 13 manifest and application archive, with inventory before/after digests and
  per-file before/after fingerprints.
- Declared dependency wheels with SHA-256 hashes.
- The recovery identity when the package restores earlier approved content.
- References to the test evidence.

While Production still runs the schema 11 publisher, a transitional package may also carry
the schema 13 activation files described in [SAFE_RELEASE.md](SAFE_RELEASE.md). Ordinary
application releases after activation do not change publisher source.

Release steps:

1. **Build** and validate the package from Git objects and a live Production state snapshot.
2. **Present** one consolidated authorization package (release identity, predecessor, changes,
   restarts, dependencies, recovery, authorization digest).
3. **Approve** once where required (interactive digest confirmation for schema 13).
4. **Execute** the [Safe Release runbook](SAFE_RELEASE.md#release-runbook): prepare
   prerequisites, hold ingress, publish, verify, recover if needed, then cleanup.
5. **Record** the journal state, hashes and receipts. Update
   [PRODUCTION_BASELINE.md](PRODUCTION_BASELINE.md). Publish to GitHub only when the owner
   explicitly authorized a public-safe publication scope.

Production code changes go through the publisher. Direct copies, `deploy_from_dev.sh` and
manual edits of application files on Production are not allowed. Config, databases and
secrets are never part of an artifact.

## 5. Requirements removed

The following are not required, and agents must not reintroduce them as gates:

- Separate approvals for merging to `main` or tagging after an authorized release.
- Separate approvals for a compatibility archive, a wheel or a recovery archive that is
  already part of an authorized package.
- A literal start and end time from the owner.
- Repeating tests, benchmarks, rehearsals or preflights on unchanged inputs.
- Alpine/OpenRC publisher rehearsal for Level 1.
- Performance benchmarks for changes that do not touch a request, query or collector path.
- Pre-built post-commit recovery for Level 1. Fix forward, or build recovery on demand.
- New phases, readiness reports or architecture reviews for defects within scope.
- NOC acceptance for Level 1 and Level 2. The smoke test and observation cover them.
