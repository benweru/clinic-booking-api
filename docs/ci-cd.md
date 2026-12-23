# CI/CD

The pipeline treats a double booking as the failure that must not ship. This page maps each guarantee to the gate that checks it, how to run that gate locally, and what is still inactive.

Scheduled workflows (`nightly.yml`, `mutation.yml`) run only from `main` after they are merged. Until then, rehearse the commands below.

## Pipeline

```mermaid
flowchart LR
  PR[Pull request] --> Checks[Lint, migrations, seed]
  PR --> Quality[Types, coverage, migration safety]
  PR --> Lint[Workflow lint and action lock]
  PR --> Image[Build image once]
  Image --> Verify[Race and Schemathesis on the container]
  Image --> Scan[Grype scan]
  Checks --> CiOk[ci-ok]
  Quality --> CiOk
  Lint --> CiOk
  Verify --> CiOk
  Scan --> CiOk
  CiOk --> Main[Merge to main]
  Main --> Publish[Publish the same digest to GHCR]
  Publish --> Deploy[Render deploy hook]
```

On a pull request the image is built, verified and scanned, and nothing is pushed. On `main`, the same digest is published to GHCR. The deploy job then calls the Render hook. That hook call is what `main` does today.

## Guarantees, gates, evidence

| Guarantee | Gate | Evidence |
| --- | --- | --- |
| A merge to `main` required every CI job | `ci-ok` in `.github/workflows/ci-cd.yml` | The job fails unless `checks`, `quality`, `workflow-lint` and `image` succeeded. A skipped job counts as a failure. The `default_ruleset` requires `ci-ok` on the default branch. |
| Application behaviour holds on real PostgreSQL | `checks` and `quality` jobs | `ruff`, `alembic upgrade head`, `alembic check`, seed; then strict `mypy`, `pytest` with a 92% branch coverage floor. |
| New migrations do not rewrite history unsafely | `quality.yml` migration safety | Squawk lint of new SQL; upgrade of a seeded database from the base revision; `alembic/env.py` sets `lock_timeout`. |
| Workflows stay pinned and least-privilege | `workflow-lint` | `actionlint`, `zizmor`, `gh actions-lock` verify of `.github/workflows/actions.lock`. |
| The image that would ship is the image that was tested | `image.yml` `build` then digest checks | `ci/build-image.sh` writes an OCI layout; later jobs refuse a different digest. |
| `/version` reports the commit baked into the image | `ci/verify-image.sh` | The container is started with a decoy `RENDER_GIT_COMMIT`; `/version` and the revision label must equal `GITHUB_SHA`. |
| Concurrent bookings of one slot yield one `201` and the rest `409` | Image verify, plus pytest | `scripts/demo_concurrency.py --requests 20` against the container; `tests/test_concurrency.py` on PostgreSQL. |
| Idempotent retries replay the original `201` | Same race script and `tests/test_idempotency.py` | Replay of the winning `Idempotency-Key` must return `Idempotency-Replayed: true` and the same appointment id. |
| The live container matches its OpenAPI schema | Schemathesis in `ci/verify-image.sh` | `ci/schemathesis.toml`, seed `20261223`, 100 examples. Nightly uses a fresh logged seed and 300 examples. |
| Fixable high or critical image CVEs block the build | `ci/scan-image.sh` | Grype `--only-fixed --fail-on high`. Exceptions in `ci/grype-exceptions.toml` need a reason and an expiry of at most 90 days. |
| Nightly flake and contract checks | `.github/workflows/nightly.yml` | 20 repeats of the concurrency and idempotency tests; five container races; longer Schemathesis; Grype rescan of `ghcr.io/benweru/clinic-booking-api:production`. |
| Tests notice broken booking logic | Weekly `mutation.yml` | mutmut 3.10.0 on `app/services/booking.py`, `app/services/idempotency.py` and `app/services/schedule.py`. Coverage, time-off and override rules live in `schedule.py`. Non-blocking: the score is reported, survivors do not fail the job. |

## Run each gate locally

PostgreSQL must be up. The examples assume Compose project `clinic-pr5` on port 55445.

```bash
# Tests, lint, migrations, types, coverage
export TEST_DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:55445/clinic_test
export DATABASE_URL=postgresql+psycopg://postgres:postgres@localhost:55445/clinic
export DIRECT_DATABASE_URL=$DATABASE_URL
uv sync --locked --extra dev
uv run ruff check . && uv run ruff format --check .
uv run alembic upgrade head && uv run alembic check
uv run mypy
uv run pytest --cov=app --cov-branch --cov-report=term-missing --cov-fail-under=92
python -m scripts.migration_gate lint --base origin/main
python -m scripts.migration_gate upgrade-test --base origin/main

# Repeat the race-sensitive tests
REPEAT_COUNT=20 uv run bash ci/repeat-concurrency.sh

# Image: build, verify, scan (linux/amd64)
digest=$(ci/build-image.sh /tmp/clinic-image "$(git rev-parse HEAD)")
ci/scan-image.sh /tmp/clinic-image /tmp/clinic-scan

# Production rescan (needs GHCR login). Missing tag prints a notice and exits 0.
ci/rescan-production.sh /tmp/production-image /tmp/production-scan

# Mutation testing (installs mutmut 3.10.0 outside uv.lock)
uv run bash ci/mutation.sh /tmp/mutation-report
```

