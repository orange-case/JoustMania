"""The challenge generators (UC-106 BR-006; telemetry.md §3.5)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import threading
import time
from collections.abc import Callable

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics.export import MetricExporter
from opentelemetry.trace import SpanKind

from lib.challenge_flags import ATTR_NAME as ATTR_CHALLENGE_NAME
from lib.span_count import DELIVERED, DeliveredSpans, flush_spans, record_span_count
from services.stowaway import metrics as stowaway_metrics
from services.stowaway.config import Settings, SettingsSource
from services.stowaway.match import Match
from services.stowaway.synthetic import SYNTHETIC_ATTR
from services.stowaway.uplink import MAX_CUT_S, UplinkControl

logger = logging.getLogger(__name__)

TICK_S = 0.05

STOP_TARGET = "target"
STOP_MATCH_END = "match_end"
STOP_KILL_SWITCH = "kill_switch"
STOP_CHALLENGE_CHANGE = "challenge_change"
STOP_UPLINK_UNAVAILABLE = "uplink_unavailable"

SPAN_PADDING = "stowaway.padding"
SPAN_PADDING_CHILD = "stowaway.padding.span"
SPAN_SWING = "stowaway.swing"
METRIC_SWING = "stowaway_swing_accel_magnitude"
SPAN_OUTAGE = "stowaway.uplink.outage"
EVENT_CUT = "uplink.cut"
EVENT_RESTORED = "uplink.restored"

PADDING_SPANS_PER_S = 500.0
# Every round's target is reached this long into the match at the latest (UC-103 BR-002).
PADDING_WINDOW_S = 100.0
# A stalled loop must not turn into one huge burst.
PADDING_MAX_BACKLOG_S = 0.5
SWING_PLAYERS = 4
SWING_PERIOD_S = 3.0
SWING_REST_G = 1.0
SWING_PEAK_G = 2.0
SWING_WIDTH_S = 0.15
OUTAGE_S = 300.0
# The proxy ends the cut by itself this long after stowaway should have, so a crash never leaves it cut.
OUTAGE_DEADLINE_SLACK_S = 30.0


class Run:
    """One generator's view of its match and the live settings."""

    def __init__(
        self,
        name: str,
        match: Match,
        settings: SettingsSource,
        clock: Callable[[], float] = time.monotonic,
        tick_s: float = TICK_S,
    ) -> None:
        self.name = name
        self.match = match
        self.settings = settings
        self.clock = clock
        self.tick_s = tick_s

    def current(self) -> Settings:
        return self.settings.get()

    def stop_reason(self) -> str | None:
        settings = self.current()
        if not settings.enabled:
            return STOP_KILL_SWITCH
        if settings.challenge != self.name:
            return STOP_CHALLENGE_CHANGE
        if self.match.ended.is_set():
            return STOP_MATCH_END
        return None

    async def tick(self) -> None:
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self.match.ended.wait(), self.tick_s)


def match_attributes(run: Run, settings: Settings) -> dict:
    return {
        SYNTHETIC_ATTR: True,
        "game.id": run.match.game_id,
        ATTR_CHALLENGE_NAME: run.name,
        "stowaway.mode": settings.mode,
        "stowaway.intensity": settings.intensity,
    }


