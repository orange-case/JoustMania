#!/usr/bin/env bash
# Run the "How deep can you go?" rounds against a running stack and print what the case delivered
# (UC-103 BR-008, NFR-062, #2574). Measurement helper: it plays mock games, it does not judge a backend.
#
# Usage:
#   scripts/span-rounds.sh [--rounds 10k,100k,1m] [--players 8] [--hold 110] [--endpoint URL]
#                          [--container joustmania-stowaway] [--no-reset]
#
# Needs a stack of at least release 0.28.0 (IMAGE_TAG; older ones have no stowaway or no span rounds),
# up with the stowaway profile and mock controllers, for example
#   docker compose -f docker-compose.yml -f docker-compose.ci.yml --profile stowaway up -d
# For the case's ceiling (UC-103 BR-008) the gateway export has to be on as at the booth; the script
# prints whether it is, and does not switch it.
#
# Per round it sets telemetry.per_sample_spans and the stowaway.* flags (writer "span-rounds"), plays
# one JoustFFA game on mock controllers through the menu, ends it normally, and reads from the case's
# VictoriaMetrics: the delivered counts of the game coordinator and of stowaway (FR-246), the frames
# the game loop dropped during the round (NFR-062, 0 expected), the spans the case's collector refused
# and the spans it lost on the way out (failed sends, full queues; not the agent's copy). A round
# "reaches" its target when the game ended normally with a coordinator count, the padding alone is at
# least the target (the sum is information), nothing was dropped, refused or lost, and the collector's
# trace queues are empty again. The first round not reached ends the run. A failed or empty query, a
# counter that went backwards and a collector that restarted or was not scraped again end the run with
# an error, never with a pass.
#
# However it ends (also on Ctrl-C and SIGTERM), it ends its own game if that still runs, removes its
# mock controllers and clears the flags it wrote, never another writer's value (--no-reset keeps them).
# A clear that failed is reported and makes the script fail.
#
# Padding source (documented per run, UC-103 BR-002):
#   default       the padding comes from the stowaway service of this stack and goes through the
#                 stack's collector (the Pi's own ceiling, or this machine's), which also sends it to
#                 the gateway when the gateway export is on.
#   --endpoint U  the padding comes from a one-off stowaway container started by this script on the
#                 machine the stack runs on, and goes straight to the OTLP gRPC endpoint U, on this
#                 machine or another one, past the stack's collector (e.g. http://my-sink:4317; no
#                 default). It has the limits of the compose service. The stack's stowaway service
#                 must be stopped (it would pad the same game a second time).
#
# Env: DOCKER (default docker), DOCKER_HOST as usual (rootless podman: unix:///run/user/$UID/podman/podman.sock).
set -euo pipefail

DOCKER="${DOCKER:-docker}"
CONTAINER="joustmania-stowaway"
COLLECTOR="joustmania-otel-collector"
GAME="span-rounds-game-$$"
ROUNDS="10k,100k,1m"
PLAYERS=8
HOLD=110
ENDPOINT=""
RESET=1
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

usage() { sed -n '2,40p' "$0" | sed 's/^# \{0,1\}//' >&2; exit 2; }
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
  py - <<'PY' >/dev/null && return 0
import signal
for signum in (signal.SIGINT, signal.SIGTERM):  # a second Ctrl-C reaches this container too
    signal.signal(signum, signal.SIG_IGN)
import sys, urllib.request
failed = []
for flag in ("telemetry.per_sample_spans", "stowaway.enabled", "stowaway.challenge", "stowaway.span_target"):
    url = f"http://flag-service:8070/observability/{flag}?if_writer=span-rounds"
    try:
        urllib.request.urlopen(urllib.request.Request(url, method="DELETE"), timeout=10)
    except Exception as e:
        if getattr(e, "code", None) == 412:
            print(f"span-rounds.sh: {flag} kept: another writer set it", file=sys.stderr)
        else:
            failed.append(f"{flag} ({e!r})")
if failed:
    sys.exit("span-rounds.sh: clear failed: " + ", ".join(failed))
PY
  echo "span-rounds.sh: flags NOT cleared, check and clear them by hand: telemetry.per_sample_spans," \
    "stowaway.enabled, stowaway.challenge, stowaway.span_target" >&2
  return 1
}

game_pid=""
game_out=""
# play_game: one round's game; its JSON line in ${result}. In the background, so that a signal is
# handled at once: cleanup then stops the container, and the game helper ends its game itself. --init:
# as PID 1 Python would ignore a SIGTERM that arrives before it has its handlers.
play_game() {
  local rc=0
  "${DOCKER}" run --rm --init --name "${GAME}" --network "${NETWORK}" -v "${HERE}:/scripts:ro" --entrypoint python "${IMAGE}" \
    /scripts/span_rounds_game.py --players "${PLAYERS}" --hold "${HOLD}" >"${game_out}" &
  game_pid=$!
  wait "${game_pid}" || rc=$?
  game_pid=""
  [[ "${rc}" == 0 ]] || exit "${rc}"
  result="$(tail -1 "${game_out}")"
}