`ci/verify-image.sh` needs the image by digest on a Docker network with PostgreSQL. Nightly sets `BOOKING_RACE_REPEATS=5`, `SCHEMATHESIS_SEED` to a fresh integer, and `SCHEMATHESIS_MAX_EXAMPLES=300`.

Workflow lint:

```bash
docker run --rm -v "$PWD:/repo:ro" -w /repo \
  rhysd/actionlint:1.7.12@sha256:b1934ee5f1c509618f2508e6eb47ee0d3520686341fec936f3b79331f9315667 -color
docker run --rm -v "$PWD:/repo:ro" -w /repo \
  ghcr.io/zizmorcore/zizmor:1.33.1@sha256:ecd3ffe6158de1322e05a044ed43749bee12b1dccb7e1a7859bc6ac4b2a1c516 .
gh actions-lock --no-fix
```

## Deploy and rollback

**Active on this branch:** after `ci-ok` on a push to `main`, the `deploy` job skips superseded commits, then `POST`s the Render deploy hook with `ref=$GITHUB_SHA`. The job does not wait for `/version`, does not smoke-test the live API, and does not move a `production` image tag.

**Not yet active (PR 4, Render cutover):** deploy by digest, poll `/version` until the live commit matches, read-only smoke tests on `/health/ready`, `/doctors` and `/openapi.json`, then move the `production` tag. If smoke tests fail and the Alembic head is unchanged, redeploy the previous `production` digest. If the migration head changed, fix forward: `scripts/start.sh` runs `alembic upgrade head`, and an older image would crash on a revision it does not know. If the new image never becomes healthy, Render keeps the old one running.

Until the cutover, Render still builds from Git, and the nightly production rescan will notice that the `production` tag is missing.

The repository is public. On `main`, `image.yml` stores build provenance and SBOM attestations when visibility is public. Those attestations are not yet used to gate a deploy.

## What is deliberately left out

- **Kubernetes.** One free-tier web service does not need a cluster.
- **Canary releases.** There is one production instance. A canary would split traffic that this service does not have.
- **A staging environment.** The image is verified as a container in CI. A second Render service would double cost and still not be production.

## Known limits

- `main` still deploys by calling the Render hook. Success of that deploy is not checked.
- Several Schemathesis operations may answer `409` or `422` to schema-valid input. The reasons are in `ci/schemathesis.toml`. No check is disabled.
- Grype ignores vulnerabilities that have no fix. Unfixed findings in the Debian base image can still be present.
- The concurrency demo writes patient rows. It runs against the CI container, not against production.
- Nightly and weekly workflows cannot be proven on GitHub until they exist on the default branch.
- Mutation testing does not fail the weekly job when mutants survive. It also does not mutate HTTP handlers or migrations.

## What the audit found

Checked against `origin/main` at `5ccfdff` and the live repository settings at the start of this work:

- **`main` had no active branch rules that protect merges.** Ruleset `default_ruleset` was marked active, but `conditions.ref_name.include` was empty, so it applied to no branch. Classic branch protection on `main` returned "Branch not protected".
- **Deploys were never verified.** `.github/workflows/ci-cd.yml` on `main` called the Render hook and exited.
- **Builds were unpinned.** `main` installed with `pip install -e ".[dev]"`, used `actions/checkout@v4` and `postgres:16-alpine` without a digest, and had no `uv.lock`.
- **Migrations had no lock timeout.** `alembic/env.py` on `main` did not set `lock_timeout`.

Since that audit, `main` has locked builds, quality and image gates, a `lock_timeout` on migrations, a public repository, and a `default_ruleset` that targets the default branch and requires `ci-ok`. Deploys are still unverified. Verified deploys and the Render image cutover are still outstanding.

## DORA metrics, from real runs

Do not quote figures until there is enough history after the pipeline is on `main`.

- **Lead time for changes:** for each merged pull request, `merged_at` minus the first commit authored date on that PR. Median over a stated window.
- **Deployment frequency:** count successful `deploy` jobs on `main` in that window, divided by the number of days. After PR 4, count only deploys whose smoke tests passed.
- **Change failure rate:** failed production deploys divided by all production deploys. After PR 4, a deploy that rolls back or stays red is a failure even if the old version kept serving.
- **Failed deployment recovery time:** from the first failed production deploy to the next successful one.

Sources: GitHub pull request timestamps, and the Actions API for workflow runs of `CI/CD` on `refs/heads/main`. Use the same window for every metric, and say when the window starts.

## Interview talking point

> "I treated the pipeline as part of the product. A double booking is the worst bug this system can have, so every release has to survive a booking race in the real container before it ships. Production runs the exact image that passed, and I can prove which commit built it."

The last sentence is the goal of the verified-deploy work. Until PR 4 and the Render cutover are live, production still follows the Git deploy hook, and `/version` on the live service is not yet the proof.
