# ci-engine

Reusable GitHub Actions CI & Release orchestration workflows pinned via moving tag `@v1`.

## Design

- **Zero-wait quick checks**: `quick` and `plan` start simultaneously with no dependency between them. Lint/typecheck feedback never waits for Postgres containers, test shards, or browsers.
- **Content-addressed pass receipts (`refs/ci-pass/<tree>`)**: On full pass, `gate` records `refs/ci-pass/<HEAD^{tree}>` pointing to the tested commit. Identical tree hashes never re-run tests twice.
- **Workflow cap enforcement**: Optionally enforces that `.github/workflows/` contains only `ci.yml` and optional `release.yml`, preventing workflow sprawl.
- **Measured LPT sharding**: `scripts/distribute_shards.py` extracts real per-file durations from JUnit XML and distributes test files across shards using Longest-Processing-Time-first (LPT) scheduling.
- **Receipt-gated releases**: `release.yml` accepts only a 40-character commit SHA that is an ancestor of `origin/main` **and** has an existing `refs/ci-pass/<tree>` receipt on `origin`.

## Quick Start

1. Copy [`templates/ci-caller.yml`](templates/ci-caller.yml) to `.github/workflows/ci.yml` in your repository.
2. Optionally copy [`templates/release-caller.yml`](templates/release-caller.yml) to `.github/workflows/release.yml`.
3. Implement `scripts/ci.sh` in your repository with the contract below.

### `scripts/ci.sh` Contract

Your repository owns build/test/deploy logic via a single entrypoint script:

```bash
scripts/ci.sh quick                 # Fast lint, format, typecheck, static analysis
scripts/ci.sh test <shard>/<total>  # Unit/integration tests for 0-indexed shard (e.g. 0/4)
scripts/ci.sh e2e <shard>/<total>   # E2E browser tests for 0-indexed shard (e.g. 0/2)
scripts/ci.sh deploy <40-char-sha>  # Deploy verified commit (called by release.yml)
```

When `test` or `e2e` produces JUnit XML, convert it to `/tmp/ci_timings_<shard>.json` using `scripts/distribute_shards.py extract-junit` and the workflow will automatically upload it as an artifact (`ci-timings-<shard>`).

## Reusable Workflows

### `.github/workflows/ci.yml`

| Input | Type | Default | Description |
|---|---|---|---|
| `runner` | string | `ubuntu-24.04` | GitHub Actions runner label |
| `needs_postgres` | boolean | `false` | Start PostgreSQL service container on `127.0.0.1:55432` |
| `postgres_image` | string | `pgvector/pgvector:pg17` | PostgreSQL container image |
| `postgres_user` | string | `postgres` | PostgreSQL user (`PGUSER`) |
| `shards` | number | `1` | Number of parallel test shards |
| `e2e_shards` | number | `0` | Number of parallel E2E shards (`0` disables E2E) |
| `e2e_paths_regex` | string | `^(frontend\|frontend-source\|web\|apps/web\|ui\|tests/e2e)/` | Changed-path regex that triggers E2E |
| `python_version` | string | `""` | Python version to install (empty skips setup) |
| `node_version` | string | `""` | Node.js version to install (empty skips setup) |
| `use_pnpm` | boolean | `false` | Install pnpm and cache its store |
| `node_cache_path` | string | `package-lock.json` | Lockfile path for Node/pnpm cache keys |
| `ci_script` | string | `scripts/ci.sh` | Repo-local CI script path |
| `enforce_workflow_cap` | boolean | `true` | Enforce max 2 workflows (`ci.yml`, `release.yml`) |
| `run_e2e_force` | boolean | `false` | Force E2E shards to run |

**Permissions**: Pass `permissions: contents: write` in the caller workflow so `gate` can push `refs/ci-pass/<tree>`. If the token is read-only (or on fork PRs), `gate` logs a notice and succeeds cleanly.

### `.github/workflows/release.yml`

| Input | Type | Default | Description |
|---|---|---|---|
| `ref` | string | *(required)* | Exact 40-character lowercase hex SHA |
| `dry_run` | boolean | `true` | Validate ancestry & pass receipt without deploying |
| `ci_script` | string | `scripts/ci.sh` | Repo-local script accepting `deploy <sha>` |
| `runner` | string | `ubuntu-24.04` | GitHub Actions runner label |

## Shard Distribution Helper (`scripts/distribute_shards.py`)

Zero-dependency Python 3 script:

```bash
# 1. Extract measured per-file durations from JUnit XML (pytest, vitest, playwright)
python3 scripts/distribute_shards.py extract-junit \
  --junit reports/pytest.xml reports/vitest.xml \
  --out /tmp/ci_timings_0.json

# 2. Merge shard timing files
python3 scripts/distribute_shards.py merge \
  --inputs /tmp/ci_timings_0.json /tmp/ci_timings_1.json \
  --out .ci-timings.json

# 3. Select files for shard 0 of 4 using LPT balancing
python3 scripts/distribute_shards.py select \
  --shard 0/4 \
  --timings .ci-timings.json \
  tests/test_*.py
```