cleanup() {
  local rc=$?
  set +e
  trap '' INT TERM HUP
  if [[ -n "${game_pid}" ]]; then
    # Again until the client is gone: the container may not exist yet.
    while kill -0 "${game_pid}" 2>/dev/null; do "${DOCKER}" stop -t 45 "${GAME}" >/dev/null 2>&1; sleep 1; done
    wait "${game_pid}"
  fi
  [[ -n "${ENDPOINT}" ]] && "${DOCKER}" rm -f span-rounds-padding >/dev/null 2>&1
  rm -f "${game_out}"
  if [[ "${RESET}" == 1 ]] && ! clear_flags && [[ "${rc}" == 0 ]]; then rc=1; fi
  exit "${rc}"
}

die() { echo "span-rounds.sh: $*" >&2; exit 1; }

# vm QUERY: the first sample value of an instant query, rounded, or "" when the series is absent.
# A query that fails fails the run. VictoriaMetrics answers about 30 s behind (-search.latencyOffset).
vm() {
  py - "$1" <<'PY'
import json, sys, urllib.parse, urllib.request
try:
    url = "http://victoria-metrics:8428/api/v1/query?query=" + urllib.parse.quote(sys.argv[1])
    reply = json.load(urllib.request.urlopen(url, timeout=10))
    result = reply["data"]["result"]
    print(round(float(result[0]["value"][1])) if result else "")
except Exception as e:
    sys.exit(f"span-rounds.sh: query failed: {sys.argv[1]}: {e!r}")
PY
}
# need QUERY: the series has to exist. or_zero QUERY: a counter that exists only after its first event.
need() { local v; v="$(vm "$1")" || exit 1; [[ -n "${v}" ]] || die "no data for: $1"; echo "${v}"; }
or_zero() { local v; v="$(vm "$1")" || exit 1; echo "${v:-0}"; }
# delta NAME BEFORE AFTER: a counter that went backwards (a restart) measured nothing.
delta() { [[ "$3" -ge "$2" ]] || die "$1 went backwards ($2 -> $3): restarted?"; echo $(($3 - $2)); }

# The collector's own metrics, as prometheus_remote_write stores them (config.yaml, job otel-collector).
# The agent's exporter drops by design (NFR-024), so its losses are not the round's.
NOT_AGENT='exporter!="otlp_http/agent"'
UPTIME=otelcol_process_uptime_total
DROPPED='sum(game_loop_frames_dropped_total)'
REFUSED='sum(otelcol_receiver_refused_spans_total)'
SEND_FAILED="sum(otelcol_exporter_send_failed_spans_total{${NOT_AGENT}})"
ENQUEUE_FAILED="sum(otelcol_exporter_enqueue_failed_spans_total{${NOT_AGENT}})"
QUEUED="sum(otelcol_exporter_queue_size{data_type=\"traces\",${NOT_AGENT}})"
SCRAPED="max(timestamp(${UPTIME}))"
STARTED="max(timestamp(${UPTIME}) - ${UPTIME})"
lost_spans() { local s e; s="$(or_zero "${SEND_FAILED}")" || exit 1; e="$(or_zero "${ENQUEUE_FAILED}")" || exit 1; echo $((s + e)); }
stack_now() { py -c 'import time; print(int(time.time()))'; }

# Wait for a collector scrape from after now, with the trace queues empty: a failed send counts only
# after its last retry. Sets queued (> 0 when the queues did not drain in time).
await_collector() {
  local settled scraped=0
  settled="$(stack_now)"
  settled=$((settled + 5)) # batch/traces holds spans up to 2 s
  for _ in $(seq 1 36); do
    scraped="$(need "${SCRAPED}")"
    queued="$(need "${QUEUED}")"
    [[ "${scraped}" -gt "${settled}" && "${queued}" -eq 0 ]] && return 0
    sleep 5
  done
  [[ "${scraped}" -gt "${settled}" ]] || die "the collector's metrics were not scraped again after the game"
}

if [[ -n "${ENDPOINT}" ]] && [[ "$("${DOCKER}" inspect -f '{{.State.Running}}' "${CONTAINER}")" == "true" ]]; then
  echo "span-rounds.sh: --endpoint needs the stack's stowaway service stopped (docker stop ${CONTAINER})." >&2
  exit 1
fi

game_out="$(mktemp)"
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

