"""stowaway replay of a reference dataset (UC-107), against the committed fixture dataset ``mini``."""

from __future__ import annotations

import copy
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from services.stowaway.config import SettingsSource
from services.stowaway.dataset import (
    DATASET_ATTR,
    RUN_ATTR,
    SYNTHETIC_ATTR,
    DatasetError,
    data_points,
    items,
    load_manifest,
    merged,
    resolve,
)
from services.stowaway.replay import (
    COLLECTOR,
    DONE,
    INVALID,
    KILL_SWITCH,
    PACE_BURST,
    REAL_MATCH,
    CollectorError,
    Replay,
    post_otlp,
)
from services.stowaway.tests.fakes import FlagState

FIXTURES = Path(__file__).parent / "fixtures" / "datasets"
MINI = FIXTURES / "mini"
NOW_NS = 1_800_000_000_000_000_000
START_NS = 1_764_000_000_000_000_000
END_NS = 1_764_000_003_000_000_000
GAME = "g-mini-1"


class FakeTime:
    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class Collector:
    """A mock collector: keeps each request with the fake time it arrived."""

    def __init__(self, clock: FakeTime, on_send=None, rejected: int = 0) -> None:
        self.clock = clock
        self.received: list[tuple[float, str, dict]] = []
        self.on_send = on_send
        self.rejected = rejected

    def __call__(self, signal: str, body: dict) -> int:
        self.received.append((self.clock.now, signal, copy.deepcopy(body)))
        if self.on_send:
            self.on_send(len(self.received))
        return self.rejected


