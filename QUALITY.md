# Repository quality checks

The [quality workflow](.github/workflows/quality.yml) runs for pull requests targeting `main`
and pushes to `main`. The five jobs use GitHub-hosted Ubuntu runners with a read-only contents
token and checkout credential persistence disabled. Jobs have time limits and superseded runs for
the same ref are canceled. The workflow uses synthetic data and builds release checks in temporary
directories. [POLICY.md](POLICY.md) says which checks each risk level requires. A local run of the
same command counts as evidence when GitHub CI is unavailable.

| Required check | Coverage |
| --- | --- |
| Python, JavaScript and release checks | Compile tracked Python, import selected runtime modules, check tracked JavaScript with Node, run the existing unittest suite, and verify deterministic release manifests and archives using a synthetic Git cohort. |
| Alpine regressions | Run the same unittest suite on Alpine 3.21 with OpenRC and Git installed, using an isolated container and its own init process. |
| Chromium smoke | Run the existing Monitoring browser harness at 10,000 synthetic hosts. The outage case covers the table, CSV, stage action, alarms, and wall view. |
| Static checks and dependency audit | Compare Ruff, Bandit, and pip-audit results with the reviewed finding baseline. |
| Secret scan | Scan commits introduced since the target base with checksum-pinned Gitleaks. |

## Run on Development

Use Python 3.12, Node 22, and a standalone checkout with full Git history. Install application
dependencies and scanner tools in separate virtual environments. The CI constraints apply only
to quality runs.

```sh
python3 -m venv /tmp/nagios-ci-runtime
/tmp/nagios-ci-runtime/bin/python -m pip install -r requirements.txt -c .github/ci/runtime-constraints.txt
/tmp/nagios-ci-runtime/bin/python -B -m scripts.ci.check_sources
/tmp/nagios-ci-runtime/bin/python -B -m unittest discover -s tests -p 'test*.py' -v
/tmp/nagios-ci-runtime/bin/python -B -m scripts.ci.check_release
/tmp/nagios-ci-runtime/bin/python -B scripts/benchmark_collector.py --hosts 10000 --users \
  --cgi-delay-ms 0 --browser "$(command -v google-chrome)"

python3 -m venv /tmp/nagios-ci-tools
/tmp/nagios-ci-tools/bin/python -m pip install -r .github/ci/quality-requirements.txt
PATH="/tmp/nagios-ci-tools/bin:$PATH" /tmp/nagios-ci-tools/bin/python -B -m scripts.ci.check_quality \
  --runtime-python /tmp/nagios-ci-runtime/bin/python

sh .github/ci/run-alpine.sh
sh .github/ci/install-gitleaks.sh /tmp/nagios-ci-bin
PATH="/tmp/nagios-ci-bin:$PATH" sh .github/ci/check-secrets.sh origin/main
```

The Alpine build context contains dependency specifications. The test container mounts the
checkout read-only, copies it into a temporary filesystem and runs with networking disabled.
Runtime import checks avoid the bootstrap in `app.py`, which can initialize LDAP and persistent
state. Release checks use a temporary synthetic Git cohort with the schema 9 layout. They run the
application and publisher builders twice and compare archives and manifests byte for byte. The application validator also
checks that a corrupt archive is rejected.

## Existing findings

Ruff scans all tracked Python. Bandit scans tracked application and tooling Python, excluding
synthetic unittest code. The audit queries PyPI for the versions actually installed in the
isolated runtime environment. Static findings are keyed by file, rule, normalized source-line
fingerprint, and count. Dependency findings are keyed by package, version, and advisory ID.
Additional findings fail the job. Update the baseline after reviewing the specific changes.

Gitleaks scans newly introduced history. Review the same objects for internal operating
information, private captures, credentials and customer data before public submission. Keep
original release objects and environment-specific evidence in operator storage.

## Protect main

Enable a `main` ruleset after the workflow is available and its checks have run on GitHub.
Require PR review and the five named checks with an up-to-date branch. Dismiss stale approvals,
block force pushes and deletion, and require an authorized maintainer to review workflow,
scanner policy, baseline, and release procedure changes. Keep bypass access restricted.
Production publication is authorized under [POLICY.md](POLICY.md), not by merging.
