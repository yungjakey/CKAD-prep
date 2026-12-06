#!/usr/bin/env bash
# Test tiers. Default: everything that runs without a cluster.
#   scripts/test.sh            unit + contract + lint
#   scripts/test.sh live       adds the live tier (needs scripts/setup.sh)
#   scripts/test.sh corpus     full live corpus validation report
set -euo pipefail

cd "$(dirname "$0")/.."
MODE="${1:-offline}"

log() { printf "\033[1;36m==>\033[0m %s\n" "$*"; }

case "$MODE" in
  offline)
    log "ruff"
    uv run ruff check src tests
    log "unit + contract"
    uv run pytest tests/unit tests/contract -q
    log "corpus lint"
    uv run ckad validate
    ;;
  live)
    log "offline tiers"
    "$0" offline
    log "live tier"
    uv run pytest tests/live -q --live
    ;;
  corpus)
    OUT="${2:-corpus-report.json}"
    log "replaying the whole corpus (this takes a while)"
    uv run ckad validate --live --json > "$OUT" || true
    uv run python - "$OUT" <<'PY'
import json, sys
d = json.load(open(sys.argv[1]))
print(f"total {d['total']}  sound {d['sound']}  broken {d['broken']} "
      f"vacuous {d['vacuous']}  unsound {d['unsound']}  errored {d['errored']}")
for r in d["results"]:
    if r["status"] != "sound":
        print(f"  {r['status']:8s} {r['exercise']}")
PY
    log "report written to $OUT"
    ;;
  *)
    echo "usage: $0 [offline|live|corpus]" >&2
    exit 2
    ;;
esac