def _replay(path=MINI, flags=None, real_match=None, pace="realtime", run_id="0badcafe", on_send=None, collector=None):
    clock = FakeTime()
    flags = flags or FlagState(enabled=True)
    collector = collector or Collector(clock, on_send)
    collector.clock = clock
    replay = Replay(
        path,
        SettingsSource(read=flags, max_age=0),
        collector,
        real_match,
        pace=pace,
        run_id=run_id,
        clock_ns=lambda: NOW_NS,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    return replay, collector, clock


def _originals(path=MINI) -> list[tuple[str, dict]]:
    return [(signal, body) for _, signal, body in merged(path)]


def _spans(requests) -> list[dict]:
    return [span for signal, body in requests if signal == "traces" for _, span in items("traces", body)]


def _resources(body: dict) -> list[dict]:
    return [
        block["resource"] for key in ("resourceSpans", "resourceMetrics", "resourceLogs") for block in body.get(key, [])
    ]


def _attr(attributes: list, key: str):
    for attribute in attributes:
        if attribute["key"] == key:
            return next(iter(attribute["value"].values()))
    return None


def _timestamps(signal: str, body: dict) -> list[int]:
    out = []
    for _, item in items(signal, body):
        holders = [item, *item.get("events", [])]
        for point in data_points(item):
            holders += [point, *point.get("exemplars", [])]
        for holder in holders:
            out += [int(v) for k, v in holder.items() if k.endswith("UnixNano") and int(v)]
    return out


def _sent(collector: Collector) -> list[tuple[str, dict]]:
    return [(signal, body) for _, signal, body in collector.received]


@pytest.mark.uc("UC-107", steps=[2, 4, 5, 7], br=["BR-001", "BR-003", "BR-005"], cond=["Post-S-1"])
async def test_replay_sends_every_request_once_marked_synthetic():
    replay, collector, _ = _replay()
    report = await replay.run()
    assert (report.outcome, report.exit_code) == (DONE, 0)
    assert report.requests == 5
    assert dict(report.items) == {"traces": 4, "metrics": 3, "logs": 2}
    for _, body in _sent(collector):
        for resource in _resources(body):
            attrs = resource["attributes"]
            assert _attr(attrs, SYNTHETIC_ATTR) is True
            assert [a["key"] for a in attrs].count(SYNTHETIC_ATTR) == 1
            assert _attr(attrs, DATASET_ATTR) == "mini"
            assert _attr(attrs, RUN_ATTR) == "0badcafe"
            assert _attr(attrs, "service.instance.id").endswith("-0badcafe")


@pytest.mark.uc("UC-107", br=["BR-003"], cond=["Post-S-1"])
async def test_ids_are_rewritten_consistently_so_every_link_holds():
    replay, collector, _ = _replay()
    await replay.run()
    originals, sent = _originals(), _sent(collector)
    new_of: dict[str, str] = {}
    for old, new in zip(_spans(originals), _spans(sent), strict=True):
        new_of[old["traceId"]] = new["traceId"]
        new_of[old["spanId"]] = new["spanId"]
    assert not set(new_of) & set(new_of.values())
    assert all(len(k) == len(v) for k, v in new_of.items())
    for old, new in zip(_spans(originals), _spans(sent), strict=True):
        if old.get("parentSpanId"):
            assert new["parentSpanId"] == new_of[old["parentSpanId"]]
        for old_link, new_link in zip(old.get("links", []), new.get("links", []), strict=True):
            assert (new_link["traceId"], new_link["spanId"]) == (
                new_of[old_link["traceId"]],
                new_of[old_link["spanId"]],
            )
    for (signal, old_body), (_, new_body) in zip(originals, sent, strict=True):
        if signal == "logs":
            for (_, old), (_, new) in zip(items("logs", old_body), items("logs", new_body), strict=True):
                assert (new["traceId"], new["spanId"]) == (new_of[old["traceId"]], new_of[old["spanId"]])
        if signal == "metrics":
            old_ex = [e for _, m in items("metrics", old_body) for p in data_points(m) for e in p.get("exemplars", [])]
            new_ex = [e for _, m in items("metrics", new_body) for p in data_points(m) for e in p.get("exemplars", [])]
            assert old_ex
            for old, new in zip(old_ex, new_ex, strict=True):
                assert (new["traceId"], new["spanId"]) == (new_of[old["traceId"]], new_of[old["spanId"]])


@pytest.mark.uc("UC-107", br=["BR-003"], cond=["Post-S-3"])
async def test_two_runs_share_no_id_and_no_match_id():
    first, c1, _ = _replay(run_id="00000001")
    second, c2, _ = _replay(run_id="00000002")
    await first.run()
    await second.run()

    def ids(collector):
        return {s[k] for s in _spans(_sent(collector)) for k in ("traceId", "spanId")}

    original = {s[k] for s in _spans(_originals()) for k in ("traceId", "spanId")}
    assert not ids(c1) & ids(c2)
    assert not (ids(c1) | ids(c2)) & original
    roots = [
        [_attr(s["attributes"], "game.id") for s in _spans(_sent(c)) if s["name"] == "Joust Free-for-All"]
        for c in (c1, c2)
    ]
    assert roots == [[f"{GAME}-00000001"], [f"{GAME}-00000002"]]


@pytest.mark.uc("UC-107", br=["BR-003"])
async def test_only_manifest_match_ids_are_rewritten():
    replay, collector, _ = _replay()
    await replay.run()
    phase = next(s for s in _spans(_sent(collector)) if s["name"] == "game.phase.gameplay")
    assert _attr(phase["attributes"], "game.id") == f"{GAME}-0badcafe"
    assert _attr(phase["events"][0]["attributes"], "player.serial") == "mock-1"
    metrics = next(body for signal, body in _sent(collector) if signal == "metrics")
    labels = {_attr(p["attributes"], "game_id") for _, m in items("metrics", metrics) for p in data_points(m)}
    assert labels == {f"{GAME}-0badcafe"}


@pytest.mark.uc("UC-107", br=["BR-002"])
async def test_realtime_shift_starts_the_dataset_now_and_keeps_relative_time():
    replay, collector, _ = _replay()
    await replay.run()
    offset = NOW_NS - START_NS
    for (signal, old), (_, new) in zip(_originals(), _sent(collector), strict=True):
        assert [t + offset for t in _timestamps(signal, old)] == _timestamps(signal, new)
    assert (
        min(t for signal, body in _sent(collector) for t in _timestamps(signal, body) if signal == "traces") == NOW_NS
    )


@pytest.mark.uc("UC-107", flow="A5", br=["BR-002", "BR-005"])
async def test_burst_ends_the_dataset_now_and_sends_without_waiting():
    replay, collector, clock = _replay(pace=PACE_BURST)
    report = await replay.run()
    assert report.outcome == DONE
    assert clock.sleeps == []
    offset = NOW_NS - END_NS
    for (signal, old), (_, new) in zip(_originals(), _sent(collector), strict=True):
        assert [t + offset for t in _timestamps(signal, old)] == _timestamps(signal, new)
    ends = [int(s["endTimeUnixNano"]) for s in _spans(_sent(collector))]
    assert max(ends) == NOW_NS


@pytest.mark.uc("UC-107", steps=[5], br=["BR-005"])
async def test_realtime_sends_each_request_at_its_recorded_due_time():
    replay, collector, clock = _replay()
    await replay.run()
    dues = [due for due, _, _ in merged(MINI)]
    assert dues == sorted(dues)
    sent_at = [at - 100.0 for at, _, _ in collector.received]
    assert sent_at == pytest.approx([(due - START_NS) / 1e9 for due in dues])
    assert max(clock.sleeps) <= 0.5


@pytest.mark.uc("UC-107", flow="A1", br=["BR-004"], cond=["Post-F-1"])
async def test_kill_switch_off_sends_nothing():
    replay, collector, _ = _replay(flags=FlagState(enabled=False))
    report = await replay.run()
    assert (report.outcome, report.exit_code, collector.received) == (KILL_SWITCH, 3, [])


@pytest.mark.uc("UC-107", flow="A1", br=["BR-004"], cond=["Post-F-1"])
async def test_kill_switch_turned_off_mid_replay_stops_before_the_next_request():
    flags = FlagState(enabled=True)
    replay, collector, clock = _replay(flags=flags, on_send=lambda n: flags.set(enabled=False) if n == 2 else None)
    report = await replay.run()
    assert (report.outcome, report.requests) == (KILL_SWITCH, 2)
    assert len(collector.received) == 2
    # Stopped at the first guard check of the wait, not at the next due time.
    assert clock.sleeps[-1] <= 0.5


@pytest.mark.uc("UC-107", flow="A2", br=["BR-004"])
async def test_a_real_match_refuses_the_replay():
    async def running() -> bool:
        return True

    replay, collector, _ = _replay(real_match=running)
    report = await replay.run()
    assert (report.outcome, report.exit_code, collector.received) == (REAL_MATCH, 4, [])


@pytest.mark.uc("UC-107", flow="A2", br=["BR-004"])
async def test_a_real_match_starting_mid_replay_stops_it():
    state = {"busy": False}

    async def running() -> bool:
        return state["busy"]

    replay, collector, _ = _replay(real_match=running, on_send=lambda _n: state.update(busy=True))
    report = await replay.run()
    assert (report.outcome, report.requests) == (REAL_MATCH, 1)


@pytest.mark.uc("UC-107", flow="A2", br=["BR-004"])
async def test_an_unreachable_coordinator_counts_as_a_real_match():
    from proto import game_coordinator_pb2 as gc_pb2
    from services.stowaway.players import real_match_running
    from services.stowaway.tests.fakes import FakeCoordinator

    coordinator = FakeCoordinator()
    assert await real_match_running(coordinator) is False
    coordinator.state = gc_pb2.STARTING
    assert await real_match_running(coordinator) is True
    coordinator.fail_state = True
    assert await real_match_running(coordinator) is True


@pytest.mark.uc("UC-107", flow="A3", br=["BR-001", "BR-006"])
@pytest.mark.parametrize("name", ["../mini", "Mini", "", "mini/x", ".hidden"])
def test_a_name_that_is_not_a_plain_name_is_refused(name):
    with pytest.raises(DatasetError):
        resolve(FIXTURES, name)


@pytest.mark.uc("UC-107", flow="A3", br=["BR-001"])
@pytest.mark.parametrize(
    "breakage",
    ["newer_version", "wrong_name", "missing_file", "no_manifest", "bad_bounds", "not_a_manifest"],
)
async def test_an_invalid_dataset_sends_nothing(tmp_path, breakage):
    path = tmp_path / "mini"
    shutil.copytree(MINI, path)
    manifest = json.loads((path / "manifest.json").read_text())
    if breakage == "newer_version":
        manifest["format_version"] = 2
    elif breakage == "wrong_name":
        manifest["name"] = "other"
    elif breakage == "bad_bounds":
        manifest["start_unix_nano"] = manifest["end_unix_nano"] + 1
    elif breakage == "not_a_manifest":
        manifest = {"format": "something-else"}
    (path / "manifest.json").write_text(json.dumps(manifest))
    if breakage == "missing_file":
        (path / "logs.jsonl").unlink()
    if breakage == "no_manifest":
        (path / "manifest.json").unlink()
    replay, collector, _ = _replay(path=path)
    report = await replay.run()
    assert (report.outcome, report.exit_code, collector.received) == (INVALID, 2, [])


@pytest.mark.uc("UC-107", flow="A3", br=["BR-001"])
async def test_a_bad_line_stops_before_it(tmp_path):
    path = tmp_path / "mini"
    shutil.copytree(MINI, path)
    with (path / "logs.jsonl").open("a") as f:
        f.write("{not json\n")
    replay, collector, _ = _replay(path=path)
    report = await replay.run()
    assert report.outcome == INVALID
    assert "logs.jsonl:2" in report.detail


@pytest.mark.uc("UC-107", br=["BR-001"])
def test_the_fixture_manifest_explains_the_dataset():
    manifest = load_manifest(MINI)
    assert manifest.match_ids == (GAME,)
    raw = manifest.raw
    assert {"recorded_at", "schema_version", "matches", "flags", "agent", "signals"} <= set(raw)
    assert raw["matches"][0]["trace_id"] == "4bf92f3577b34da6a3ce929d0e0e4736"
    assert set(raw["agent"]) == {"backend", "model"}


@pytest.mark.uc("UC-107", flow="A4", br=["BR-005"], cond=["Post-F-1"])
async def test_a_refused_request_stops_the_replay():
    def refuse(_n):
        raise CollectorError("HTTP 503 on /v1/traces")

    replay, collector, _ = _replay(on_send=refuse)
    report = await replay.run()
    assert (report.outcome, report.exit_code, report.requests) == (COLLECTOR, 5, 0)
    assert len(collector.received) == 1


@pytest.mark.uc("UC-107", flow="A4", br=["BR-005"])
async def test_a_partial_success_is_counted_and_the_replay_goes_on():
    clock = FakeTime()
    replay, _, _ = _replay(collector=Collector(clock, rejected=1))
    report = await replay.run()
    assert (report.outcome, report.requests, report.rejected) == (DONE, 5, 5)


class _MockCollector(BaseHTTPRequestHandler):
    status = 200
    answer = b"{}"
    received: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((self.path, self.headers["Content-Type"], json.loads(body)))
        self.send_response(type(self).status)
        self.send_header("Content-Length", str(len(type(self).answer)))
        self.end_headers()
        self.wfile.write(type(self).answer)

    def log_message(self, *args):
        pass


@pytest.fixture
def mock_collector():
    _MockCollector.received = []
    _MockCollector.status = 200
    _MockCollector.answer = b"{}"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MockCollector)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", _MockCollector
    server.shutdown()
    server.server_close()


