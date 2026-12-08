#!/usr/bin/env bash
set -euo pipefail

project_root=$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)

# GitHub-hosted jobs have isolated workspaces, so they do not need a host
# lock. Keep the lock for local runs, where multiple checks may share a tree.
if [[ "${RUNNER_ENVIRONMENT:-}" != "github-hosted" ]]; then
    # Keep the lock outside target/: CI cleanup removes build directories. The
    # descriptor survives exec so bootstrap's EXIT cleanup still holds the lock.
    command -v flock >/dev/null || {
        echo "error: flock is required to prevent concurrent local CI runs" >&2
        exit 1
    }
    exec 9>"$project_root/.infra/ci-check.pid.lock"
    if ! flock -n 9; then
        echo "error: CI is already running for this crate: $project_root" >&2
        exit 1
    fi
    # Do not unlink the lock file: waiters must always lock the same inode.
fi

worker_package="$project_root/worker/package.json"
if [[ -f "$worker_package" ]] && grep -Eq '"build:test-worker"[[:space:]]*:' "$worker_package"; then
    command -v node >/dev/null || { echo "error: Node.js is required to build the test worker" >&2; exit 1; }
    command -v corepack >/dev/null || { echo "error: Corepack is required to build the test worker" >&2; exit 1; }
    (
        cd "$project_root/worker"
        corepack pnpm install --frozen-lockfile --ignore-scripts
        corepack pnpm run build:test-worker
    )
fi

exec "$project_root/.infra/bootstrap.sh" .infra/bin/ci-check.sh "$@"
