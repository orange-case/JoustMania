#!/usr/bin/env bash
# Run the "How deep can you go?" rounds against a running stack and print what the case delivered
# (UC-103 BR-008, NFR-062, #2574). Measurement helper: it plays mock games, it does not judge a backend.
#
# Usage:
#   scripts/span-rounds.sh [--rounds 10k,100k,1m] [--players 8] [--hold 110] [--endpoint URL]
#                          [--container joustmania-stowaway] [--no-reset]
#
# Needs the stack up with the stowaway profile and mock controllers, for example
#   docker compose -f docker-compose.yml -f docker-compose.ci.yml --profile stowaway up -d
# Per round it sets telemetry.per_sample_spans and the stowaway.* flags (writer "span-rounds"), plays
# one JoustFFA game on mock controllers through the menu, ends it normally, and reads from the case's
# VictoriaMetrics: the delivered counts of the game coordinator and of stowaway (FR-246), the frames
# the game loop dropped during the round (NFR-062, 0 expected) and the spans the case's collector
# refused. A round "reaches" its target when the sum of both delivered counts is at least the target
# and the game dropped no frame. The flags are cleared at the end (--no-reset keeps them).
#
# Padding source (documented per run, UC-103 BR-002):
#   default       the padding comes from the stowaway service of this stack and goes through the
#                 stack's collector (the Pi's own ceiling, or this machine's).
#   --endpoint U  the padding comes from a one-off stowaway container started by this script, on
#                 this machine, and goes to the OTLP gRPC endpoint U (e.g. http://my-sink:4317; no
#                 default, nothing leaves the machine unless you name a remote endpoint). The stack's
#                 stowaway service must be stopped (it would pad the same game a second time).
#
# Env: DOCKER (default docker), DOCKER_HOST as usual (rootless podman: unix:///run/user/$UID/podman/podman.sock).
set -euo pipefail

DOCKER="${DOCKER:-docker}"
CONTAINER="joustmania-stowaway"
ROUNDS="10k,100k,1m"
PLAYERS=8
HOLD=110
ENDPOINT=""
RESET=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() { sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
while [[ $# -gt 0 ]]; do
  case "$1" in
    --rounds) ROUNDS="${2:?}"; shift 2 ;;
    --players) PLAYERS="${2:?}"; shift 2 ;;
    --hold) HOLD="${2:?}"; shift 2 ;;
    --endpoint) ENDPOINT="${2:?}"; shift 2 ;;
    --container) CONTAINER="${2:?}"; shift 2 ;;
    --no-reset) RESET=0; shift ;;
    -h|--help) usage ;;
    *) echo "span-rounds.sh: unknown option $1" >&2; usage ;;
  esac
done

IMAGE="$("${DOCKER}" inspect -f '{{.Config.Image}}' "${CONTAINER}")"
NETWORK="$("${DOCKER}" inspect -f '{{range $k, $v := .NetworkSettings.Networks}}{{$k}}{{end}}' "${CONTAINER}")"

# py [docker args] -- script args: one-off stowaway-image Python on the stack's network.
py() { "${DOCKER}" run --rm -i --network "${NETWORK}" -v "${HERE}:/scripts:ro" --entrypoint python "${IMAGE}" "$@"; }

set_flag() { # flag variant
  py - "$1" "$2" <<'PY' >/dev/null
import json, sys, urllib.request
req = urllib.request.Request(f"http://flag-service:8070/observability/{sys.argv[1]}",
    data=json.dumps({"variant": sys.argv[2], "writer": "span-rounds"}).encode(), method="PUT",
    headers={"Content-Type": "application/json"})
urllib.request.urlopen(req)
PY
}

clear_flags() {
  py - <<'PY' >/dev/null || true
import urllib.request
for flag in ("telemetry.per_sample_spans", "stowaway.enabled", "stowaway.challenge", "stowaway.span_target"):
    try:
        urllib.request.urlopen(urllib.request.Request(f"http://flag-service:8070/observability/{flag}", method="DELETE"))
    except Exception:
        pass
PY
}