@pytest.mark.uc("UC-107", steps=[5], br=["BR-005"])
async def test_replay_posts_otlp_json_to_the_collector(mock_collector):
    endpoint, handler = mock_collector
    replay, _, _ = _replay(pace=PACE_BURST, collector=lambda s, b: post_otlp(endpoint, s, b))
    report = await replay.run()
    assert report.outcome == DONE
    assert [path for path, _, _ in handler.received] == [
        "/v1/traces",
        "/v1/metrics",
        "/v1/traces",
        "/v1/logs",
        "/v1/traces",
    ]
    assert {content_type for _, content_type, _ in handler.received} == {"application/json"}


@pytest.mark.uc("UC-107", flow="A4", br=["BR-005"])
def test_post_otlp_reports_partial_success_and_refusals(mock_collector):
    endpoint, handler = mock_collector
    handler.answer = b'{"partialSuccess": {"rejectedSpans": "2"}}'
    assert post_otlp(endpoint, "traces", {"resourceSpans": []}) == 2
    handler.status = 503
    with pytest.raises(CollectorError, match="503"):
        post_otlp(endpoint, "traces", {"resourceSpans": []})
    with pytest.raises(CollectorError, match="not an http"):
        post_otlp("file:///etc/passwd", "traces", {})
    with pytest.raises(CollectorError):
        post_otlp("http://127.0.0.1:9", "logs", {}, timeout=1)