class SpanRounds:
    """Padding of the match trace up to the span target (UC-103 BR-002)."""

    name = "span-rounds"

    def __init__(
        self,
        tracer: trace.Tracer | None = None,
        counts: DeliveredSpans = DELIVERED,
        flush: Callable[[], object] = flush_spans,
        on_count: Callable[[str, int], None] = stowaway_metrics.set_trace_spans_delivered,
    ) -> None:
        self._tracer = tracer or trace.get_tracer("stowaway")
        self._counts = counts
        self._flush = flush
        self._on_count = on_count

    async def run(self, run: Run) -> str:
        trace_id = trace.get_current_span(run.match.context).get_span_context().trace_id
        self._counts.watch(trace_id)
        reason = await self._pad(run)
        await self._record_count(run, trace_id)
        return reason

    async def _record_count(self, run: Run, trace_id: int) -> None:
        """FR-246, UC-103 BR-003: stowaway's delivered count of the match trace, after a flush."""
        if not self._counts.is_watching(trace_id):
            return
        try:
            await asyncio.to_thread(self._flush)
        except Exception as e:
            logger.warning("stowaway: span flush before the delivered count failed: %s", e)
        delivered = self._counts.take(trace_id)
        if delivered is None:
            return
        record_span_count(self._tracer, run.match.context, run.match.game_id, delivered, {SYNTHETIC_ATTR: True})
        self._on_count(run.match.game_id, delivered)
        logger.info("stowaway: game %s, %d padding spans delivered", run.match.game_id, delivered)

    async def _pad(self, run: Run) -> str:
        settings = run.current()
        target = settings.span_target
        attributes = match_attributes(run, settings)
        attributes["stowaway.span_target"] = target
        padding = self._tracer.start_span(
            SPAN_PADDING, context=run.match.context, kind=SpanKind.CONSUMER, attributes=attributes
        )
        parent = trace.set_span_in_context(padding)
        emitted = 0
        backlog = 0.0
        last = run.clock()
        reason = STOP_TARGET
        try:
            while emitted < target:
                stop = run.stop_reason()
                if stop is not None:
                    reason = stop
                    break
                now = run.clock()
                rate = padding_rate(run.current().intensity, target)
                backlog = min(backlog + (now - last) * rate, rate * PADDING_MAX_BACKLOG_S)
                last = now
                batch = min(int(backlog), target - emitted)
                backlog -= batch
                for _ in range(batch):
                    self._tracer.start_span(
                        SPAN_PADDING_CHILD,
                        context=parent,
                        attributes={SYNTHETIC_ATTR: True, "stowaway.padding.index": emitted},
                    ).end()
                    emitted += 1
                if emitted < target:
                    await run.tick()
        finally:
            padding.set_attribute("stowaway.spans_emitted", emitted)
            padding.set_attribute("stowaway.stop_reason", reason)
            padding.end()
        return reason


def padding_rate(intensity: float, target: int) -> float:
    """Spans per second: the intensity's rate, raised so the target is reached within the window."""
    return max(PADDING_SPANS_PER_S * intensity, target / PADDING_WINDOW_S)


def swing_value(t: float, slot: int) -> float:
    """A 1 g rest with a swing to about 3 g every 3 s; players are offset so they never swing together."""
    phase = (t + slot * 0.37) % SWING_PERIOD_S - SWING_PERIOD_S / 2
    return SWING_REST_G + SWING_PEAK_G * math.exp(-((phase / SWING_WIDTH_S) ** 2))