# The one-off padding container gets what compose gives stowaway. The core (3 by default) comes from the
# stack's own container, so it is one this machine has, and none where compose pins none.
LIMITS=(--cpus 1 --memory 256m)
cpuset="$("${DOCKER}" inspect -f '{{.HostConfig.CpusetCpus}}' "${CONTAINER}")"
[[ -z "${cpuset}" ]] || LIMITS+=(--cpuset-cpus "${cpuset}")

set_flag telemetry.per_sample_spans on
set_flag stowaway.enabled on
set_flag stowaway.challenge span-rounds
if [[ -n "${ENDPOINT}" ]]; then
  echo "padding source: one-off stowaway on this machine -> ${ENDPOINT}"
else
  echo "padding source: stack stowaway service ${CONTAINER} -> the stack's collector"
fi
case "$("${DOCKER}" inspect -f '{{json .Config.Cmd}}' "${COLLECTOR}" 2>/dev/null)" in
  *config.gateway.yaml*) echo "gateway export: on" ;;
  "") echo "gateway export: unknown (cannot inspect ${COLLECTOR})" ;;
  *) echo "gateway export: off (not the booth's setup, UC-103 BR-008)" ;;
esac
printf '%-6s %-18s %12s %12s %12s %9s %9s %9s %s\n' round game coordinator stowaway total dropped refused lost reached

IFS=',' read -ra STEPS <<<"${ROUNDS}"
for step in "${STEPS[@]}"; do
  case "${step}" in 10k) target=10000 ;; 100k) target=100000 ;; 1m) target=1000000 ;;
    *) echo "span-rounds.sh: round ${step}: use 10k, 100k or 1m" >&2; exit 2 ;;
  esac
  set_flag stowaway.span_target "${step}"
  if [[ -n "${ENDPOINT}" ]]; then
    "${DOCKER}" rm -f span-rounds-padding >/dev/null 2>&1 || true
    "${DOCKER}" run -d --name span-rounds-padding --network "${NETWORK}" "${LIMITS[@]}" \
      "${IMAGE}" run --endpoint "${ENDPOINT}" >/dev/null
    sleep 3
  fi
  started_before="$(need "${STARTED}")"
  dropped_before="$(or_zero "${DROPPED}")"
  refused_before="$(need "${REFUSED}")"
  lost_before="$(lost_spans)"
  play_game
  game="$(sed -n 's/.*"game_id": "\([^"]*\)".*/\1/p' <<<"${result}")"
  outcome="$(sed -n 's/.*"outcome": "\([^"]*\)".*/\1/p' <<<"${result}")"
  # The counts are recorded after the game end and exported within seconds; wait for both.
  coordinator=0 padding=0
  for _ in $(seq 1 24); do
    coordinator="$(or_zero "game_trace_spans_delivered{game_id=\"${game}\"}")"
    padding="$(or_zero "stowaway_trace_spans_delivered{game_id=\"${game}\"}")"
    [[ "${coordinator}" -gt 0 && "${padding}" -gt 0 ]] && break
    sleep 5
  done
  await_collector
  started="$(need "${STARTED}")"
  [[ $((started - started_before)) -le 5 ]] || die "the collector restarted during round ${step}"
  dropped="$(or_zero "${DROPPED}")"
  dropped="$(delta "dropped frames" "${dropped_before}" "${dropped}")"
  refused="$(need "${REFUSED}")"
  refused="$(delta "refused spans" "${refused_before}" "${refused}")"
  lost="$(lost_spans)"
  lost="$(delta "lost spans" "${lost_before}" "${lost}")"
  if [[ "${outcome}" != game_ended ]]; then reached="no (${outcome})"
  elif [[ "${coordinator}" -le 0 ]]; then reached="no (no coordinator count)"
  elif [[ "${padding}" -lt "${target}" ]]; then reached="no (padding below target)"
  elif [[ "${dropped}" -gt 0 ]]; then reached="no (dropped frames)"
  elif [[ "${refused}" -gt 0 ]]; then reached="no (refused spans)"
  elif [[ "${lost}" -gt 0 ]]; then reached="no (lost spans)"
  elif [[ "${queued}" -gt 0 ]]; then reached="no (spans still queued)"
  else reached=yes; fi
  printf '%-6s %-18s %12s %12s %12s %9s %9s %9s %s\n' "${step}" "${game}" "${coordinator}" "${padding}" "$((coordinator + padding))" "${dropped}" "${refused}" "${lost}" "${reached}"
  [[ -n "${ENDPOINT}" ]] && "${DOCKER}" rm -f span-rounds-padding >/dev/null 2>&1
  [[ "${reached}" == yes ]] || { echo "span-rounds.sh: round ${step} not reached; stopping (a failed round ends the run)." >&2; break; }
done
