"""Recording and replaying a reference dataset (#2582, UC-107 BR-003, BR-007, FR-290).

Static checks: config.record.yaml only adds an exporter and three pipelines to config.yaml, and
docker-compose.record.yml runs the recorder capped, expendable and unpublished. With docker: the
collector image accepts the merged config, and the committed fixture dataset, replayed through the
collector's own routing filters, reaches the gateway sink whole and the agent and in-case sinks not
at all, while the same requests unmarked do reach the agent (telemetry.md §1.1, UC-107 Post-S-2).
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import urllib.error
import uuid

import infra_config as ic
import pytest
import yaml
from test_collector_gateway_overlay import GATEWAY_PIPELINES, OVERLAY_FILE, _merge
from test_hostile_wifi_compose import _ComposeLoader
from test_collector_synthetic_routing import (
    AGENT_FILTER,
    IN_CASE_FILTER,
    _collector_image,
    _post,
)

if str(ic.REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(ic.REPO_ROOT))
from services.stowaway.dataset import Rewriter, load_manifest, merged  # noqa: E402

RECORD_FILE = ic.REPO_ROOT / "services" / "otel-collector" / "config.record.yaml"
COMPOSE_RECORD_FILE = ic.REPO_ROOT / "docker-compose.record.yml"
FIXTURE = (
    ic.REPO_ROOT / "services" / "stowaway" / "tests" / "fixtures" / "datasets" / "mini"
)
EXPORTER = "otlp_http/record"
RECORD_PIPELINES = {
    "traces/record": "traces/gateway",
    "metrics/record": "metrics/gateway",
    "logs/record": "logs/gateway",
}
AGENT_EVENTS = "filter/agent_events"
AGENT_ONLY = "filter/gateway_agent_only"
BATCH = "batch/record"


@pytest.fixture(scope="module")
def collector() -> dict:
    return ic.load_yaml(ic.COLLECTOR_FILE)


@pytest.fixture(scope="module")
def record() -> dict:
    return ic.load_yaml(RECORD_FILE)


def _leaves(node: dict, prefix: tuple = ()) -> set[tuple]:
    out = set()
    for key, value in node.items():
        if isinstance(value, dict) and value:
            out |= _leaves(value, (*prefix, key))
        else:
            out.add((*prefix, key))
    return out


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_record_overlay_only_adds(collector, record):
    def get(config, path):
        for key in path:
            if not isinstance(config, dict) or key not in config:
                return None
            config = config[key]
        return config

    assert all(get(collector, path) is None for path in _leaves(record))
    merged_config = _merge(collector, record)
    assert merged_config["service"]["pipelines"] == {
        **collector["service"]["pipelines"],
        **record["service"]["pipelines"],
    }


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_record_pipelines_mirror_the_gateway_twins_and_export_only_to_the_recorder(
    collector, record
):
    gateway = ic.load_yaml(OVERLAY_FILE)["service"]["pipelines"]
    assert set(GATEWAY_PIPELINES) == set(RECORD_PIPELINES.values())
    for name, twin in RECORD_PIPELINES.items():
        spec = record["service"]["pipelines"][name]
        assert spec["receivers"] == ["otlp"]
        assert spec["exporters"] == [EXPORTER]
        twin_processors = [p for p in gateway[twin]["processors"] if p != AGENT_ONLY]
        assert spec["processors"] == [
            BATCH if p.startswith("batch") else p for p in twin_processors
        ]
        assert all(
            p in collector["processors"] or p in record["processors"]
            for p in spec["processors"]
        )


@pytest.mark.uc("UC-107", br=["BR-007"])
def test_record_exporter_stays_in_the_compose_network(record):
    exporter = record["exporters"][EXPORTER]
    assert exporter["endpoint"] == "http://stowaway-record:4318"
    assert exporter["encoding"] == "json"
    assert exporter["compression"] == "none"
    assert set(record["exporters"]) == {EXPORTER}
    # One small request at a time: stowaway record refuses one above 4 MiB.
    assert exporter["sending_queue"]["num_consumers"] == 1
    assert record["processors"][BATCH]["send_batch_max_size"] <= 1024


@pytest.mark.uc("UC-107", br=["BR-004", "BR-007"], cond=["Post-F-2"])
def test_recorder_runs_capped_expendable_unpublished_and_only_with_the_overlay():
    base = ic.load_yaml(ic.REPO_ROOT / "docker-compose.yml")
    svc = base["services"]["stowaway-record"]
    assert svc["profiles"] == ["record"]
    assert svc["command"][:2] == ["record", "--dataset"]
    assert "ports" not in svc
    assert svc["expose"] == ["4318"]
    assert svc["oom_score_adj"] == 500
    assert svc["cpuset"] == "${STOWAWAY_CPUSET:-3}"
    limits = svc["deploy"]["resources"]["limits"]
    assert (limits["memory"], float(limits["cpus"])) == ("128m", 0.25)
    assert svc["volumes"] == ["stowaway-datasets:/var/lib/stowaway/datasets"]
    assert "stowaway-datasets" in base["volumes"]
    overlay = COMPOSE_RECORD_FILE.read_text(encoding="utf-8")
    assert "profiles: !reset []" in overlay
    compose = yaml.load(overlay, Loader=_ComposeLoader)
    assert compose["services"]["otel-collector"]["command"] == [
        "--config=/etc/otel-collector-config.yaml",
        "--config=/etc/otel-collector-config.record.yaml",
    ]


@pytest.mark.uc("UC-107", br=["BR-005", "BR-006"])
def test_stowaway_replays_to_the_collector_http_receiver():
    svc = ic.load_yaml(ic.REPO_ROOT / "docker-compose.yml")["services"]["stowaway"]
    env = dict(item.split("=", 1) for item in svc["environment"])
    assert env["STOWAWAY_REPLAY_ENDPOINT"] == "http://otel-collector:4318"


# --------------------------------------------------------------------------- #
# With docker: the compose collector image.
# --------------------------------------------------------------------------- #
@pytest.mark.uc("UC-107", br=["BR-007"])
def test_collector_image_accepts_the_record_overlay(tmp_path):
    if not ic.docker_available():
        pytest.skip("docker not available")
    hostfs = tmp_path / "hostfs"
    hostfs.mkdir()
    result = subprocess.run(
        [
            "docker", "run", "--rm", "--network", "none",
            "-v", f"{ic.COLLECTOR_FILE}:/etc/a.yaml:ro", "-v", f"{RECORD_FILE}:/etc/b.yaml:ro",
            # The hostmetrics receivers stat their root_path while validating.
            "-v", f"{hostfs}:/hostfs/root:ro",
            _collector_image(), "validate", "--config=/etc/a.yaml", "--config=/etc/b.yaml",
        ],
        capture_output=True, text=True, timeout=300, check=False,
    )  # fmt: skip
    assert result.returncode == 0, result.stdout + result.stderr


_SINKS = {"agent": True, "incase": True, "gateway": False}
_COUNT_RE = {
    "traces": re.compile(r'"spans": (\d+)'),
    "metrics": re.compile(r'"data points": (\d+)'),
    "logs": re.compile(r'"log records": (\d+)'),
}
_SINK_RE = re.compile(r'"otelcol\.component\.id": "debug/(\w+)"')


def _routing_config(collector: dict) -> dict:
    """The collector's own agent and in-case filters, one debug sink per destination."""
    processors = {
        ("agent", "traces"): [AGENT_FILTER],
        ("agent", "metrics"): [AGENT_FILTER],
        ("agent", "logs"): [AGENT_EVENTS],
        ("incase", "traces"): [IN_CASE_FILTER],
        ("incase", "metrics"): [IN_CASE_FILTER],
    }
    pipelines = {
        f"{signal}/{sink}": {
            "receivers": ["otlp"],
            "processors": processors.get((sink, signal), []),
            "exporters": [f"debug/{sink}"],
        }
        for sink in _SINKS
        for signal in ("traces", "metrics", "logs")
        if (sink, signal)
        != ("incase", "logs")  # the in-case logs go to the debug exporter only
    }
    return {
        "receivers": {"otlp": {"protocols": {"http": {"endpoint": "0.0.0.0:4318"}}}},
        "processors": {
            p: collector["processors"][p]
            for p in (AGENT_FILTER, IN_CASE_FILTER, AGENT_EVENTS)
        },
        "exporters": {f"debug/{s}": {"verbosity": "basic"} for s in _SINKS},
        "service": {"pipelines": pipelines},
    }


