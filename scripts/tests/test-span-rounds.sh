#!/usr/bin/env bash
# Self-contained tests for scripts/span-rounds.sh (UC-103 BR-008, NFR-062): option checks and one
# round against a stubbed docker that answers like the stack (no real docker, no network).
#
# Runs as part of `make lint` (needs only bash), or directly: ./scripts/tests/test-span-rounds.sh
#
# UC: UC-103 BR-008
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/hermetic.sh"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPER="${SCRIPT_DIR}/../span-rounds.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

# Stub: inspect answers image/network/running state; run answers by the python it is given.
cat >"${WORK}/docker" <<'STUB'
#!/usr/bin/env bash
case "$1" in
  inspect)
    case "$*" in
      *.State.Running*) echo "${STUB_RUNNING:-true}" ;;
      *.Config.Image*) echo "stowaway:test" ;;
      *) echo "stack-net" ;;
    esac ;;
  rm) ;;
  run)
    args="$*"
    in="$(cat 2>/dev/null || true)"
    case "${args}${in}" in
      *span_rounds_game.py*) echo "{\"game_id\": \"game_x\", \"outcome\": \"${STUB_OUTCOME:-game_ended}\", \"players\": 8, \"held_s\": 110}" ;;
      *game_trace_spans_delivered*) echo 50000 ;;
      *stowaway_trace_spans_delivered*) echo "${STUB_PADDING:-10001}" ;;
      *game_loop_frames_dropped_total*|*otelcol_receiver_refused_spans_total*) echo 0 ;;
    esac ;;
esac
STUB
chmod +x "${WORK}/docker"
export DOCKER="${WORK}/docker"

pass=0
fail=0
ok() { echo "ok   - $1"; pass=$((pass + 1)); }
not_ok() { echo "FAIL - $1"; fail=$((fail + 1)); }
# expect <name> <rc> <output substring> -- <env...> <args...>
expect() {
  local name="$1" want_rc="$2" want_out="$3" out rc=0
  shift 4
  out="$(env "$@" 2>&1)" || rc=$?
  if [[ "${rc}" == "${want_rc}" && "${out}" == *"${want_out}"* ]]; then ok "${name}"; else not_ok "${name} (rc=${rc}: ${out})"; fi
}

expect "unknown round is a usage error" 2 "use 10k, 100k or 1m" -- "${HELPER}" --rounds 5k
expect "--endpoint refuses while the stack's stowaway runs" 1 "needs the stack's stowaway service stopped" -- "${HELPER}" --endpoint http://sink:4317
expect "a round that reaches its target is reported" 0 "yes" -- "${HELPER}" --rounds 10k
expect "a round below its target stops the run" 0 "not reached" -- STUB_PADDING=100 "${HELPER}" --rounds 10k,100k
expect "a game that is not ended normally is not reached" 0 "no (game_force_ended)" -- STUB_OUTCOME=game_force_ended "${HELPER}" --rounds 10k

echo "${pass} passed, ${fail} failed"
[[ "${fail}" == 0 ]]
