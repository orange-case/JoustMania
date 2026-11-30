"""UC-106 BR-009, NFR-064 (#2578): an uplink cut loses no gateway span once the link is back.

The case collector image runs the real gateway exporter, its persistent queue and the traces
pipeline of ``config.gateway.yaml`` (processors from ``config.yaml``), with only an OTLP/HTTP
receiver. It dials a local TLS mock gateway through the real ``uplink`` proxy
(``services/stowaway/uplink.py``), which the test cuts over the control API as the challenge does.
Spans are posted throughout. During the cut the gateway gets nothing; halfway through the
collector restarts (``docker restart``, graceful). After the restore every span the collector
accepted must reach the gateway in the NFR-064 replay budget, and the collector's memory must stay
below the memory limiter's 600 MiB (NFR-021) without an OOM kill.

The booth cut is 5 min; CI cuts for ``UPLINK_OUTAGE_S`` (default 60 s) so the e2e job stays short
(NFR-064 notes the gap). The collector runs on the host network so it reaches the proxy and the
mock on the loopback.
"""

from __future__ import annotations

import asyncio
import copy
import gzip
import json
import os
import secrets
import shutil
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from services.stowaway.uplink import UplinkControl, UplinkProxy

REPO = Path(__file__).resolve().parents[2]
BASE_CONFIG = REPO / "services" / "otel-collector" / "config.yaml"
GATEWAY_CONFIG = REPO / "services" / "otel-collector" / "config.gateway.yaml"
EXPORTER = "otlp_http/gateway"
STORAGE = "file_storage/gateway"
PIPELINE = "traces/gateway"
TOKEN = "test-token"

OUTAGE_S = float(os.getenv("UPLINK_OUTAGE_S", "60"))
SEND_EVERY_S = 0.1
SPANS_PER_POST = 100
LINK_UP_S = 5.0
# NFR-064: the first replay within 15 s, the backlog within 90 s after that.
REPLAY_BUDGET_S = 105.0
MEMORY_LIMIT_MIB = 600
CONTAINER_MEMORY = "768m"
MIB = 1024 * 1024


# --------------------------------------------------------------------------- #
# Mock gateway: TLS, OTLP/HTTP protobuf, records the span ids it received
# --------------------------------------------------------------------------- #
def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = value = 0
    while True:
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, i
        shift += 7


def _fields(buf: bytes):
    """(field number, value) of a protobuf message; LEN values as bytes, others skipped."""
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            _, i = _varint(buf, i)
        elif wire == 1:
            i += 8
        elif wire == 5:
            i += 4
        elif wire == 2:
            size, i = _varint(buf, i)
            yield number, buf[i : i + size]
            i += size
        else:
            raise ValueError(f"unexpected wire type {wire}")


def span_ids(request: bytes) -> list[str]:
    """Span ids of an ExportTraceServiceRequest: resource_spans(1) > scope_spans(2) > spans(2) > span_id(2)."""
    ids = []
    for n1, resource_spans in _fields(request):
        if n1 != 1:
            continue
        for n2, scope_spans in _fields(resource_spans):
            if n2 != 2:
                continue
            for n3, span in _fields(scope_spans):
                if n3 != 2:
                    continue
                ids.extend(value.hex() for n4, value in _fields(span) if n4 == 2)
    return ids


class Gateway:
    def __init__(self, cert: Path, key: Path) -> None:
        self.lock = threading.Lock()
        self.ids: set[str] = set()
        self.requests = 0
        self.bad_auth = 0
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):  # noqa: N802 - http.server API
                body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                if self.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                with gateway.lock:
                    gateway.requests += 1
                    if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                        gateway.bad_auth += 1
                    if self.path == "/v1/traces":
                        gateway.ids.update(span_ids(body))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        self.server.socket = context.wrap_socket(self.server.socket, server_side=True)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def received(self) -> set[str]:
        with self.lock:
            return set(self.ids)

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


