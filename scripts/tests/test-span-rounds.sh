#!/usr/bin/env bash
# Self-contained tests for scripts/span-rounds.sh (UC-103 BR-008, NFR-062): option checks and rounds
# against a stubbed docker that answers like the stack (no real docker, no network). The Python the
# script sends into the stack runs for real, with urllib.request replaced by a fake flag service and
# VictoriaMetrics, so a failed query fails the way it does in the script.
#
# Runs as part of `make lint` (needs bash and python3), or directly: ./scripts/tests/test-span-rounds.sh
#
# UC: UC-103 BR-008
set -euo pipefail
source "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/lib/hermetic.sh"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
HELPER="${SCRIPT_DIR}/../span-rounds.sh"
WORK="$(mktemp -d)"
trap 'rm -rf "${WORK}"' EXIT

# Stub: inspect answers image/network/running state; run plays the game or runs the given Python.
mkdir "${WORK}/bin"
cat >"${WORK}/docker" <<'STUB'
#!/usr/bin/env bash
echo "$*" >>"${STUB_STATE}/docker"
case "$1" in
  stop) touch "${STUB_STATE}/stopped" ;;
  inspect)
    case "$*" in
      *.State.Running*) echo "${STUB_RUNNING:-true}" ;;
      *.Config.Cmd*) echo "[\"--config=/etc/otel-collector-config${STUB_GATEWAY:+.gateway}.yaml\"]" ;;
      *.HostConfig.CpusetCpus*) echo "${STUB_CPUSET-3}" ;;
      *.Config.Image*) echo "stowaway:test" ;;
      *) echo "stack-net" ;;
    esac ;;
  rm) ;;
  run)
    case "$*" in
      *span_rounds_game.py*)
        [[ -z "${STUB_GAME_FAILS:-}" ]] || { echo "stubbed game failure" >&2; exit 1; }
        if [[ -n "${STUB_GAME_HANGS:-}" ]]; then
          touch "${STUB_STATE}/hangs"
          for _ in {1..100}; do [[ -e "${STUB_STATE}/stopped" ]] && exit 1; read -rt 0.1 <> <(:); done
        fi
        touch "${STUB_STATE}/played"
        echo "{\"game_id\": \"game_x\", \"outcome\": \"${STUB_OUTCOME:-game_ended}\", \"players\": 8, \"held_s\": 110}" ;;
      *"-d --name span-rounds-padding"*) ;;
      *" --entrypoint python stowaway:test "*) exec python3 -I -S "${STUB_FAKE}" "${@:11}" ;; # after: run --rm -i --network N -v V --entrypoint python IMAGE
      *) echo "unexpected: $*" >&2; exit 98 ;;
    esac ;;
esac
STUB
cat >"${WORK}/fake_stack.py" <<'FAKE'
"""python - ARGS / python -c CODE inside the stack, with a fake flag service and VictoriaMetrics."""

import io
import json
import os
import signal
import sys
import time
import types
import urllib.parse

for signum in (signal.SIGINT, signal.SIGTERM):  # a container does not inherit the script's ignored signals
    signal.signal(signum, signal.SIG_DFL)
state = os.environ["STUB_STATE"]
played = os.path.exists(f"{state}/played")


def stub(name, default=0):
    return int(os.environ.get(f"STUB_{name}", default))


def scraped_again(count=False):
    """False for the first STUB_STALE_SCRAPES looks after the game: the collector's metrics are old."""
    with open(f"{state}/looks", "a+") as looks:
        seen = looks.tell()
        if count and played:
            looks.write("x")
    return played and seen >= stub("STALE_SCRAPES")


def sample(query):
    """The value VictoriaMetrics would answer, None for a series that does not exist."""
    agent = 0 if 'exporter!="otlp_http/agent"' in query else 999  # the agent's copy is best effort
    if "timestamp(" in query and " - " in query:
        return 5000 if played and stub("RESTARTED") else 1000
    if "timestamp(" in query:
        return time.time() + (60 if scraped_again(count=True) else -60)
    if "game_trace_spans_delivered" in query:
        return stub("COORDINATOR", 50000) or None
    if "stowaway_trace_spans_delivered" in query:
        return stub("PADDING", 10001) or None
    if "game_loop_frames_dropped_total" in query:
        return stub("DROPPED_BEFORE") + played * stub("DROPPED") or None
    if "otelcol_receiver_refused_spans_total" in query:
        return 7 + scraped_again() * stub("REFUSED")
    if "otelcol_exporter_send_failed_spans_total" in query:
        return scraped_again() * (stub("SEND_FAILED") + agent) or None
    if "otelcol_exporter_enqueue_failed_spans_total" in query:
        return scraped_again() * (stub("ENQUEUE_FAILED") + agent) or None
    if "otelcol_exporter_queue_size" in query:
        return played * (stub("QUEUED") + agent)
    raise AssertionError(f"unknown query {query}")