# vm QUERY: the first sample value of an instant query, or "" when the series is absent.
vm() {
  py - "$1" <<'PY'
import json, sys, urllib.parse, urllib.request
url = "http://victoria-metrics:8428/api/v1/query?query=" + urllib.parse.quote(sys.argv[1])
result = json.load(urllib.request.urlopen(url))["data"]["result"]
print(result[0]["value"][1] if result else "")
PY
}
num() { local v; v="$(vm "$1")"; printf '%.0f' "${v:-0}"; }

if [[ -n "${ENDPOINT}" ]] && [[ "$("${DOCKER}" inspect -f '{{.State.Running}}' "${CONTAINER}")" == "true" ]]; then
  echo "span-rounds.sh: --endpoint needs the stack's stowaway service stopped (docker stop ${CONTAINER})." >&2
  exit 1
fi

trap '[[ "${RESET}" == 1 ]] && clear_flags; "${DOCKER}" rm -f span-rounds-padding >/dev/null 2>&1 || true' EXIT

set_flag telemetry.per_sample_spans on
set_flag stowaway.enabled on
set_flag stowaway.challenge span-rounds
if [[ -n "${ENDPOINT}" ]]; then
  echo "padding source: one-off stowaway on this machine -> ${ENDPOINT}"
else
  echo "padding source: stack stowaway service ${CONTAINER} -> the stack's collector"
fi
printf '%-6s %-18s %12s %12s %12s %9s %9s %s\n' round game coordinator stowaway total dropped refused reached

IFS=',' read -ra STEPS <<<"${ROUNDS}"
for step in "${STEPS[@]}"; do
  case "${step}" in 10k) target=10000 ;; 100k) target=100000 ;; 1m) target=1000000 ;;
    *) echo "span-rounds.sh: round ${step}: use 10k, 100k or 1m" >&2; exit 2 ;;
  esac
  set_flag stowaway.span_target "${step}"
  if [[ -n "${ENDPOINT}" ]]; then
    "${DOCKER}" rm -f span-rounds-padding >/dev/null 2>&1 || true
    "${DOCKER}" run -d --name span-rounds-padding --network "${NETWORK}" "${IMAGE}" run --endpoint "${ENDPOINT}" >/dev/null
    sleep 3
  fi
  dropped_before="$(num 'sum(game_loop_frames_dropped_total)')"
  refused_before="$(num 'sum(otelcol_receiver_refused_spans_total)')"
  result="$(py /scripts/span_rounds_game.py --players "${PLAYERS}" --hold "${HOLD}" | tail -1)"
  game="$(sed -n 's/.*"game_id": "\([^"]*\)".*/\1/p' <<<"${result}")"
  outcome="$(sed -n 's/.*"outcome": "\([^"]*\)".*/\1/p' <<<"${result}")"
  # The counts are recorded after the game end and exported within seconds; wait for both.
  coordinator=0 padding=0
  for _ in $(seq 1 24); do
    coordinator="$(num "game_trace_spans_delivered{game_id=\"${game}\"}")"
    padding="$(num "stowaway_trace_spans_delivered{game_id=\"${game}\"}")"
    [[ "${coordinator}" -gt 0 && "${padding}" -gt 0 ]] && break
    sleep 5
  done
  dropped=$(( $(num 'sum(game_loop_frames_dropped_total)') - dropped_before ))
  refused=$(( $(num 'sum(otelcol_receiver_refused_spans_total)') - refused_before ))
  total=$(( coordinator + padding ))
  reached=no
  [[ "${outcome}" == game_ended && "${total}" -ge "${target}" && "${dropped}" -le 0 && "${refused}" -le 0 ]] && reached=yes
  [[ "${outcome}" != game_ended ]] && reached="no (${outcome})"
  printf '%-6s %-18s %12s %12s %12s %9s %9s %s\n' "${step}" "${game}" "${coordinator}" "${padding}" "${total}" "${dropped}" "${refused}" "${reached}"
  [[ -n "${ENDPOINT}" ]] && "${DOCKER}" rm -f span-rounds-padding >/dev/null 2>&1
  [[ "${reached}" == yes ]] || { echo "span-rounds.sh: round ${step} not reached; stopping (a failed round ends the run)." >&2; break; }
done
