"""UC-106 BR-009, A7 (FR-287): the uplink proxy cuts the gateway link on purpose, and the challenge marks it."""

import asyncio
import logging

import pytest
from opentelemetry.trace import SpanKind

from services.stowaway import cli
from services.stowaway.challenges import (
    EVENT_CUT,
    EVENT_RESTORED,
    OUTAGE_DEADLINE_SLACK_S,
    SPAN_OUTAGE,
    STOP_KILL_SWITCH,
    STOP_MATCH_END,
    STOP_TARGET,
    STOP_UPLINK_UNAVAILABLE,
    HostileWifi,
    Run,
    build_generators,
)
from services.stowaway.config import SettingsSource
from services.stowaway.match import match_from_event
from services.stowaway.tests.fakes import FlagState, event
from services.stowaway.uplink import MAX_CUT_S, UplinkControl, UplinkProxy, clamp_cut, gateway_target

SYNTH = "orangecase.synthetic"


# --------------------------------------------------------------------------- #
# The proxy
# --------------------------------------------------------------------------- #
class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def _echo_server():
    async def echo(reader, writer):
        while data := await reader.read(1024):
            writer.write(data)
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(echo, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


@pytest.fixture
async def rig():
    echo, echo_port = await _echo_server()
    clock = Clock()
    proxy = UplinkProxy(("127.0.0.1", echo_port), clock=clock)
    servers = await proxy.serve("127.0.0.1", 0, 0)
    ports = [s.sockets[0].getsockname()[1] for s in servers]
    yield proxy, clock, echo_port, ports[0], ports[1]
    for server in (*servers, echo):
        server.close()


async def _connect(proxy_port: int, target: str):
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    writer.write(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    await writer.drain()
    status = await asyncio.wait_for(reader.readline(), 2)
    if status.startswith(b"HTTP/1.1 200"):
        await asyncio.wait_for(reader.readuntil(b"\r\n"), 2)  # the blank line ending the reply
    return int(status.split()[1]), reader, writer


async def _roundtrip(reader, writer, data: bytes) -> bytes:
    writer.write(data)
    await writer.drain()
    return await asyncio.wait_for(reader.readexactly(len(data)), 2)


@pytest.mark.uc("UC-106", br=["BR-009"])
async def test_the_proxy_tunnels_to_the_gateway_until_cut_and_again_after_restore(rig):
    proxy, _, echo_port, proxy_port, _ = rig
    status, reader, writer = await _connect(proxy_port, f"127.0.0.1:{echo_port}")
    assert status == 200
    assert await _roundtrip(reader, writer, b"span") == b"span"
    assert proxy.state()["tunnels"] == 1

    proxy.cut(60)
    assert await asyncio.wait_for(reader.read(), 2) == b"", "a cut closes the open tunnel"
    status, _, w = await _connect(proxy_port, f"127.0.0.1:{echo_port}")
    assert status == 503
    w.close()

    proxy.restore()
    status, reader, writer = await _connect(proxy_port, f"127.0.0.1:{echo_port}")
    assert status == 200
    assert await _roundtrip(reader, writer, b"back") == b"back"
    writer.close()


@pytest.mark.uc("UC-106", br=["BR-009"])
async def test_a_cut_always_ends_at_its_deadline(rig):
    proxy, clock, echo_port, proxy_port, _ = rig
    proxy.cut(30)
    assert proxy.state()["cut"] is True
    assert proxy.state()["remaining_s"] == 30
    clock.now += 30
    assert proxy.state() == {"cut": False, "remaining_s": 0.0, "tunnels": 0}
    status, _, writer = await _connect(proxy_port, f"127.0.0.1:{echo_port}")
    assert status == 200
    writer.close()


@pytest.mark.uc("UC-106", br=["BR-009"])
@pytest.mark.parametrize(
    ("request_line", "status"),
    [("CONNECT example.org:443 HTTP/1.1", 403), ("CONNECT 127.0.0.1:1 HTTP/1.1", 403), ("GET / HTTP/1.1", 405)],
    ids=["other-host", "other-port", "not-connect"],
)
async def test_the_proxy_tunnels_nowhere_but_the_gateway(rig, request_line, status):
    _, _, _, proxy_port, _ = rig
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy_port)
    writer.write(f"{request_line}\r\n\r\n".encode())
    await writer.drain()
    assert int((await asyncio.wait_for(reader.readline(), 2)).split()[1]) == status
    writer.close()


@pytest.mark.uc("UC-106", br=["BR-009"])
async def test_the_control_api_cuts_restores_and_reports(rig):
    proxy, _, _, _, control_port = rig
    control = UplinkControl(f"http://127.0.0.1:{control_port}")
    assert await asyncio.to_thread(control.cut, 5000) == MAX_CUT_S, "the deadline is clamped"
    assert (await asyncio.to_thread(control.state))["cut"] is True
    assert await asyncio.to_thread(control.restore) is True
    assert proxy.is_cut() is False
    assert await asyncio.to_thread(control.cut, 0) is None, "a cut needs a positive length"
    assert proxy.is_cut() is False


@pytest.mark.uc("UC-106", flow="A7", br=["BR-009"])
def test_an_unreachable_control_answers_instead_of_raising():
    control = UplinkControl("http://127.0.0.1:9", timeout=0.5)
    assert control.cut(10) is None
    assert control.restore() is False
    assert control.state() is None


@pytest.mark.uc("UC-106", br=["BR-009"])
@pytest.mark.parametrize(
    ("value", "target"),
    [
        ("otlp.example.org", ("otlp.example.org", 443)),
        ("otlp.example.org:8443", ("otlp.example.org", 8443)),
        ("", None),
        ("https://otlp.example.org", None),
        ("host:notaport", None),
    ],
)
def test_gateway_target(value, target):
    assert gateway_target(value) == target


def test_clamp_cut():
    assert clamp_cut("12") == 12.0
    assert clamp_cut(10_000) == MAX_CUT_S
    for bad in ("", "x", 0, -1, float("nan"), None):
        assert clamp_cut(bad) is None


# --------------------------------------------------------------------------- #
# The challenge
# --------------------------------------------------------------------------- #
class FakeControl:
    def __init__(self, cut_ok: bool = True, restore_ok: bool = True) -> None:
        self.cut_ok = cut_ok
        self.restore_ok = restore_ok
        self.calls: list[tuple] = []

    def cut(self, seconds):
        self.calls.append(("cut", seconds))
        return seconds if self.cut_ok else None

    def restore(self):
        self.calls.append(("restore",))
        return self.restore_ok


def _match(spans):
    parent = spans.tracer.start_span("game.phase.gameplay")
    match = match_from_event(event("game_started", parent_span=parent))
    assert match is not None
    return parent, match


def _run(match, flags):
    return Run("hostile-wifi", match, SettingsSource(read=flags, max_age=0.0), tick_s=0.01)


def _outage(spans):
    (span,) = [s for s in spans.get_finished_spans() if s.name == SPAN_OUTAGE]
    return span


@pytest.mark.uc("UC-106", flow="main", steps=[4, 5], br=["BR-001", "BR-006", "BR-009"])
async def test_the_outage_is_cut_and_restored_on_the_match_trace(spans):
    parent, match = _match(spans)
    control = FakeControl()
    flags = FlagState(enabled=True, challenge="hostile-wifi")
    reason = await HostileWifi(control, spans.tracer, outage_s=0.05).run(_run(match, flags))

    assert reason == STOP_TARGET
    assert control.calls == [("cut", 0.05 + OUTAGE_DEADLINE_SLACK_S), ("restore",)]
    span = _outage(spans)
    assert span.kind == SpanKind.CONSUMER
    assert span.parent.span_id == parent.get_span_context().span_id
    assert span.context.trace_id == parent.get_span_context().trace_id
    assert span.attributes[SYNTH] is True
    assert span.attributes["orangecase.challenge.name"] == "hostile-wifi"
    assert span.attributes["stowaway.stop_reason"] == STOP_TARGET
    assert span.attributes["stowaway.uplink.restore_ok"] is True
    assert [e.name for e in span.events] == [EVENT_CUT, EVENT_RESTORED]
    assert span.events[0].attributes["stowaway.uplink.deadline_s"] == pytest.approx(30.05)
    assert span.events[1].timestamp - span.events[0].timestamp >= 0.05e9


@pytest.mark.uc("UC-106", flow="A1", br=["BR-003", "BR-009"])
async def test_the_kill_switch_ends_the_cut_at_once(spans):
    _, match = _match(spans)
    control = FakeControl()
    flags = FlagState(enabled=True, challenge="hostile-wifi")
    task = asyncio.create_task(HostileWifi(control, spans.tracer, outage_s=60).run(_run(match, flags)))
    await asyncio.sleep(0.05)
    flags.set(enabled=False)
    assert await asyncio.wait_for(task, 1.0) == STOP_KILL_SWITCH
    assert control.calls[-1] == ("restore",)
    assert _outage(spans).attributes["stowaway.stop_reason"] == STOP_KILL_SWITCH


@pytest.mark.uc("UC-106", flow="main", steps=[5], br=["BR-009"])
async def test_the_match_end_ends_the_cut(spans):
    _, match = _match(spans)
    control = FakeControl(restore_ok=False)
    flags = FlagState(enabled=True, challenge="hostile-wifi")
    task = asyncio.create_task(HostileWifi(control, spans.tracer, outage_s=60).run(_run(match, flags)))
    await asyncio.sleep(0.05)
    match.ended.set()
    assert await asyncio.wait_for(task, 1.0) == STOP_MATCH_END
    span = _outage(spans)
    assert span.attributes["stowaway.uplink.restore_ok"] is False, "the proxy's deadline ends this cut"
    assert [e.name for e in span.events] == [EVENT_CUT, EVENT_RESTORED]


@pytest.mark.uc("UC-106", flow="A2", steps=[2], br=["BR-009"])
async def test_a_second_match_neither_cuts_again_nor_ends_the_owners_cut(spans):
    """The primary and the pattern tracker share the generator: only the first match cuts."""
    _, first = _match(spans)
    second = match_from_event(event("game_started", game_id="g2", parent_span=spans.tracer.start_span("p2")))
    control = FakeControl()
    flags = FlagState(enabled=True, challenge="hostile-wifi")
    generator = HostileWifi(control, spans.tracer, outage_s=60)
    owner = asyncio.create_task(generator.run(_run(first, flags)))
    await asyncio.sleep(0.05)
    other = asyncio.create_task(generator.run(_run(second, flags)))
    await asyncio.sleep(0.05)
    second.ended.set()
    assert await asyncio.wait_for(other, 1.0) == STOP_MATCH_END
    assert control.calls == [("cut", 90.0)], "the second match neither cut nor restored"
    assert not owner.done()
    first.ended.set()
    assert await asyncio.wait_for(owner, 1.0) == STOP_MATCH_END
    assert control.calls == [("cut", 90.0), ("restore",)]
    (span,) = [s for s in spans.get_finished_spans() if s.name == SPAN_OUTAGE]
    assert span.attributes["game.id"] == "g1"

    # The cut is free again for the next match.
    third = match_from_event(event("game_started", game_id="g3", parent_span=spans.tracer.start_span("p3")))
    task = asyncio.create_task(generator.run(_run(third, flags)))
    await asyncio.sleep(0.05)
    assert control.calls[-1] == ("cut", 90.0)
    third.ended.set()
    await asyncio.wait_for(task, 1.0)


@pytest.mark.uc("UC-106", flow="A7", steps=[2], br=["BR-009"])
async def test_a_refused_cut_ends_the_outage_span_without_events(spans):
    _, match = _match(spans)
    control = FakeControl(cut_ok=False)
    flags = FlagState(enabled=True, challenge="hostile-wifi")
    reason = await HostileWifi(control, spans.tracer, outage_s=60).run(_run(match, flags))
    assert reason == STOP_UPLINK_UNAVAILABLE
    assert control.calls == [("cut", 90.0)]
    span = _outage(spans)
    assert span.events == ()
    assert span.attributes["stowaway.stop_reason"] == STOP_UPLINK_UNAVAILABLE
    assert "stowaway.uplink.restore_ok" not in span.attributes


@pytest.mark.uc("UC-106", flow="A7", steps=[1], br=["BR-009"])
async def test_without_a_control_url_the_challenge_emits_nothing(spans, caplog):
    _, match = _match(spans)
    flags = FlagState(enabled=True, challenge="hostile-wifi")
    with caplog.at_level(logging.WARNING):
        task = asyncio.create_task(HostileWifi(None, spans.tracer).run(_run(match, flags)))
        await asyncio.sleep(0.03)
        flags.set(enabled=False)
        assert await asyncio.wait_for(task, 1.0) == STOP_KILL_SWITCH
    assert "STOWAWAY_UPLINK_CONTROL" in caplog.text
    assert spans.get_finished_spans() == ()


@pytest.mark.uc("UC-106", br=["BR-006", "BR-009"])
async def test_the_built_generator_runs_a_cut(spans, metric_reader):
    """The call path the runner uses: build_generators, then run the hostile-wifi generator."""
    control = FakeControl()
    generators = build_generators(spans.tracer, metric_reader.meter, uplink=control, outage_s=0.02)
    assert isinstance(generators["hostile-wifi"], HostileWifi)
    _, match = _match(spans)
    flags = FlagState(enabled=True, challenge="hostile-wifi")
    assert await generators["hostile-wifi"].run(_run(match, flags)) == STOP_TARGET
    assert [c[0] for c in control.calls] == ["cut", "restore"]
    assert _outage(spans).attributes["stowaway.outage_s"] == 0


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
@pytest.mark.uc("UC-106", br=["BR-007", "BR-009"])
def test_outage_length_is_bounded_on_the_command_line():
    assert cli.parse(["run", "--outage-s", "60"]).outage_s == 60
    assert cli.parse(["run"]).outage_s is None
    for bad in ("0", "901", "x"):
        with pytest.raises(SystemExit):
            cli.parse(["run", "--outage-s", bad])
    assert cli.parse(["uplink-proxy"]).command == "uplink-proxy"


@pytest.mark.uc("UC-106", flow="A7", steps=[1], br=["BR-009"])
def test_the_control_url_comes_from_the_environment(monkeypatch):
    monkeypatch.delenv("STOWAWAY_UPLINK_CONTROL", raising=False)
    assert cli.uplink_control() is None
    monkeypatch.setenv("STOWAWAY_UPLINK_CONTROL", "http://uplink:3129")
    assert isinstance(cli.uplink_control(), UplinkControl)
