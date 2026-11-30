"""UC-106 BR-008: the cardinality bomb, its series count and its own meter provider."""

import asyncio
import time

import pytest
from opentelemetry.sdk.metrics.export import MetricExporter, MetricExportResult
from opentelemetry.trace import SpanKind

from services.stowaway import bomb
from services.stowaway.bomb import (
    METRIC_BOMB,
    SPAN_BOMB,
    BombGauge,
    CardinalityBomb,
    CountingMetricExporter,
    bomb_views,
    series_attributes,
    series_due,
    series_target,
)
from services.stowaway.challenges import STOP_CHALLENGE_CHANGE, STOP_KILL_SWITCH, STOP_MATCH_END, Run
from services.stowaway.config import SettingsSource
from services.stowaway.match import match_from_event
from services.stowaway.tests.fakes import FlagState, event

SYNTH = "orangecase.synthetic"

pytestmark = pytest.mark.uc("UC-106", br=["BR-006", "BR-008"])


class RecordingExporter(MetricExporter):
    def __init__(self, result: MetricExportResult = MetricExportResult.SUCCESS) -> None:
        super().__init__()
        self.result = result
        self.exports: list = []
        self.shut_down = False

    def export(self, metrics_data, timeout_millis: float = 10_000, **kwargs) -> MetricExportResult:
        self.exports.append(metrics_data)
        return self.result

    def force_flush(self, timeout_millis: float = 10_000) -> bool:
        return True

    def shutdown(self, timeout_millis: float = 30_000, **kwargs) -> None:
        self.shut_down = True

    def points(self) -> list:
        return [
            (resource.resource, point)
            for data in self.exports
            for resource in data.resource_metrics
            for scope in resource.scope_metrics
            for metric in scope.metrics
            if metric.name == METRIC_BOMB
            for point in metric.data.data_points
        ]


@pytest.fixture(autouse=True)
def short_ramp(monkeypatch):
    monkeypatch.setattr(bomb, "RAMP_S", 0.1)


def _match(spans):
    parent = spans.tracer.start_span("game.phase.gameplay")
    match = match_from_event(event("game_started", parent_span=parent))
    assert match is not None
    return parent, match


def _start(spans, flags, exporter, export_s=0.02):
    parent, match = _match(spans)
    run = Run("cardinality-bomb", match, SettingsSource(read=flags, max_age=0.0), tick_s=0.01)
    task = asyncio.create_task(CardinalityBomb(lambda: exporter, spans.tracer, export_s).run(run))
    return parent, match, task


def _bomb_span(spans):
    (span,) = [s for s in spans.get_finished_spans() if s.name == SPAN_BOMB]
    return span


def test_the_series_target_scales_with_intensity_up_to_the_ceiling():
    assert series_target(1.0) == 2500
    assert series_target(0.25) == 625
    assert series_target(4.0) == 10_000
    assert series_target(9.0) == 10_000
    assert series_target(0.0) == 0


def test_series_are_added_evenly_over_the_ramp():
    assert series_due(0.0, 100) == 0
    assert series_due(bomb.RAMP_S / 2, 100) == 50
    assert series_due(bomb.RAMP_S * 3, 100) == 100


def test_every_series_is_one_swing_of_one_controller_and_marked():
    attrs = [series_attributes("g1", i) for i in range(64)]
    assert len({(a["serial"], a["swing_id"]) for a in attrs}) == 64
    assert {a["serial"] for a in attrs} == {f"stowaway-bomb-{i}" for i in range(1, 17)}
    assert {a["swing_id"] for a in attrs} == {"0", "1", "2", "3"}
    assert all(a[SYNTH] is True and a["game_id"] == "g1" for a in attrs)


