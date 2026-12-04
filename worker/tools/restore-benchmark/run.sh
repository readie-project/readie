#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../../.."
checkpoint=${1:?Usage: run.sh CHECKPOINT_ID [SAMPLES]}
samples=${2:-10}
if [[ ! "$samples" =~ ^[1-9][0-9]*$ ]]; then
    echo "SAMPLES must be a positive integer" >&2
    exit 2
fi
: "${READIE_CPU_CHECKPOINTS_DIR:?Set the checkpoint directory}"
test -d "$READIE_CPU_CHECKPOINTS_DIR/$checkpoint"
printf 'Checkpoint source: %s\n' "$READIE_CPU_CHECKPOINTS_DIR"
project="readie-restore-bench-$(openssl rand -hex 6)"
export READIE_AUTH_TOKEN
READIE_AUTH_TOKEN=$(openssl rand -hex 32)
report="$PWD/.build/$project"
mkdir -p "$report"
compose=(docker compose --env-file /dev/null --project-directory "$PWD"
    -f worker/tools/restore-benchmark/compose.yml -p "$project")
if [[ ${READIE_RESTORE_USE_CACHE:-0} == 1 ]]; then
    compose+=(-f docker-compose.checkpoint-cache.yml)
fi
"${compose[@]}" config --quiet
cleanup() {
    status=$?
    trap - EXIT
    "${compose[@]}" logs --no-color --no-log-prefix > "$report/compose.log" 2>&1 || true
    if ! "${compose[@]}" down --volumes --remove-orphans --rmi local; then
        status=1
    fi
    echo "Reports: $report"
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ ! -x .build/restore-bench-venv/bin/python ]]; then
    python3.12 -m venv .build/restore-bench-venv
fi
python=.build/restore-bench-venv/bin/python
"$python" -m pip install ./pkg
"${compose[@]}" build router
"${compose[@]}" up -d --wait --wait-timeout 90
endpoint=$("${compose[@]}" port router 50051)
env -u READIE_TLS_CA "$python" - "$endpoint" "$checkpoint" "$samples" <<'PY' | tee "$report/sdk.log"
import sys
from statistics import median
from time import perf_counter

import readie

endpoint, checkpoint, samples = sys.argv[1:]
settings = readie.Settings(router_uri=endpoint, tls=False, timeout=90, stream_logs=False)
with readie.Client(settings) as client:
    @readie.remote(client=client, checkpoint_id=checkpoint)
    def add(left, right):
        return left + right

    latencies = []
    for sample in range(1, int(samples) + 1):
        start = perf_counter()
        result = add(40, 2)
        assert result == 42, result
        elapsed_ms = (perf_counter() - start) * 1000
        latencies.append(elapsed_ms)
        print(f"sample={sample} sdk_ms={elapsed_ms:.3f} result={result}")

print(f"SDK median={median(latencies):.1f} ms; range={min(latencies):.1f}–{max(latencies):.1f} ms")
PY
"${compose[@]}" logs --no-color --no-log-prefix worker > "$report/worker.log"
"$python" - "$checkpoint" "$samples" "$report/worker.log" <<'PY'
import json
from pathlib import Path
import sys

checkpoint, samples, path = sys.argv[1:]
restores = []
for line in Path(path).read_text().splitlines():
    try:
        entry = json.loads(line)
    except json.JSONDecodeError:
        continue
    if entry.get("msg") == "container restored from checkpoint":
        restores.append(entry)
assert len(restores) == int(samples), f"Expected {samples} verified restores, got {len(restores)}"
for entry in restores:
    assert entry["checkpoint_id"] == checkpoint, entry
sources = [entry.get("checkpoint_source", "unreported") for entry in restores]
print(f"Verified {len(restores)} restores of {checkpoint}")
print(f"Checkpoint sources: {', '.join(sources)}")
PY
