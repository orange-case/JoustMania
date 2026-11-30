"""stowaway record writes a dataset that replay reads, and the command line of both (UC-107 BR-006, BR-007)."""

from __future__ import annotations

import gzip
import json
import urllib.error
import urllib.request

import pytest

from services.stowaway.cli import parse
from services.stowaway.dataset import DatasetError, load_manifest, merged
from services.stowaway.record import Recorder, serve
from services.stowaway.replay import DONE, PACE_BURST
from services.stowaway.tests.test_replay_uc107 import MINI, _replay


def _post(port: int, path: str, data: bytes, encoding: str | None = None) -> int:
    headers = {"Content-Type": "application/json"}
    if encoding:
        headers["Content-Encoding"] = encoding
    request = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status
    except urllib.error.HTTPError as e:
        return e.code


@pytest.fixture
def recording(tmp_path):
    recorder = Recorder(tmp_path, "gm-test", {"agent.decision.backend": "jev"}, "jev", "model-x", "a note")
    server = serve(recorder, host="127.0.0.1", port=0)
    yield tmp_path, recorder, server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.mark.uc("UC-107", br=["BR-001", "BR-007"])
def test_record_writes_a_dataset_replay_reads(recording):
    directory, recorder, port = recording
    for _, signal, body in merged(MINI):
        data = json.dumps(body).encode()
        encoding = "gzip" if signal == "metrics" else None
        assert _post(port, f"/v1/{signal}", gzip.compress(data) if encoding else data, encoding) == 200
    assert not (directory / "gm-test").exists()
    path = recorder.finish()
    assert path == directory / "gm-test"
    assert not (directory / "gm-test.partial").exists()
    manifest = load_manifest(path)
    original = load_manifest(MINI)
    assert (manifest.start_unix_nano, manifest.end_unix_nano) == (original.start_unix_nano, original.end_unix_nano)
    assert manifest.raw["matches"] == original.raw["matches"]
    assert manifest.raw["schema_version"] == "1.0.0"
    assert manifest.raw["flags"] == {"agent.decision.backend": "jev"}
    assert manifest.raw["agent"] == {"backend": "jev", "model": "model-x"}
    assert manifest.raw["notes"] == "a note"
    assert manifest.raw["signals"] == original.raw["signals"]
    assert [b for _, _, b in merged(path)] == [b for _, _, b in merged(MINI)]


@pytest.mark.uc("UC-107", br=["BR-007"])
async def test_a_recorded_dataset_replays(recording):
    directory, recorder, port = recording
    for _, signal, body in merged(MINI):
        _post(port, f"/v1/{signal}", json.dumps(body).encode())
    replay, collector, _ = _replay(path=recorder.finish(), pace=PACE_BURST)
    report = await replay.run()
    assert (report.outcome, report.requests) == (DONE, 5)


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_record_refuses_what_is_not_an_otlp_json_request(recording):
    _, recorder, port = recording
    assert _post(port, "/v1/profiles", b"{}") == 404
    assert _post(port, "/v1/traces", b"{nope") == 400
    assert _post(port, "/v1/traces", b"[1]") == 400
    assert _post(port, "/v1/traces", b"not gzip", "gzip") == 400
    assert recorder.manifest()["signals"]["traces"]["requests"] == 0


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_record_refuses_an_existing_name(tmp_path):
    (tmp_path / "gm-01").mkdir()
    with pytest.raises(DatasetError):
        Recorder(tmp_path, "gm-01")
    with pytest.raises(DatasetError):
        Recorder(tmp_path, "../gm-02")


@pytest.mark.uc("UC-107", br=["BR-006"])
def test_replay_command_line():
    args = parse(["replay", "--dataset", "gm-01"])
    assert (args.dataset, args.pace, args.endpoint, args.no_flagd) == ("gm-01", "realtime", None, False)
    args = parse(["replay", "--dataset", "gm-01", "--pace", "burst", "--endpoint", "http://x:4318", "--no-flagd"])
    assert (args.pace, args.no_flagd) == ("burst", True)


@pytest.mark.uc("UC-107", flow="A6", br=["BR-006"])
def test_replay_no_flagd_needs_an_endpoint():
    with pytest.raises(SystemExit):
        parse(["replay", "--dataset", "gm-01", "--no-flagd"])


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_record_flags_come_from_the_options_and_the_environment(monkeypatch):
    monkeypatch.setenv("STOWAWAY_RECORD_FLAGS", "ai.a=1, ai.b=x")
    args = parse(["record", "--dataset", "gm-01", "--flag", "ai.c=true"])
    assert args.flags == {"ai.a": "1", "ai.b": "x", "ai.c": "true"}
    with pytest.raises(SystemExit):
        parse(["record", "--dataset", "gm-01", "--flag", "nonsense"])