# --------------------------------------------------------------------------- #
# The uplink proxy, on its own event loop thread
# --------------------------------------------------------------------------- #
class Uplink:
    def __init__(self, gateway_port: int) -> None:
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        proxy = UplinkProxy(("localhost", gateway_port))
        future = asyncio.run_coroutine_threadsafe(
            proxy.serve("127.0.0.1", 0, 0), self.loop
        )
        self.servers = future.result(10)
        self.proxy_port, control_port = (
            s.sockets[0].getsockname()[1] for s in self.servers
        )
        self.control = UplinkControl(f"http://127.0.0.1:{control_port}")

    def close(self) -> None:
        for server in self.servers:
            self.loop.call_soon_threadsafe(server.close)
        self.loop.call_soon_threadsafe(self.loop.stop)


# --------------------------------------------------------------------------- #
# Collector
# --------------------------------------------------------------------------- #
def collector_config(receiver_port: int) -> dict:
    """The real gateway exporter, storage and traces pipeline; only the receiver is the test's."""
    base = yaml.safe_load(BASE_CONFIG.read_text(encoding="utf-8"))
    overlay = yaml.safe_load(GATEWAY_CONFIG.read_text(encoding="utf-8"))
    pipeline = overlay["service"]["pipelines"][PIPELINE]
    exporter = copy.deepcopy(overlay["exporters"][EXPORTER])
    exporter["tls"] = {"ca_file": "/etc/uc106/cert.pem"}
    return {
        "receivers": {
            "otlp": {"protocols": {"http": {"endpoint": f"127.0.0.1:{receiver_port}"}}}
        },
        "processors": {
            name: base["processors"][name] for name in pipeline["processors"]
        },
        "exporters": {EXPORTER: exporter},
        "extensions": {STORAGE: overlay["extensions"][STORAGE]},
        "service": {
            "extensions": [STORAGE],
            "telemetry": {"metrics": {"level": "none"}},
            "pipelines": {PIPELINE: {**pipeline, "receivers": ["otlp"]}},
        },
    }


def _docker(*args: str, timeout: float = 60, check: bool = True) -> str:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=check
    ).stdout.strip()


def _free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _memory_mib(name: str, file: str) -> float | None:
    out = _docker("exec", name, "cat", f"/sys/fs/cgroup/{file}", check=False)
    return int(out) / MIB if out.isdigit() else None


