"""The cardinality-bomb challenge (UC-106 BR-008; telemetry.md §3.5)."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Callable

from opentelemetry import metrics, trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import (
    MetricExporter,
    MetricExportResult,
    MetricsData,
    PeriodicExportingMetricReader,
)
from opentelemetry.sdk.metrics.view import View
from opentelemetry.trace import SpanKind

from services.stowaway.challenges import STOP_MATCH_END, Run, match_attributes
from services.stowaway.config import INTENSITY_CEILING
from services.stowaway.synthetic import SYNTHETIC_ATTR, otlp_metric_exporter, synthetic_resource

logger = logging.getLogger(__name__)

SPAN_BOMB = "stowaway.cardinality_bomb"
METRIC_BOMB = "stowaway_cardinality_bomb"

SERIES_PER_INTENSITY = 2500
MAX_SERIES = round(SERIES_PER_INTENSITY * INTENSITY_CEILING)
CONTROLLERS = 16
RAMP_S = 60.0
EXPORT_S = 10.0
SHUTDOWN_TIMEOUT_MS = 15_000
# The SDK's own default (2000 series per metric since 1.45.2) would fold the rest into one overflow point.
CARDINALITY_LIMIT = MAX_SERIES + 1


def series_target(intensity: float) -> int:
    return min(max(round(SERIES_PER_INTENSITY * intensity), 0), MAX_SERIES)


def series_due(elapsed_s: float, target: int) -> int:
    """Series added evenly over the ramp, then all of them."""
    return min(target, int(target * max(elapsed_s, 0.0) / RAMP_S))


def series_attributes(game_id: str, index: int) -> dict:
    return {
        SYNTHETIC_ATTR: True,
        "game_id": game_id,
        "serial": f"stowaway-bomb-{index % CONTROLLERS + 1}",
        "swing_id": str(index // CONTROLLERS),
    }


def bomb_views() -> list[View]:
    try:
        return [View(instrument_name=METRIC_BOMB, aggregation_cardinality_limit=CARDINALITY_LIMIT)]
    except TypeError:
        # An SDK without cardinality limits keeps every series anyway.
        return []


def swing_peak(index: int) -> float:
    return 1.0 + 2.0 * ((index * 0.6180339887) % 1.0)


class CountingMetricExporter(MetricExporter):
    """Counts the distinct bomb series of exports the receiver (the case's collector) accepted."""

    def __init__(self, exporter: MetricExporter) -> None:
        super().__init__()
        self._exporter = exporter
        self._lock = threading.Lock()
        self._exported: set[frozenset] = set()

    @property
    def exported(self) -> int:
        with self._lock:
            return len(self._exported)

    def export(self, metrics_data: MetricsData, timeout_millis: float = 10_000, **kwargs) -> MetricExportResult:
        result = self._exporter.export(metrics_data, timeout_millis=timeout_millis, **kwargs)
        if result is MetricExportResult.SUCCESS:
            keys = [
                frozenset(point.attributes.items())
                for resource in metrics_data.resource_metrics
                for scope in resource.scope_metrics
                for metric in scope.metrics
                if metric.name == METRIC_BOMB
                for point in metric.data.data_points
                if "serial" in point.attributes
            ]
            with self._lock:
                self._exported.update(keys)
        return result

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return self._exporter.force_flush(timeout_millis=timeout_millis)

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        self._exporter.shutdown(timeout_millis=timeout_millis, **kwargs)


class BombGauge:
    """The match's series; reports nothing once stopped."""

    def __init__(self, meter: metrics.Meter, game_id: str) -> None:
        self._game_id = game_id
        self._lock = threading.Lock()
        self._series = 0
        self._stopped = False
        meter.create_observable_gauge(
            METRIC_BOMB,
            callbacks=[self._observe],
            unit="{g}",
            description="Synthetic per-swing, per-controller series of the cardinality bomb (UC-106 BR-008)",
        )

    def grow(self, series: int) -> None:
        with self._lock:
            self._series = max(self._series, series)

    def stop(self) -> None:
        with self._lock:
            self._stopped = True

    def _observe(self, _options):
        with self._lock:
            series = 0 if self._stopped else self._series
        return [metrics.Observation(swing_peak(i), series_attributes(self._game_id, i)) for i in range(series)]


class BombExport:
    """One match's meter provider: its memory goes with the match."""

    def __init__(self, exporter: MetricExporter, export_s: float = EXPORT_S) -> None:
        self.counter = CountingMetricExporter(exporter)
        self.provider = MeterProvider(
            resource=synthetic_resource(),
            views=bomb_views(),
            metric_readers=[PeriodicExportingMetricReader(self.counter, export_interval_millis=export_s * 1000)],
            shutdown_on_exit=False,
        )

    def close(self) -> None:
        self.provider.shutdown(timeout_millis=SHUTDOWN_TIMEOUT_MS)


class CardinalityBomb:
    name = "cardinality-bomb"

    def __init__(
        self,
        exporter: Callable[[], MetricExporter] = otlp_metric_exporter,
        tracer: trace.Tracer | None = None,
        export_s: float = EXPORT_S,
    ) -> None:
        self._exporter = exporter
        self._tracer = tracer or trace.get_tracer("stowaway")
        self._export_s = export_s

    async def run(self, run: Run) -> str:
        settings = run.current()
        target = series_target(settings.intensity)
        attributes = match_attributes(run, settings)
        attributes["stowaway.bomb.series_target"] = target
        span = self._tracer.start_span(
            SPAN_BOMB, context=run.match.context, kind=SpanKind.CONSUMER, attributes=attributes
        )
        export = BombExport(self._exporter(), self._export_s)
        gauge = BombGauge(export.provider.get_meter("stowaway"), run.match.game_id)
        start = run.clock()
        reason = STOP_MATCH_END
        try:
            while (stop := run.stop_reason()) is None:
                gauge.grow(series_due(run.clock() - start, target))
                await run.tick()
            reason = stop
        finally:
            gauge.stop()
            try:
                await asyncio.to_thread(export.close)
            except Exception as e:
                logger.warning("stowaway: cardinality bomb export shutdown failed: %s", e)
            exported = export.counter.exported
            span.set_attribute("stowaway.bomb.series_exported", exported)
            span.set_attribute("stowaway.stop_reason", reason)
            span.end()
            logger.info(
                "stowaway: game %s, cardinality bomb: %d of %d series accepted by the case's collector",
                run.match.game_id,
                exported,
                target,
            )
        return reason