def _counts(logs: str) -> dict[tuple[str, str], int]:
    out: dict[tuple[str, str], int] = {}
    for line in logs.splitlines():
        sink = _SINK_RE.search(line)
        if not sink:
            continue
        for signal, pattern in _COUNT_RE.items():
            if m := pattern.search(line):
                key = (sink.group(1), signal)
                out[key] = out.get(key, 0) + int(m.group(1))
    return out


def _requests(marked: bool) -> list[tuple[str, dict]]:
    manifest = load_manifest(FIXTURE)
    rewriter = Rewriter(manifest, "0badcafe", 0)
    out = []
    for _, signal, body in merged(FIXTURE):
        if marked:
            rewriter.rewrite(signal, body)
        out.append((signal, body))
    return out


def _run(
    tmp_path, collector: dict, requests: list[tuple[str, dict]], expect: dict
) -> dict:
    cfg = tmp_path / "routing.json"
    cfg.write_text(json.dumps(_routing_config(collector)))
    name = f"uc107-replay-{uuid.uuid4().hex[:8]}"
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", "--name", name, "-p", "127.0.0.1::4318",
            "-v", f"{cfg}:/etc/routing.json:ro", _collector_image(), "--config=/etc/routing.json",
        ],
        capture_output=True, text=True, check=True, timeout=300,
    )  # fmt: skip
    try:
        port = int(
            subprocess.run(
                ["docker", "port", name, "4318/tcp"], capture_output=True, text=True, check=True, timeout=30
            ).stdout.split(":")[-1].split()[0]
        )  # fmt: skip
        deadline = time.monotonic() + 30
        signal, body = requests[0]
        while True:
            try:
                _post(port, signal, body)
                break
            except (urllib.error.URLError, ConnectionError, OSError):
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.5)
        for signal, body in requests[1:]:
            _post(port, signal, body)
        deadline = time.monotonic() + 15
        while True:
            logs = subprocess.run(
                ["docker", "logs", name], capture_output=True, text=True, timeout=30
            )
            got = _counts(logs.stdout + logs.stderr)
            if all(got.get(key, 0) >= n for key, n in expect.items()):
                time.sleep(1)  # a late batch to a sink that should stay empty
                logs = subprocess.run(
                    ["docker", "logs", name], capture_output=True, text=True, timeout=30
                )
                return _counts(logs.stdout + logs.stderr)
            if time.monotonic() > deadline:
                raise AssertionError(f"collector exported too little: {got}")
            time.sleep(0.5)
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


_WHOLE = {("gateway", "traces"): 4, ("gateway", "metrics"): 3, ("gateway", "logs"): 2}


@pytest.mark.uc("UC-107", steps=[6], br=["BR-003"], cond=["Post-S-2"])
def test_replayed_fixture_reaches_the_gateway_and_never_the_agent(tmp_path, collector):
    if not ic.docker_available():
        pytest.skip("docker not available")
    got = _run(tmp_path, collector, _requests(marked=True), _WHOLE)
    assert {k: v for k, v in got.items() if k[0] == "gateway"} == _WHOLE
    assert {k: v for k, v in got.items() if k[0] != "gateway" and v} == {}


@pytest.mark.uc("UC-107", steps=[6], br=["BR-003"], cond=["Post-S-2"])
def test_the_same_fixture_unmarked_does_reach_the_agent(tmp_path, collector):
    """The control: without the replay's marker the agent would get the spans, metrics and its log event."""
    if not ic.docker_available():
        pytest.skip("docker not available")
    expect = {("agent", "traces"): 4, ("agent", "metrics"): 3, ("agent", "logs"): 1}
    got = _run(tmp_path, collector, _requests(marked=False), expect)
    assert {k: v for k, v in got.items() if k[0] == "agent"} == expect
