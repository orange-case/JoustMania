"""The clock-skew challenge (UC-106 BR-010; telemetry.md §3.5)."""

from __future__ import annotations

import time
from collections.abc import Callable

from opentelemetry import trace
from opentelemetry.trace import SpanKind

from services.stowaway.challenges import STOP_MATCH_END, Run, match_attributes
from services.stowaway.synthetic import SYNTHETIC_ATTR

SPAN_SKEW = "stowaway.clock_skew"
SPAN_SKEW_SWING = "stowaway.clock_skew.swing"
EVENT_PEAK = "swing.peak"

CONTROLLERS_PER_INTENSITY = 4
MAX_CONTROLLERS = 16
SWING_PERIOD_S = 1.0
SWING_LENGTH_S = 0.15
DEFAULT_OFFSET_S = 2.0
DEFAULT_RATE = 0.01
MAX_OFFSET_S = 86_400.0
MAX_RATE = 1.0

_NS = 1_000_000_000


def skew_controllers(intensity: float) -> int:
    return min(MAX_CONTROLLERS, max(1, round(CONTROLLERS_PER_INTENSITY * intensity)))


def clamp(value: float, upper: float) -> float:
    return min(max(value, 0.0), upper)


def applied_skew_ns(controller: int, controllers: int, offset_s: float, rate: float, elapsed_s: float) -> int:
    """Odd controllers run ahead, even ones behind, each by its share k/N of offset + rate × elapsed."""
    sign = 1 if controller % 2 else -1
    return round(sign * controller / controllers * (offset_s + rate * elapsed_s) * _NS)


class ClockSkew:
    name = "clock-skew"

    def __init__(
        self,
        tracer: trace.Tracer | None = None,
        offset_s: float = DEFAULT_OFFSET_S,
        rate: float = DEFAULT_RATE,
        wall_ns: Callable[[], int] = time.time_ns,
    ) -> None:
        self._tracer = tracer or trace.get_tracer("stowaway")
        self._offset_s = clamp(offset_s, MAX_OFFSET_S)
        self._rate = clamp(rate, MAX_RATE)
        self._wall_ns = wall_ns

    async def run(self, run: Run) -> str:
        settings = run.current()
        controllers = skew_controllers(settings.intensity)
        attributes = match_attributes(run, settings)
        attributes["stowaway.skew.controllers"] = controllers
        attributes["stowaway.skew.offset_s"] = self._offset_s
        attributes["stowaway.skew.rate"] = self._rate
        start = self._wall_ns()
        span = self._tracer.start_span(
            SPAN_SKEW, context=run.match.context, kind=SpanKind.CONSUMER, attributes=attributes, start_time=start
        )
        parent = trace.set_span_in_context(span)
        swings = 0
        reason = STOP_MATCH_END
        try:
            while (stop := run.stop_reason()) is None:
                now = self._wall_ns()
                # A swing is sent once it ended in true time, so the parent's window holds it.
                while start + round((swings * SWING_PERIOD_S + SWING_LENGTH_S) * _NS) <= now:
                    self._swing(parent, start, swings, controllers)
                    swings += 1
                await run.tick()
            reason = stop
        finally:
            span.set_attribute("stowaway.skew.swings_emitted", swings * controllers)
            span.set_attribute("stowaway.stop_reason", reason)
            span.end(end_time=max(self._wall_ns(), start))
        return reason

    def _swing(self, parent, start: int, seq: int, controllers: int) -> None:
        elapsed_s = seq * SWING_PERIOD_S
        true_start = start + round(elapsed_s * _NS)
        length = round(SWING_LENGTH_S * _NS)
        for k in range(1, controllers + 1):
            skew = applied_skew_ns(k, controllers, self._offset_s, self._rate, elapsed_s)
            swing = self._tracer.start_span(
                SPAN_SKEW_SWING,
                context=parent,
                attributes={
                    SYNTHETIC_ATTR: True,
                    "stowaway.skew.serial": f"stowaway-skew-{k}",
                    "stowaway.skew.seq": seq,
                    "stowaway.skew.applied_ns": skew,
                },
                start_time=true_start + skew,
            )
            swing.add_event(EVENT_PEAK, timestamp=true_start + length // 2 + skew)
            swing.end(end_time=true_start + length + skew)
