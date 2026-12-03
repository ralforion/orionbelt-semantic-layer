#!/usr/bin/env bash

# SPDX-FileCopyrightText: RALFORION d.o.o.
#
# SPDX-License-Identifier: BUSL-1.1

# End-to-end runner for the Dremio ↔ OBSL pgwire compat suite.
#
# Brings up both containers, waits for the Dremio REST API to respond,
# runs the dremio-marked pytest suite, and tears everything down.
#
# Usage:
#   tests/integration/dremio/run.sh              # build, run, teardown
#   KEEP_STACK=1 tests/integration/dremio/run.sh # leave containers up afterwards
#   NO_BUILD=1 tests/integration/dremio/run.sh   # skip docker compose build

set -euo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" &>/dev/null && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../../.." &>/dev/null && pwd)"
COMPOSE_FILE="$SCRIPT_DIR/docker-compose.yml"

cd "$REPO_ROOT"

cleanup() {
    if [[ -z "${KEEP_STACK:-}" ]]; then
        echo "Tearing down compose stack..."
        docker compose -f "$COMPOSE_FILE" down -v --remove-orphans >/dev/null 2>&1 || true
    fi
}
trap cleanup EXIT

if [[ -z "${NO_BUILD:-}" ]]; then
    # The image bakes the commerce DuckDB seed in only when the file exists
    # (the Dockerfile COPY makes it optional for the public image), so a
    # missing seed builds an OBSL with the model and no data. The seed is
    # gitignored; regenerate it (reproducible synthetic data) before building.
    if [[ ! -f examples/orionbelt_1_commerce.duckdb ]]; then
        echo "Generating demo DuckDB seed (examples/orionbelt_1_commerce.duckdb)..."
        uv run python scripts/build_demo_duckdb.py
    fi

    echo "Building OBSL image..."
    docker compose -f "$COMPOSE_FILE" build
fi

# obsl-auth reads its identity provider's keys once, at startup: make them first.
uv run python -m tests.integration.dremio.sign_in

echo "Starting compose stack..."
docker compose -f "$COMPOSE_FILE" up -d

echo "Waiting for Dremio REST API (max ~3 min)..."
for _ in {1..90}; do
    if curl -fsS http://localhost:19047/apiv2/server_status >/dev/null 2>&1; then
        break
    fi
    sleep 2
done

# These three now match the conftest defaults, so a plain `pytest -m dremio`
# against this stack works too. Kept explicit: this script pins what it built.
echo "Running pytest -m dremio..."
DREMIO_REST_URL="http://localhost:19047" \
OBSL_PGWIRE_HOST="obsl" \
OBSL_MODEL_NAME="orionbelt_1_commerce" \
    uv run pytest -m dremio tests/integration/dremio/ "$@"