@pytest.mark.uc("UC-107", flow="A3", br=["BR-001", "BR-004"])
async def test_a_line_above_the_limit_is_refused_before_it_is_read_whole(monkeypatch):
    monkeypatch.setattr("services.stowaway.dataset.MAX_LINE_CHARS", 200)
    replay, collector, _ = _replay()
    report = await replay.run()
    assert report.outcome == INVALID
    assert "longer than 200" in report.detail
    assert collector.received == []


@pytest.mark.uc("UC-107", br=["BR-003"], cond=["Post-S-3"])
async def test_match_ids_are_rewritten_at_any_depth_and_in_log_bodies():
    replay, collector, _ = _replay()
    await replay.run()
    logs = next(body for signal, body in _sent(collector) if signal == "logs")
    record = [item for _, item in items("logs", logs)][1]
    body = {kv["key"]: kv["value"] for kv in record["body"]["kvlistValue"]["values"]}
    assert body["message"]["stringValue"] == f"game {GAME}-0badcafe over, not g-mini-10"
    assert body["game"]["kvlistValue"]["values"][0]["value"]["stringValue"] == f"{GAME}-0badcafe"
    ids = next(a for a in record["attributes"] if a["key"] == "game.ids")["value"]["arrayValue"]["values"]
    assert [v["stringValue"] for v in ids] == [f"{GAME}-0badcafe", "g-other"]
    text = json.dumps([body for _, body in _sent(collector)])
    assert GAME in text
    assert text.count(GAME) == text.count(f"{GAME}-0badcafe") + text.count("g-mini-10")