@pytest.mark.uc("UC-107", flow="A3", br=["BR-006"])
def test_main_exits_2_for_an_unknown_dataset(tmp_path):
    from services.stowaway.cli import main

    assert (
        main(["replay", "--dataset", "nope", "--dataset-dir", str(tmp_path), "--endpoint", "http://x", "--no-flagd"])
        == 2
    )


@pytest.mark.uc("UC-107", flow="A6", br=["BR-005", "BR-006"])
def test_main_replays_to_a_development_endpoint(monkeypatch):
    from services.stowaway import cli

    sent = []
    monkeypatch.setattr("services.stowaway.replay.post_otlp", lambda endpoint, *_: sent.append(endpoint) or 0)
    code = cli.main(
        [
            "replay",
            "--dataset",
            "mini",
            "--dataset-dir",
            str(MINI.parent),
            "--pace",
            "burst",
            "--endpoint",
            "http://dev:4318",
            "--no-flagd",
        ]
    )
    assert code == 0
    assert sent == ["http://dev:4318"] * 5


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_a_restarted_recorder_continues_the_partial_recording(tmp_path):
    requests = [(signal, body) for _, signal, body in merged(MINI)]
    first = Recorder(tmp_path, "gm-resume")
    for signal, body in requests[:2]:
        first.add(signal, body)
    for file in first._files.values():
        file.close()
    second = Recorder(tmp_path, "gm-resume")
    for signal, body in requests[2:]:
        second.add(signal, body)
    manifest = load_manifest(second.finish())
    assert manifest.raw["signals"] == load_manifest(MINI).raw["signals"]
    assert (manifest.start_unix_nano, manifest.end_unix_nano) == (
        load_manifest(MINI).start_unix_nano,
        load_manifest(MINI).end_unix_nano,
    )


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_a_torn_last_line_is_cut_off_on_restart(tmp_path):
    requests = [(signal, body) for _, signal, body in merged(MINI)]
    first = Recorder(tmp_path, "gm-torn")
    for signal, body in requests[:2]:
        first.add(signal, body)
    for file in first._files.values():
        file.close()
    traces = tmp_path / "gm-torn.partial" / "traces.jsonl"
    whole = traces.read_bytes()
    traces.write_bytes(whole + b'{"resourceSpans": [{"resou')
    second = Recorder(tmp_path, "gm-torn")
    assert traces.read_bytes() == whole
    for signal, body in requests[2:]:
        second.add(signal, body)
    path = second.finish()
    assert load_manifest(path).raw["signals"] == load_manifest(MINI).raw["signals"]
    assert len(list(merged(path))) == len(requests)


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_a_broken_line_before_the_end_is_not_a_torn_line(tmp_path):
    first = Recorder(tmp_path, "gm-broken")
    for file in first._files.values():
        file.close()
    (tmp_path / "gm-broken.partial" / "logs.jsonl").write_text('{"nope\n{"resourceLogs": []}\n')
    with pytest.raises(DatasetError, match="before the end"):
        Recorder(tmp_path, "gm-broken")


@pytest.mark.uc("UC-107", br=["BR-001", "BR-007"])
def test_gunzip_stops_at_the_limit_before_holding_the_output():
    from services.stowaway.record import TooLargeError, gunzip

    bomb = gzip.compress(b" " * (8 * 1024 * 1024))
    assert len(bomb) < 64 * 1024
    with pytest.raises(TooLargeError):
        gunzip(bomb, limit=1024)
    assert gunzip(gzip.compress(b"{}"), limit=1024) == b"{}"
    with pytest.raises(ValueError):
        gunzip(gzip.compress(b"{}")[:-4], limit=1024)


@pytest.mark.uc("UC-107", br=["BR-001", "BR-007"])
def test_record_refuses_a_request_above_the_limit(recording, monkeypatch):
    _, recorder, port = recording
    monkeypatch.setattr("services.stowaway.record.MAX_BODY_BYTES", 1000)
    assert _post(port, "/v1/traces", b" " * 1001 + b"{}") == 413
    assert _post(port, "/v1/traces", gzip.compress(b" " * 5000 + b"{}"), "gzip") == 413
    assert _post(port, "/v1/traces", gzip.compress(b'{"resourceSpans": []}'), "gzip") == 200
    assert recorder.manifest()["signals"]["traces"]["requests"] == 1
