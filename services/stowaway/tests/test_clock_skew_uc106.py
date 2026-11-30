"""UC-106 BR-010: clock-skewed controllers and the truth they carry."""

import asyncio

import pytest
from opentelemetry.trace import SpanKind

from services.stowaway.challenges import STOP_CHALLENGE_CHANGE, STOP_KILL_SWITCH, STOP_MATCH_END, Run
from services.stowaway.cli import parse
from services.stowaway.config import SettingsSource
from services.stowaway.match import match_from_event
from services.stowaway.skew import (
    EVENT_PEAK,
    MAX_OFFSET_S,
    MAX_RATE,
    MAX_SWINGS_PER_TICK,
    SPAN_SKEW,
    SPAN_SKEW_SWING,
    ClockSkew,
    applied_skew_ns,
    skew_controllers,
)
from services.stowaway.tests.fakes import FlagState, event

pytestmark = pytest.mark.uc("UC-106", br=["BR-006", "BR-010"])

NS = 1_000_000_000
T0 = 1_700_000_000 * NS


class Clock:
    def __init__(self, now: int) -> None:
        self.now = now

    def __call__(self) -> int:
        return self.now


class Clocks:
    """The wall clock read once at start; true time advances with the monotonic one."""

    def __init__(self) -> None:
        self.wall = Clock(T0)
        self.mono = Clock(5 * NS)

    def advance(self, seconds: float) -> None:
        self.mono.now += round(seconds * NS)
        self.wall.now += round(seconds * NS)

    def generator(self, tracer):
        return ClockSkew(tracer, wall_ns=self.wall, monotonic_ns=self.mono)


def _match(spans):
    parent = spans.tracer.start_span("game.phase.gameplay")
    match = match_from_event(event("game_started", parent_span=parent))
    assert match is not None
    return parent, match


async def _play(spans, flags, clocks, seconds, stop=None, wall_step_s=0.0):
    parent, match = _match(spans)
    run = Run("clock-skew", match, SettingsSource(read=flags, max_age=0.0), tick_s=0.005)
    task = asyncio.create_task(clocks.generator(spans.tracer).run(run))
    await asyncio.sleep(0.02)
    clocks.advance(seconds)
    clocks.wall.now += round(wall_step_s * NS)
    await asyncio.sleep(0.05)
    if stop is None:
        match.ended.set()
    else:
        stop()
    return parent, await asyncio.wait_for(task, 1.0)


def _named(spans, name):
    return [s for s in spans.get_finished_spans() if s.name == name]


def test_controllers_scale_with_intensity_and_are_capped():
    assert skew_controllers(0.0) == 1
    assert skew_controllers(1.0) == 4
    assert skew_controllers(2.5) == 10
    assert skew_controllers(4.0) == 16
    assert skew_controllers(100.0) == 16


def test_odd_controllers_run_ahead_even_ones_behind_by_their_share():
    assert applied_skew_ns(1, 4, 2.0, 0.01, 0.0) == NS // 2
    assert applied_skew_ns(2, 4, 2.0, 0.01, 0.0) == -NS
    assert applied_skew_ns(4, 4, 2.0, 0.01, 60.0) == -round(2.6 * NS)
    assert applied_skew_ns(1, 1, 2.0, 0.0, 30.0) == 2 * NS