@pytest.mark.uc("UC-106", flow="main", steps=[4, 5], br=["BR-001", "BR-008"])
async def test_the_bomb_sends_its_series_and_reports_the_count(spans):
    exporter = RecordingExporter()
    flags = FlagState(enabled=True, challenge="cardinality-bomb", intensity=0.01)
    parent, match, task = _start(spans, flags, exporter)
    await asyncio.sleep(0.4)
    match.ended.set()
    assert await asyncio.wait_for(task, 5.0) == STOP_MATCH_END

    points = exporter.points()
    keys = {(p.attributes["serial"], p.attributes["swing_id"]) for _, p in points}
    assert len(keys) == 25
    assert all(p.attributes[SYNTH] is True and p.attributes["game_id"] == "g1" for _, p in points)
    assert all(resource.attributes[SYNTH] is True for resource, _ in points)
    assert exporter.shut_down

    span = _bomb_span(spans)
    assert span.kind == SpanKind.CONSUMER
    assert span.parent.span_id == parent.get_span_context().span_id
    assert span.attributes[SYNTH] is True
    assert span.attributes["orangecase.challenge.name"] == "cardinality-bomb"
    assert span.attributes["stowaway.bomb.series_target"] == 25
    assert span.attributes["stowaway.bomb.series_exported"] == 25
    assert span.attributes["stowaway.stop_reason"] == STOP_MATCH_END


@pytest.mark.uc("UC-106", flow="main", steps=[4, 5], br=["BR-008"], cond=["Post-S-2"])
async def test_more_series_than_the_sdk_default_limit_all_reach_the_exporter(spans):
    """Above 2000 series (the SDK's default limit since 1.45.2) none folds into an overflow point."""
    exporter = RecordingExporter()
    flags = FlagState(enabled=True, challenge="cardinality-bomb", intensity=1.0)
    _, match, task = _start(spans, flags, exporter, export_s=0.05)
    await asyncio.sleep(0.5)
    match.ended.set()
    await asyncio.wait_for(task, 10.0)

    points = [p for _, p in exporter.points()]
    assert not [p for p in points if "otel.metric.overflow" in p.attributes]
    keys = {(p.attributes["serial"], p.attributes["swing_id"]) for p in points}
    assert len(keys) == 2500
    assert _bomb_span(spans).attributes["stowaway.bomb.series_exported"] == 2500


def test_the_view_lifts_the_limit_above_the_bomb_where_the_sdk_has_one():
    views = bomb_views()
    if views:
        (view,) = views
        assert view._aggregation_cardinality_limit == bomb.MAX_SERIES + 1
        assert view._instrument_name == METRIC_BOMB


@pytest.mark.uc("UC-106", flow="A1", br=["BR-003", "BR-008"])
async def test_the_kill_switch_stops_the_series_within_one_second(spans):
    exporter = RecordingExporter()
    flags = FlagState(enabled=True, challenge="cardinality-bomb", intensity=0.01)
    _, _, task = _start(spans, flags, exporter)
    await asyncio.sleep(0.2)
    flags.set(enabled=False)
    off_at = time.monotonic()
    assert await asyncio.wait_for(task, 5.0) == STOP_KILL_SWITCH
    assert time.monotonic() - off_at < 1.0
    assert _bomb_span(spans).attributes["stowaway.stop_reason"] == STOP_KILL_SWITCH


@pytest.mark.uc("UC-106", flow="A5", br=["BR-008"])
async def test_a_challenge_change_stops_the_bomb(spans):
    flags = FlagState(enabled=True, challenge="cardinality-bomb", intensity=0.01)
    _, _, task = _start(spans, flags, RecordingExporter())
    await asyncio.sleep(0.05)
    flags.set(challenge="span-rounds")
    assert await asyncio.wait_for(task, 5.0) == STOP_CHALLENGE_CHANGE


async def test_series_of_a_failed_export_are_not_counted(spans):
    exporter = RecordingExporter(MetricExportResult.FAILURE)
    flags = FlagState(enabled=True, challenge="cardinality-bomb", intensity=0.01)
    _, match, task = _start(spans, flags, exporter)
    await asyncio.sleep(0.3)
    match.ended.set()
    await asyncio.wait_for(task, 5.0)
    assert exporter.points()
    assert _bomb_span(spans).attributes["stowaway.bomb.series_exported"] == 0


def test_a_stopped_gauge_reports_nothing(metric_reader):
    gauge = BombGauge(metric_reader.meter, "g1")
    gauge.grow(5)
    gauge.grow(3)
    assert len(gauge._observe(None)) == 5
    gauge.stop()
    assert gauge._observe(None) == []


def test_the_counter_passes_shutdown_through():
    inner = RecordingExporter()
    counter = CountingMetricExporter(inner)
    assert counter.exported == 0
    counter.shutdown()
    assert inner.shut_down
