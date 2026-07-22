#!/usr/bin/env bash
# Example: wrap any deploy command with start/finish bulletin lifecycle.
# Usage: ./examples/wrap-deploy.sh -- ./your-deploy.sh staging
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATE="$ROOT/bin/deploy-gate"

if [ "${1:-}" != "--" ] || [ $# -lt 2 ]; then
  echo "Usage: $0 -- <deploy-command...>" >&2
  exit 2
fi
shift
CMD=("$@")

if [ "${DEPLOY_GATE:-1}" = "0" ]; then
  exec "${CMD[@]}"
fi

set +e
"$GATE" start -- "${CMD[@]}"
rc=$?
set -e
if [ "$rc" = "3" ]; then
  echo "deploy-gate: ALREADY_COVERED — skipping"
  exit 0
fi
if [ "$rc" != "0" ]; then
  exit "$rc"
fi

finish() {
  local status="${1:-failed}"
  "$GATE" finish --status "$status" -- "${CMD[@]}" >/dev/null 2>&1 || true
}
trap 'finish failed' EXIT

"${CMD[@]}"
trap - EXIT
finish success