@pytest.mark.uc("UC-106", br=["BR-007", "BR-010"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf"])
def test_non_finite_offset_and_rate_are_refused(value):
    with pytest.raises(SystemExit):
        parse(["run", "--skew-offset-s", value])
    with pytest.raises(SystemExit):
        parse(["run", "--skew-rate", value])
    with pytest.raises(ValueError):
        ClockSkew(offset_s=float(value))
    with pytest.raises(ValueError):
        ClockSkew(rate=float(value))


def test_offset_and_rate_are_clamped():
    gen = ClockSkew(offset_s=1e9, rate=-3.0)
    assert (gen._offset_s, gen._rate) == (MAX_OFFSET_S, 0.0)
    assert ClockSkew(rate=5.0)._rate == MAX_RATE


async def test_swings_are_stamped_with_the_skew_they_carry(spans):
    clocks = Clocks()
    flags = FlagState(enabled=True, challenge="clock-skew", intensity=1.0)
    parent, reason = await _play(spans, flags, clocks, 3.2)

    assert reason == STOP_MATCH_END
    (skew,) = _named(spans, SPAN_SKEW)
    assert skew.kind == SpanKind.CONSUMER
    assert skew.parent.span_id == parent.get_span_context().span_id
    assert skew.attributes["orangecase.synthetic"] is True
    assert skew.attributes["orangecase.challenge.name"] == "clock-skew"
    assert skew.attributes["stowaway.skew.controllers"] == 4
    assert skew.attributes["stowaway.skew.offset_s"] == 2.0
    assert skew.attributes["stowaway.skew.rate"] == 0.01
    assert skew.start_time == T0
    assert skew.end_time == T0 + round(3.2 * NS)

    swings = _named(spans, SPAN_SKEW_SWING)
    # Swings 0..3 have ended by 3.2 s (swing 3 ends at 3.15 s).
    assert len(swings) == 16
    assert skew.attributes["stowaway.skew.swings_emitted"] == 16
    assert skew.attributes["stowaway.stop_reason"] == STOP_MATCH_END
    for swing in swings:
        a = swing.attributes
        k = int(a["stowaway.skew.serial"].removeprefix("stowaway-skew-"))
        seq = a["stowaway.skew.seq"]
        applied = a["stowaway.skew.applied_ns"]
        assert swing.kind == SpanKind.INTERNAL
        assert swing.parent.span_id == skew.context.span_id
        assert a["orangecase.synthetic"] is True
        assert applied == applied_skew_ns(k, 4, 2.0, 0.01, float(seq))
        true_start = swing.start_time - applied
        assert true_start == T0 + seq * NS
        assert swing.end_time - swing.start_time == round(0.15 * NS)
        (peak,) = swing.events
        assert peak.name == EVENT_PEAK
        assert peak.timestamp - applied == true_start + round(0.075 * NS)
        # The reconstruction: every true swing lies inside the parent.
        assert skew.start_time <= true_start
        assert swing.end_time - applied <= skew.end_time


async def test_as_stamped_some_swings_fall_outside_their_parent(spans):
    clocks = Clocks()
    flags = FlagState(enabled=True, challenge="clock-skew", intensity=1.0)
    await _play(spans, flags, clocks, 1.2)
    (skew,) = _named(spans, SPAN_SKEW)
    swings = _named(spans, SPAN_SKEW_SWING)
    assert any(s.start_time < skew.start_time or s.end_time > skew.end_time for s in swings)


async def test_no_swing_before_it_has_ended(spans):
    clocks = Clocks()
    flags = FlagState(enabled=True, challenge="clock-skew", intensity=0.25)
    await _play(spans, flags, clocks, 0.1)
    assert _named(spans, SPAN_SKEW_SWING) == []
    (skew,) = _named(spans, SPAN_SKEW)
    assert skew.attributes["stowaway.skew.swings_emitted"] == 0


@pytest.mark.uc("UC-106", flow="A1", br=["BR-003", "BR-010"])
async def test_the_kill_switch_stops_the_swings(spans):
    clocks = Clocks()
    flags = FlagState(enabled=True, challenge="clock-skew", intensity=0.25)
    _, reason = await _play(spans, flags, clocks, 1.2, stop=lambda: flags.set(enabled=False))
    assert reason == STOP_KILL_SWITCH
    (skew,) = _named(spans, SPAN_SKEW)
    assert skew.attributes["stowaway.stop_reason"] == STOP_KILL_SWITCH
    assert len(_named(spans, SPAN_SKEW_SWING)) == 2


@pytest.mark.uc("UC-106", flow="A5", br=["BR-010"])
async def test_a_challenge_change_stops_the_swings(spans):
    clocks = Clocks()
    flags = FlagState(enabled=True, challenge="clock-skew")
    _, reason = await _play(spans, flags, clocks, 0.5, stop=lambda: flags.set(challenge="span-rounds"))
    assert reason == STOP_CHALLENGE_CHANGE


async def test_command_line_sets_offset_and_rate(spans):
    from services.stowaway.challenges import build_generators

    args = parse(["run", "--challenge", "clock-skew", "--skew-offset-s", "3600", "--skew-rate", "0.5"])
    gen = build_generators(spans.tracer, skew_offset_s=args.skew_offset_s, skew_rate=args.skew_rate)["clock-skew"]
    assert (gen._offset_s, gen._rate) == (3600.0, 0.5)
    default = build_generators(spans.tracer)["clock-skew"]
    assert (default._offset_s, default._rate) == (2.0, 0.01)


@pytest.mark.parametrize("step_s", [3600.0, -3600.0])
async def test_a_wall_clock_step_moves_no_swing(spans, step_s):
    clocks = Clocks()
    flags = FlagState(enabled=True, challenge="clock-skew", intensity=0.25)
    await _play(spans, flags, clocks, 2.2, wall_step_s=step_s)

    (skew,) = _named(spans, SPAN_SKEW)
    swings = _named(spans, SPAN_SKEW_SWING)
    assert [s.attributes["stowaway.skew.seq"] for s in swings] == [0, 1, 2]
    assert skew.end_time == T0 + round(2.2 * NS)
    for swing in swings:
        applied = swing.attributes["stowaway.skew.applied_ns"]
        assert swing.start_time - applied == T0 + swing.attributes["stowaway.skew.seq"] * NS
        assert swing.end_time - applied <= skew.end_time


@pytest.mark.uc("UC-106", flow="A1", br=["BR-003", "BR-010"])
async def test_a_long_stall_catches_up_a_few_swings_per_tick_and_the_kill_switch_still_stops_it(spans):
    clocks = Clocks()
    flags = FlagState(enabled=True, challenge="clock-skew", intensity=1.0)
    _, match = _match(spans)
    run = Run("clock-skew", match, SettingsSource(read=flags, max_age=0.0), tick_s=0.01)
    task = asyncio.create_task(clocks.generator(spans.tracer).run(run))
    await asyncio.sleep(0.005)
    clocks.advance(3600.0)
    await asyncio.sleep(0.03)
    flags.set(enabled=False)
    assert await asyncio.wait_for(task, 1.0) == STOP_KILL_SWITCH

    swings = _named(spans, SPAN_SKEW_SWING)
    # 3600 rounds are due; only a few ticks ran.
    assert 0 < len(swings) <= 4 * MAX_SWINGS_PER_TICK * 50
    (skew,) = _named(spans, SPAN_SKEW)
    assert skew.attributes["stowaway.skew.swings_emitted"] == len(swings)