# --------------------------------------------------------------------------- #
# Load
# --------------------------------------------------------------------------- #
class Sender:
    """Posts SPANS_PER_POST spans every SEND_EVERY_S; remembers the ids the collector accepted."""

    def __init__(self, port: int) -> None:
        self.url = f"http://127.0.0.1:{port}/v1/traces"
        self.accepted: set[str] = set()
        self.refused = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def post_once(self) -> bool:
        now = time.time_ns()
        trace_id = secrets.token_hex(16)
        ids = [secrets.token_hex(8) for _ in range(SPANS_PER_POST)]
        body = {
            "resourceSpans": [
                {
                    "resource": {
                        "attributes": [
                            {
                                "key": "service.name",
                                "value": {"stringValue": "uc106-hostile-wifi"},
                            }
                        ]
                    },
                    "scopeSpans": [
                        {
                            "scope": {"name": "uc106"},
                            "spans": [
                                {
                                    "traceId": trace_id,
                                    "spanId": span_id,
                                    "name": "uplink.load",
                                    "kind": 1,
                                    "startTimeUnixNano": str(now),
                                    "endTimeUnixNano": str(now + 1000),
                                }
                                for span_id in ids
                            ],
                        }
                    ],
                }
            ]
        }
        request = urllib.request.Request(
            self.url,
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as response:  # noqa: S310 - loopback
                ok = response.status == 200
        except (urllib.error.URLError, OSError):
            ok = False
        if ok:
            self.accepted.update(ids)
        else:
            self.refused += 1
        return ok

    def _run(self) -> None:
        while not self._stop.is_set():
            self.post_once()
            self._stop.wait(SEND_EVERY_S)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(10)


def _wait(predicate, timeout: float, step: float = 0.5) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(step)
    return predicate()


@pytest.fixture
def certs(tmp_path):
    if shutil.which("openssl") is None:
        pytest.skip("openssl not available")
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run(
        [
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
            "-nodes", "-keyout", str(key), "-out", str(cert), "-days", "1", "-subj", "/CN=localhost",
            "-addext", "subjectAltName=DNS:localhost",
        ],
        capture_output=True, check=True, timeout=30,
    )  # fmt: skip
    cert.chmod(0o644)
    return cert, key


@pytest.mark.uc("UC-106", br=["BR-009"])
@pytest.mark.uc("UC-035", flow="A7", steps=[4])
@pytest.mark.nfr("NFR-064", "NFR-029", "NFR-021")
def test_an_uplink_cut_loses_no_span_once_the_link_is_back(
    docker_compose, tmp_path, certs
):
    image = _docker(
        "inspect", "joustmania-otel-collector", "--format", "{{.Config.Image}}"
    )
    cert, key = certs
    gateway = Gateway(cert, key)
    uplink = Uplink(gateway.port)
    receiver_port = _free_port()
    (tmp_path / "collector.json").write_text(
        json.dumps(collector_config(receiver_port))
    )
    name = f"uc106-collector-{uuid.uuid4().hex[:8]}"
    volume = f"{name}-queue"
    _docker("volume", "create", volume)
    sender = Sender(receiver_port)
    try:
        _docker(
            "run", "-d", "--name", name, "--network", "host", "--memory", CONTAINER_MEMORY,
            "-e", f"ORANGECASE_GATEWAY_HOST=localhost:{gateway.port}",
            "-e", f"ORANGECASE_GATEWAY_TOKEN={TOKEN}",
            "-e", f"ORANGECASE_UPLINK_PROXY=http://127.0.0.1:{uplink.proxy_port}",
            "-v", f"{tmp_path}:/etc/uc106:ro", "-v", f"{volume}:/var/lib/otelcol/queue",
            image, "--config=/etc/uc106/collector.json",
        )  # fmt: skip
        assert _wait(sender.post_once, 60, 1.0), (
            f"collector never accepted spans:\n{_docker('logs', name, check=False)}"
        )
        sender.start()

        # Link up: spans flow through the proxy.
        time.sleep(LINK_UP_S)
        assert _wait(lambda: len(gateway.received()) > 0, 30), (
            "nothing reached the gateway through the proxy"
        )
        assert gateway.bad_auth == 0

        # Cut, as the challenge does; requests in flight settle first.
        assert uplink.control.cut(OUTAGE_S + 120) is not None
        time.sleep(2)
        during = len(gateway.received())
        time.sleep(OUTAGE_S / 2)
        peak_before_restart = _memory_mib(name, "memory.peak")
        _docker("restart", "-t", "30", name, timeout=90)
        assert _wait(sender.post_once, 60, 1.0), (
            "collector did not come back after the restart"
        )
        time.sleep(OUTAGE_S / 2)
        assert len(gateway.received()) == during, (
            "spans reached the gateway during the cut"
        )

        # Restore; the backlog replays.
        restored_at = time.monotonic()
        assert uplink.control.restore() is True
        time.sleep(LINK_UP_S)
        sender.stop()
        accepted = set(sender.accepted)
        assert _wait(lambda: accepted <= gateway.received(), REPLAY_BUDGET_S, 1.0), (
            f"{len(accepted - gateway.received())} of {len(accepted)} accepted spans never reached the gateway"
            f" ({time.monotonic() - restored_at:.0f} s after the restore)"
        )

        state = json.loads(_docker("inspect", name, "--format", "{{json .State}}"))
        assert state["Running"] is True and state["OOMKilled"] is False
        for peak in (peak_before_restart, _memory_mib(name, "memory.peak")):
            if peak is not None:
                assert peak < MEMORY_LIMIT_MIB, (
                    f"collector peaked at {peak:.0f} MiB (NFR-021)"
                )
        assert gateway.bad_auth == 0
    finally:
        sender.stop()
        _docker("rm", "-f", name, check=False)
        _docker("volume", "rm", "-f", volume, check=False)
        uplink.close()
        gateway.close()