def urlopen(request, timeout=None):
    if isinstance(request, types.SimpleNamespace):  # a flag write
        with open(f"{state}/flags", "a") as log:
            log.write(f"{request.method} {request.url.rsplit('/', 1)[1]}\n")
        if request.method == "DELETE" and stub("CLEAR_CODE"):
            error = OSError("stubbed clear")
            error.code = stub("CLEAR_CODE")
            raise error
        if request.method == "DELETE" and stub("CLEAR_KILLED"):
            os._exit(130)  # the docker client died of a second Ctrl-C
        if request.method == "DELETE" and stub("CLEAR_SIGNALS"):
            for signum in (signal.SIGINT, signal.SIGTERM):
                os.kill(os.getpid(), signum)
        return io.BytesIO(b"{}")
    query = urllib.parse.parse_qs(urllib.parse.urlparse(request).query)["query"][0]
    hit = played or "STUB_BREAK_EARLY" in os.environ
    if hit and os.environ.get("STUB_QUERY_FAILS", "\0") in query:
        raise OSError(f"HTTP 503: stubbed {os.environ['STUB_QUERY_FAILS']}")
    value = None if hit and os.environ.get("STUB_QUERY_EMPTY", "\0") in query else sample(query)
    result = [] if value is None else [{"metric": {}, "value": [time.time(), str(value)]}]
    return io.BytesIO(json.dumps({"status": "success", "data": {"result": result}}).encode())


def request(url, data=None, headers=None, method="GET"):
    return types.SimpleNamespace(url=url, method=method)


# A stand-in module: importing the real one would take most of the test's time.
urllib.request = types.ModuleType("urllib.request")
urllib.request.urlopen, urllib.request.Request = urlopen, request
sys.modules["urllib.request"] = urllib.request
mode, *sys.argv[1:] = sys.argv[1:]
exec(sys.argv.pop(1) if mode == "-c" else sys.stdin.read(), {"__name__": "__main__"})
FAKE
# The waiting loops (seq, sleep) give up after 5 looks without a pause.
printf '#!/usr/bin/env bash\n' >"${WORK}/bin/sleep"
printf '#!/usr/bin/env bash\nprintf "%%s\\n" 1 2 3 4 5\n' >"${WORK}/bin/seq"
chmod +x "${WORK}/docker" "${WORK}/bin/sleep" "${WORK}/bin/seq"
export DOCKER="${WORK}/docker" STUB_FAKE="${WORK}/fake_stack.py" PATH="${WORK}/bin:${PATH}"

pass=0
fail=0
ok() { echo "ok   - $1"; pass=$((pass + 1)); }
not_ok() { echo "FAIL - $1"; fail=$((fail + 1)); }
# expect <name> <rc> <output substring> -- <env...> <args...>
# A round is "yes" in the output only when <output substring> says so; the output stays in ${out}.
expect() {
  local name="$1" want_rc="$2" want_out="$3" rc=0
  shift 4
  STUB_STATE="$(mktemp -d "${WORK}/state.XXXX")"
  export STUB_STATE
  out="$(env "$@" 2>&1)" || rc=$?
  if [[ "${rc}" != "${want_rc}" || "${out}" != *"${want_out}"* ]] ||
    [[ "${want_out}" != *yes* && "${out}" =~ [[:space:]]yes($|$'\n') ]]; then
    not_ok "${name} (rc=${rc}: ${out})"
  else ok "${name}"; fi
}
# cleared <name>: the last four flag writes of the last run are the script's own DELETEs of all four flags.
cleared() {
  local want=$'DELETE stowaway.challenge?if_writer=span-rounds\nDELETE stowaway.enabled?if_writer=span-rounds\nDELETE stowaway.span_target?if_writer=span-rounds\nDELETE telemetry.per_sample_spans?if_writer=span-rounds'
  if [[ "$(tail -4 "${STUB_STATE}/flags" | sort)" == "${want}" ]]; then ok "$1"; else not_ok "$1 ($(cat "${STUB_STATE}/flags"))"; fi
}

