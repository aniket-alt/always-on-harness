#!/usr/bin/env bash
# Dev launcher: worker + scheduler in the background, console chat in front.
# For the real thing use docker compose; this is for iterating fast.
set -euo pipefail
cd "$(dirname "$0")"
export PYTHONPATH="$PWD"
[ -f .env ] && set -a && . ./.env && set +a

python3 -m harness.agentctl init

python3 -m harness.worker    & WORKER=$!
python3 -m harness.scheduler & SCHED=$!
trap 'kill $WORKER $SCHED 2>/dev/null || true' EXIT INT TERM

echo "worker=$WORKER scheduler=$SCHED  (engine=${HARNESS_ENGINE:-claude})"
sleep 0.5
python3 channels/console.py
