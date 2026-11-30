"""The cardinality bomb never reaches VictoriaMetrics; the gateway gets it (UC-106 BR-008, NFR-063).

Static checks over services/otel-collector/config.yaml and its merge with the gateway overlay.
"""

from __future__ import annotations

import infra_config as ic
import pytest
from test_collector_gateway_overlay import GATEWAY_PIPELINES, OVERLAY_FILE, _merge

BOMB_FILTER = "filter/cardinality_bomb"
BOMB_METRIC = "stowaway_cardinality_bomb"
BOMB_SOURCE = ic.REPO_ROOT / "services" / "stowaway" / "bomb.py"

pytestmark = pytest.mark.uc("UC-106", br=["BR-008"])


@pytest.fixture(scope="module")
def collector():
    return ic.load_yaml(ic.COLLECTOR_FILE)


@pytest.fixture(scope="module")
def merged(collector):
    return _merge(collector, ic.load_yaml(OVERLAY_FILE))


def test_the_filter_drops_exactly_the_bomb_metric(collector):
    spec = collector["processors"][BOMB_FILTER]
    assert spec["metric_conditions"] == [f'metric.name == "{BOMB_METRIC}"']
    assert set(spec) == {"error_mode", "metric_conditions"}


def test_the_filter_does_not_depend_on_the_in_case_switch(collector):
    """Unlike filter/synthetic_in_case: ORANGECASE_SYNTHETIC_IN_CASE=true never lets it through."""
    for condition in collector["processors"][BOMB_FILTER]["metric_conditions"]:
        assert "ORANGECASE_SYNTHETIC_IN_CASE" not in condition


def test_the_metric_name_is_stowaways():
    assert f'"{BOMB_METRIC}"' in BOMB_SOURCE.read_text(encoding="utf-8")


def test_every_otlp_pipeline_to_victoriametrics_drops_the_bomb(collector):
    to_vm = {
        name: spec
        for name, spec in collector["service"]["pipelines"].items()
        if "otlp" in spec["receivers"]
        and "prometheus_remote_write" in spec["exporters"]
    }
    assert set(to_vm) == {"metrics"}
    processors = to_vm["metrics"]["processors"]
    assert processors[0] == "memory_limiter"
    assert processors.index(BOMB_FILTER) < processors.index("batch/fast")


@pytest.mark.uc("UC-106", br=["BR-008"], cond=["Post-S-2"])
def test_only_the_victoriametrics_pipeline_runs_the_filter(merged):
    """The gateway always gets the bomb; the agent's twin drops it as synthetic anyway."""
    users = {
        name
        for name, spec in merged["service"]["pipelines"].items()
        if BOMB_FILTER in spec["processors"]
    }
    assert users == {"metrics"}
    pipelines = merged["service"]["pipelines"]
    assert "metrics/gateway" in GATEWAY_PIPELINES
    assert BOMB_FILTER not in pipelines["metrics/gateway"]["processors"]
    assert "filter/synthetic" in pipelines["metrics/agent"]["processors"]