expect "unknown round is a usage error" 2 "use 10k, 100k or 1m" -- "${HELPER}" --rounds 5k
expect "--endpoint refuses while the stack's stowaway runs" 1 "needs the stack's stowaway service stopped" -- "${HELPER}" --endpoint http://sink:4317
expect "a round that reaches its target is reported" 0 "yes" -- "${HELPER}" --rounds 10k
cleared "the flags are cleared after a run"
expect "losses from before the round do not count" 0 "yes" -- STUB_DROPPED_BEFORE=3 "${HELPER}" --rounds 10k
expect "a game that is not ended normally is not reached" 0 "no (game_force_ended)" -- STUB_OUTCOME=game_force_ended "${HELPER}" --rounds 10k

# The padding itself reaches the target: the coordinator's 50000 alone never carry a 10k round.
expect "a 10k round with 100 padding spans is not reached" 0 "no (padding below target)" -- STUB_PADDING=100 "${HELPER}" --rounds 10k,100k
if [[ "${out}" != *"100k"* ]]; then ok "a round that is not reached ends the run"; else not_ok "a round that is not reached ends the run (${out})"; fi
cleared "the flags are cleared after a round that is not reached"
expect "a round without padding is not reached" 0 "no (padding below target)" -- STUB_PADDING=0 "${HELPER}" --rounds 10k
expect "one padding span short is not reached" 0 "no (padding below target)" -- STUB_PADDING=9999 "${HELPER}" --rounds 10k
expect "a round without the coordinator's count is not reached" 0 "no (no coordinator count)" -- STUB_COORDINATOR=0 "${HELPER}" --rounds 10k

# Nothing dropped, refused or lost.
expect "dropped frames: not reached" 0 "no (dropped frames)" -- STUB_DROPPED=2 "${HELPER}" --rounds 10k
expect "refused spans: not reached" 0 "no (refused spans)" -- STUB_REFUSED=5 "${HELPER}" --rounds 10k
expect "spans whose send failed: not reached" 0 "no (lost spans)" -- STUB_SEND_FAILED=5 "${HELPER}" --rounds 10k
expect "spans dropped at a full queue: not reached" 0 "no (lost spans)" -- STUB_ENQUEUE_FAILED=5 "${HELPER}" --rounds 10k
expect "spans still queued: not reached" 0 "no (spans still queued)" -- STUB_QUEUED=1 "${HELPER}" --rounds 10k

# The collector's metrics count only from a scrape after the game.
expect "a refusal that only the next scrape shows counts" 0 "no (refused spans)" -- STUB_STALE_SCRAPES=3 STUB_REFUSED=5 "${HELPER}" --rounds 10k
expect "a loss that only the next scrape shows counts" 0 "no (lost spans)" -- STUB_STALE_SCRAPES=3 STUB_SEND_FAILED=5 "${HELPER}" --rounds 10k
expect "no scrape after the game is an error" 1 "were not scraped again" -- STUB_STALE_SCRAPES=1000 "${HELPER}" --rounds 10k
expect "a collector restart during the round is an error" 1 "the collector restarted" -- STUB_RESTARTED=1 "${HELPER}" --rounds 10k
expect "a counter that went backwards is an error" 1 "dropped frames went backwards" -- STUB_DROPPED_BEFORE=3 STUB_DROPPED=-2 "${HELPER}" --rounds 10k

# A failed or empty query is an error, never a pass.
for series in game_trace_spans_delivered stowaway_trace_spans_delivered game_loop_frames_dropped_total \
  otelcol_receiver_refused_spans_total otelcol_exporter_send_failed_spans_total \
  otelcol_exporter_enqueue_failed_spans_total otelcol_exporter_queue_size otelcol_process_uptime_total; do
  expect "a failed query of ${series} is an error" 1 "stubbed ${series}" -- STUB_QUERY_FAILS="${series}" "${HELPER}" --rounds 10k
done
cleared "the flags are cleared after a failed query"
for series in otelcol_receiver_refused_spans_total otelcol_exporter_queue_size otelcol_process_uptime_total; do
  expect "no data for ${series} after the game is an error" 1 "${series}" -- STUB_QUERY_EMPTY="${series}" "${HELPER}" --rounds 10k