class SwingGauge:
    """One observable gauge per process; it reports only while a match feeds it."""

    def __init__(self, meter: metrics.Meter | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._game_id: str | None = None
        self._players = 0
        (meter or metrics.get_meter("stowaway")).create_observable_gauge(
            METRIC_SWING,
            callbacks=[self._observe],
            unit="{g}",
            description="Synthetic per-player acceleration magnitude of the swing-density load (UC-106 BR-006)",
        )

    def show(self, game_id: str, players: int) -> None:
        with self._lock:
            self._game_id, self._players = game_id, players

    def clear(self) -> None:
        with self._lock:
            self._game_id, self._players = None, 0

    def _observe(self, _options):
        with self._lock:
            game_id, players = self._game_id, self._players
        if game_id is None:
            return []
        now = self._clock()
        return [
            metrics.Observation(swing_value(now, slot), {"serial": f"stowaway-{slot + 1}", "game_id": game_id})
            for slot in range(players)
        ]


def swing_players(intensity: float) -> int:
    return max(1, round(SWING_PLAYERS * intensity))


class SwingDensity:
    """Synthetic motion at the density of UC-102 BR-001, as load of its own."""

    name = "swing-density"

    def __init__(self, gauge: SwingGauge, tracer: trace.Tracer | None = None) -> None:
        self._gauge = gauge
        self._tracer = tracer or trace.get_tracer("stowaway")

    async def run(self, run: Run) -> str:
        settings = run.current()
        attributes = match_attributes(run, settings)
        attributes["stowaway.swing.players"] = swing_players(settings.intensity)
        span = self._tracer.start_span(
            SPAN_SWING, context=run.match.context, kind=SpanKind.CONSUMER, attributes=attributes
        )
        reason = STOP_MATCH_END
        try:
            while True:
                stop = run.stop_reason()
                if stop is not None:
                    reason = stop
                    break
                self._gauge.show(run.match.game_id, swing_players(run.current().intensity))
                await run.tick()
        finally:
            self._gauge.clear()
            span.set_attribute("stowaway.stop_reason", reason)
            span.end()
        return reason


class HostileWifi:
    """Cuts the link to the gateway for the outage and gives it back (UC-106 BR-009)."""

    name = "hostile-wifi"

    def __init__(
        self,
        control: UplinkControl | None,
        tracer: trace.Tracer | None = None,
        outage_s: float = OUTAGE_S,
    ) -> None:
        self._control = control
        self._tracer = tracer or trace.get_tracer("stowaway")
        self._outage_s = outage_s
        self._unconfigured = NotImplementedChallenge(
            self.name, "the uplink control is not configured (STOWAWAY_UPLINK_CONTROL)"
        )
        # One instance serves both match trackers; the first match owns the link.
        self._owner: str | None = None

    async def run(self, run: Run) -> str:
        if self._control is None:
            return await self._unconfigured.run(run)
        if self._owner is not None:
            logger.info("stowaway: game %s holds the uplink cut; game %s gets none", self._owner, run.match.game_id)
            return await _wait_for_stop(run)
        self._owner = run.match.game_id
        try:
            return await self._cut(run)
        finally:
            self._owner = None

    async def _cut(self, run: Run) -> str:
        attributes = match_attributes(run, run.current())
        attributes["stowaway.outage_s"] = round(self._outage_s)
        span = self._tracer.start_span(
            SPAN_OUTAGE, context=run.match.context, kind=SpanKind.CONSUMER, attributes=attributes
        )
        reason = STOP_UPLINK_UNAVAILABLE
        try:
            deadline = await asyncio.to_thread(
                self._control.cut, min(self._outage_s + OUTAGE_DEADLINE_SLACK_S, MAX_CUT_S)
            )
            if deadline is None:
                logger.warning("stowaway: the uplink proxy did not cut; game %s keeps its link", run.match.game_id)
                return reason
            span.add_event(EVENT_CUT, {"stowaway.uplink.deadline_s": deadline})
            reason = await self._hold(run)
            restored = await asyncio.shield(asyncio.to_thread(self._control.restore))
            span.add_event(EVENT_RESTORED)
            span.set_attribute("stowaway.uplink.restore_ok", restored)
            return reason
        finally:
            span.set_attribute("stowaway.stop_reason", reason)
            span.end()

    async def _hold(self, run: Run) -> str:
        end = run.clock() + self._outage_s
        while run.clock() < end:
            stop = run.stop_reason()
            if stop is not None:
                return stop
            await run.tick()
        return STOP_TARGET


async def _wait_for_stop(run: Run) -> str:
    while True:
        stop = run.stop_reason()
        if stop is not None:
            return stop
        await run.tick()


class NotImplementedChallenge:
    """Selectable, emits nothing (UC-106 A3, A7)."""

    def __init__(self, name: str, why: str = "not implemented") -> None:
        self.name = name
        self._why = why
        self._logged = False

    async def run(self, run: Run) -> str:
        if not self._logged:
            logger.warning("stowaway: challenge %r: %s; it emits nothing", self.name, self._why)
            self._logged = True
        while True:
            stop = run.stop_reason()
            if stop is not None:
                return stop
            await run.tick()


def build_generators(
    tracer: trace.Tracer | None = None,
    meter: metrics.Meter | None = None,
    bomb_exporter: Callable[[], MetricExporter] | None = None,
    uplink: UplinkControl | None = None,
    outage_s: float = OUTAGE_S,
    skew_offset_s: float | None = None,
    skew_rate: float | None = None,
) -> dict:
    # bomb.py and skew.py build on Run and match_attributes of this module.
    from services.stowaway.bomb import CardinalityBomb
    from services.stowaway.skew import DEFAULT_OFFSET_S, DEFAULT_RATE, ClockSkew

    bomb = CardinalityBomb(bomb_exporter, tracer) if bomb_exporter else CardinalityBomb(tracer=tracer)
    generators: dict = {
        SpanRounds.name: SpanRounds(tracer),
        SwingDensity.name: SwingDensity(SwingGauge(meter), tracer),
        CardinalityBomb.name: bomb,
        HostileWifi.name: HostileWifi(uplink, tracer, outage_s),
        ClockSkew.name: ClockSkew(
            tracer,
            DEFAULT_OFFSET_S if skew_offset_s is None else skew_offset_s,
            DEFAULT_RATE if skew_rate is None else skew_rate,
        ),
    }
    return generators
