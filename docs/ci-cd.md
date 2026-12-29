# CI/CD

The pipeline treats a double booking as the failure that must not ship. This page maps each guarantee to the gate that checks it and how to run that gate locally.

Scheduled workflows (`nightly.yml`, `mutation.yml`) run only from `main`. Rehearse the commands below locally. After the fix at `3dfa01d`, the scheduled [Nightly run on 2026-12-28](https://github.com/benweru/clinic-booking-api/actions/runs/52269981352) passed all three jobs on `dbf5173`.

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
  Publish --> Deploy[Attest, deploy digest, smoke test]
```

On a pull request the image is built, verified and scanned, and nothing is pushed. On `main`, the same digest is published to GHCR. The deploy job then verifies the image attestation, asks Render to deploy that digest, waits for `/version`, and smoke-tests the live API.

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

After `ci-ok` on a push to `main`, the `deploy` job skips superseded commits, verifies the image's build attestation, and asks Render to deploy that exact digest. It polls `/version` until the live commit matches, then runs read-only smoke tests on `/health/ready`, `/doctors` and `/openapi.json`. Only after those checks pass does it move the `production` tag.

If smoke tests fail and the Alembic head is unchanged, the job redeploys the previous `production` digest. If the migration head changed, it prints fix-forward instructions: `scripts/start.sh` runs `alembic upgrade head`, and an older image would crash on a revision it does not know. If the new image never becomes healthy, Render keeps the old one running. The job stays red either way.

The repository is public. On `main`, `image.yml` stores build provenance and SBOM attestations. The deploy job verifies those attestations before it asks Render to deploy.

## Lockfiles and urgent dependency updates

After changing dependencies in `pyproject.toml`, run `uv lock` and commit `uv.lock`. After adding or changing a `uses:` line, run `gh actions-lock` ([extension](https://github.com/github/gh-actions-lock)) and commit `actions.lock`. CI fails if either file is out of date.

`uv lock` ignores releases less than 7 days old (`exclude-newer` in `pyproject.toml`). This also blocks Dependabot security updates to a version that new. To take an urgent fix sooner:

1. Add an exception under `[tool.uv]`, with a comment linking the advisory: `exclude-newer-package = { somepackage = false }`. List companion packages too, such as `psycopg` and `psycopg-binary`.
2. Run `uv lock --upgrade-package somepackage` and commit `pyproject.toml` and `uv.lock` together.
3. Once the release is 7 days old, remove the exception, run `uv lock` and commit both files again.

To run the migration gates locally before opening a PR (the second one recreates `clinic_upgrade_test`):

```bash
python -m scripts.migration_gate lint --base origin/main
python -m scripts.migration_gate upgrade-test --base origin/main
```

## Render + Neon production setup

1. **Create a Neon PostgreSQL project** and copy both connection strings (using the `postgresql+psycopg://` driver prefix):
   - `DATABASE_URL` — Neon **pooled** connection string (used by FastAPI workers).
   - `DIRECT_DATABASE_URL` — Neon **direct (unpooled)** connection string (used by Alembic migrations).
2. **Point the existing Render Web Service at the GHCR image** (Settings > Build > Source). Image-backed services do not auto-deploy when a tag moves; GitHub Actions triggers each deploy through the deploy hook, passing the exact digest as `imgURL`. After the first verified deploy has moved the `production` tag, set the service image to `ghcr.io/benweru/clinic-booking-api:production` so a restart pulls the last image that passed its smoke tests. Until that tag exists, use the digest or commit tag that `main` published:
   - **Runtime:** a prebuilt image. The image runs as non-root `appuser` and binds uvicorn to `0.0.0.0:$PORT`.
   - **Health Check Path:** `/health`
   - **Environment Variables:** Set `DATABASE_URL` and `DIRECT_DATABASE_URL`. Leave `GIT_SHA` unset so `/version` reports the commit baked into the image.
   - **Migrations:**
     - On **Render Free tier** (no Pre-Deploy Command): set **Docker Command** to `sh scripts/start.sh` so migrations run before uvicorn starts.
     - On **paid Render tiers**: leave the default Dockerfile `CMD` and set **Pre-Deploy Command** to `alembic upgrade head`.
3. **Wire the GitHub Actions Deploy Hook:** Copy the Render service's **Deploy Hook URL** and save it as the `RENDER_DEPLOY_HOOK_URL` secret of the `production` environment in GitHub, limited to `main`. Image-backed services reject a Git `ref` and expect a URL-encoded `imgURL`.
4. **Seed Neon once:** After the first deploy finishes running migrations, seed Neon from your local machine (Render Free tier has no SSH or dashboard shell):
   ```bash
   DATABASE_URL="<neon-pooled-url>" DIRECT_DATABASE_URL="<neon-direct-url>" python -m app.db.seed
   ```
   (Safe to re-run — seeding is idempotent and preserves any customized doctor working hours.)

## What is deliberately left out

- **Kubernetes.** One free-tier web service does not need a cluster.
- **Canary releases.** There is one production instance. A canary would split traffic that this service does not have.
- **A staging environment.** The image is verified as a container in CI. A second Render service would double cost and still not be production.

## Known limits

- A later Render restart pulls whatever image URL the service settings currently name. After `:production` exists, those settings should point at `ghcr.io/benweru/clinic-booking-api:production`.
- Several Schemathesis operations may answer `409` or `422` to schema-valid input. The reasons are in `ci/schemathesis.toml`. No check is disabled.
- Grype ignores vulnerabilities that have no fix. Unfixed findings in the Debian base image can still be present.
- The concurrency demo writes patient rows. It runs against the CI container, not against production.
- Nightly is scheduled daily at 02:17 UTC, and GitHub can start scheduled runs hours late. The first three scheduled runs, from 2026-12-25 to 2026-12-27 on `c0ba55f`, failed because `crane pull --format=oci` writes an OCI layout directory, not a tar archive, and because Nightly Schemathesis found request strings that violated published `maxLength` but passed trim-then-length validation. The fix landed on `main` at `3dfa01d`. On 2026-12-28, the [first scheduled run after the fix](https://github.com/benweru/clinic-booking-api/actions/runs/52269981352) passed on `dbf5173`: all 20 concurrency and idempotency repeats, five container races, 2,105 Schemathesis cases with seed `592817215`, and the production rescan with no fixable high or critical findings.
- Mutation testing does not fail the weekly job when mutants survive. It also does not mutate HTTP handlers or migrations.
- The first weekly [mutation run on 2026-12-28](https://github.com/benweru/clinic-booking-api/actions/runs/52293939118) reported 100% (1,002 of 1,002 mutants killed), but that score is not reliable. `ci/mutation.sh` lets mutmut run one worker per CPU against the same `clinic_test` database. PostgreSQL logged 440 deadlocks during that phase, each involving the `TRUNCATE` that resets the tables between tests. A mutant whose tests fail from that interference is counted as killed. Running `mutmut run --max-children 1`, or giving each worker its own database, would remove the interference.

## What the audit found

Checked against `origin/main` at `5ccfdff` and the live repository settings at the start of this work:

- **`main` had no active branch rules that protect merges.** Ruleset `default_ruleset` was marked active, but `conditions.ref_name.include` was empty, so it applied to no branch. Classic branch protection on `main` returned "Branch not protected".
- **Deploys were never verified.** `.github/workflows/ci-cd.yml` on `main` called the Render hook and exited.
- **Builds were unpinned.** `main` installed with `pip install -e ".[dev]"`, used `actions/checkout@v4` and `postgres:16-alpine` without a digest, and had no `uv.lock`.
- **Migrations had no lock timeout.** `alembic/env.py` on `main` did not set `lock_timeout`.

Since that audit, `main` has locked builds, quality and image gates, a `lock_timeout` on migrations, a public repository, a `default_ruleset` that targets the default branch and requires `ci-ok`, and verified digest deploys after the Render image cutover.

## DORA metrics, from real runs

Do not quote figures until there is enough history after the pipeline is on `main`.

- **Lead time for changes:** for each merged pull request, `merged_at` minus the first commit authored date on that PR. Median over a stated window.
- **Deployment frequency:** count successful `deploy` jobs on `main` in that window, divided by the number of days. Count only deploys whose smoke tests passed.
- **Change failure rate:** failed production deploys divided by all production deploys. A deploy that rolls back or stays red is a failure even if the old version kept serving.
- **Failed deployment recovery time:** from the first failed production deploy to the next successful one.

Sources: GitHub pull request timestamps, and the Actions API for workflow runs of `CI/CD` on `refs/heads/main`. Use the same window for every metric, and say when the window starts.

## Interview talking point

> "I treated the pipeline as part of the product. A double booking is the worst bug this system can have, so every release has to survive a booking race in the real container before it ships. Production runs the exact image that passed, and I can prove which commit built it."

The last sentence is now the deploy path: production runs the attested digest, and `/version` reports the commit baked into that image.