done
expect "a failed query before the game is an error" 1 "stubbed refused" -- STUB_BREAK_EARLY=1 STUB_QUERY_FAILS=refused "${HELPER}" --rounds 10k
if [[ ! -e "${STUB_STATE}/played" ]]; then ok "no game is played without a first reading"; else not_ok "no game is played without a first reading"; fi

expect "a game helper that fails is an error" 1 "stubbed game failure" -- STUB_GAME_FAILS=1 "${HELPER}" --rounds 10k
cleared "the flags are cleared after a failed game"
expect "--no-reset" 0 "yes" -- "${HELPER}" --rounds 10k --no-reset
if ! grep -q DELETE "${STUB_STATE}/flags"; then ok "--no-reset keeps the flags"; else not_ok "--no-reset keeps the flags"; fi

# Cleanup: a clear that failed is reported, another writer's value stays, a signal stops the game first.
expect "a failed clear is reported" 1 "clear failed: telemetry.per_sample_spans" -- STUB_CLEAR_CODE=503 STUB_PADDING=100 "${HELPER}" --rounds 10k
expect "a clear that was killed is reported" 1 "flags NOT cleared" -- STUB_CLEAR_KILLED=1 STUB_PADDING=100 "${HELPER}" --rounds 10k
expect "a second signal does not stop the clear" 0 "yes" -- STUB_CLEAR_SIGNALS=1 "${HELPER}" --rounds 10k
cleared "the flags are cleared through a second signal"
expect "a flag another writer set meanwhile is no failure" 0 "stowaway.enabled kept: another writer set it" -- STUB_CLEAR_CODE=412 STUB_PADDING=100 "${HELPER}" --rounds 10k
STUB_STATE="$(mktemp -d "${WORK}/state.XXXX")"
STUB_GAME_HANGS=1 "${HELPER}" --rounds 10k >/dev/null 2>&1 &
helper_pid=$!
for _ in {1..100}; do [[ -e "${STUB_STATE}/hangs" ]] && break; read -rt 0.1 <> <(:) || true; done
kill -TERM "${helper_pid}"
rc=0
wait "${helper_pid}" || rc=$?
if [[ "${rc}" == 143 ]] && grep -q "^stop -t 45 span-rounds-game-" "${STUB_STATE}/docker"; then
  ok "SIGTERM stops the running game helper"
else not_ok "SIGTERM stops the running game helper (rc=${rc}: $(cat "${STUB_STATE}/docker"))"; fi
cleared "the flags are cleared after SIGTERM"
if grep -q "^run .*--init .*span_rounds_game.py" "${STUB_STATE}/docker"; then ok "the game helper is not PID 1"; else not_ok "the game helper is not PID 1"; fi

# The setup the run names, and the limits of the one-off padding container.
expect "the gateway export is printed when on" 0 "gateway export: on" -- STUB_GATEWAY=1 STUB_PADDING=100 "${HELPER}" --rounds 10k
expect "the gateway export is printed when off" 0 "gateway export: off" -- STUB_PADDING=100 "${HELPER}" --rounds 10k
expect "--endpoint plays a round" 0 "yes" -- STUB_RUNNING=false "${HELPER}" --rounds 10k --endpoint http://sink:4317
if grep -q -- "span-rounds-padding .*--cpus 1 --memory 256m --cpuset-cpus 3 stowaway:test run" "${STUB_STATE}/docker"; then
  ok "the padding container has the limits of the compose service"
else not_ok "the padding container has the limits of the compose service"; fi
expect "--endpoint without a pinned core" 0 "yes" -- STUB_RUNNING=false STUB_CPUSET= "${HELPER}" --rounds 10k --endpoint http://sink:4317
if ! grep -q -- --cpuset-cpus "${STUB_STATE}/docker"; then ok "no core pinning where compose pins none"; else not_ok "no core pinning where compose pins none"; fi
expect "the usage names the release it needs" 2 "at least release 0.28.0" -- "${HELPER}" --help

# The game helper itself, against a fake stack.
if game_tests="$(python3 -I -S "${SCRIPT_DIR}/span_rounds_game_test.py" 2>&1)"; then ok "span_rounds_game.py: repeated kill, bound, cleanup"
else not_ok "span_rounds_game.py (${game_tests})"; fi

echo "${pass} passed, ${fail} failed"
[[ "${fail}" == 0 ]]
