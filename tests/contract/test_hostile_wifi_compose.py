"""The hostile Wi-Fi challenge deploys opt-in and cuts only the gateway copy (#2578, UC-106 BR-009, FR-287).

Static checks: the `uplink` proxy starts only under its profile, which only the hostile Wi-Fi
overlay switches on, runs capped and expendable on the stowaway core, publishes no port, and only
the collector's gateway exporter goes through it.
"""

from __future__ import annotations

import infra_config as ic
import pytest
import yaml
from test_collector_gateway_overlay import EXPORTER, OVERLAY_FILE, _merge

OVERLAY = ic.REPO_ROOT / "docker-compose.hostile-wifi.yml"
PROXY = "http://uplink:3128"
CONTROL = "http://uplink:3129"

pytestmark = pytest.mark.uc("UC-106", br=["BR-009"])


class _ComposeLoader(yaml.SafeLoader):
    """Reads compose's !reset / !override tags as the tagged value, keeping the tag."""


def _tagged(loader, suffix, node):
    value = (
        loader.construct_sequence(node)
        if isinstance(node, yaml.SequenceNode)
        else loader.construct_scalar(node)
    )
    return {f"!{suffix}": value}


_ComposeLoader.add_multi_constructor("!", _tagged)


def _env(entries: list[str]) -> dict[str, str]:
    return dict(entry.split("=", 1) for entry in entries)


@pytest.fixture(scope="module")
def base() -> dict:
    return ic.load_yaml(ic.REPO_ROOT / "docker-compose.yml")["services"]


@pytest.fixture(scope="module")
def overlay() -> dict:
    return yaml.load(OVERLAY.read_text(encoding="utf-8"), Loader=_ComposeLoader)[
        "services"
    ]


@pytest.mark.uc("UC-106", br=["BR-004", "BR-009"], cond=["Post-F-1"])
def test_uplink_is_profile_gated_capped_and_expendable(base):
    svc = base["uplink"]
    assert svc["profiles"] == ["hostile-wifi"]
    assert svc["image"] == base["stowaway"]["image"]
    assert svc["command"] == ["uplink-proxy"]
    assert svc["cpuset"] == "${STOWAWAY_CPUSET:-3}"
    limits = svc["deploy"]["resources"]["limits"]
    assert limits["memory"] == "64m"
    assert float(limits["cpus"]) <= 0.25
    assert svc["oom_score_adj"] == 500
    assert "ports" not in svc, "the control API must not reach the venue network"
    assert _env(svc["environment"]) == {
        "ORANGECASE_GATEWAY_HOST": "${ORANGECASE_GATEWAY_HOST:-}"
    }
    assert not [n for n, s in base.items() if "uplink" in (s.get("depends_on") or {})]


def test_the_overlay_switches_on_the_proxy_and_points_only_the_gateway_at_it(overlay):
    assert set(overlay) == {"uplink", "otel-collector", "stowaway"}
    assert overlay["uplink"] == {"profiles": {"!reset": []}}
    collector = overlay["otel-collector"]
    assert _env(collector["environment"]) == {"ORANGECASE_UPLINK_PROXY": PROXY}
    assert collector["depends_on"] == {"uplink": {"condition": "service_started"}}
    assert _env(overlay["stowaway"]["environment"]) == {
        "STOWAWAY_UPLINK_CONTROL": CONTROL
    }


def test_only_the_gateway_exporter_reads_the_proxy_variable():
    """The in-case exporters (Jaeger, VictoriaMetrics, the agent) never go through the proxy."""
    base_cfg = ic.load_yaml(ic.COLLECTOR_FILE)
    merged = _merge(base_cfg, ic.load_yaml(OVERLAY_FILE))
    users = [
        name for name, cfg in merged["exporters"].items() if "proxy_url" in (cfg or {})
    ]
    assert users == [EXPORTER]
    assert "ORANGECASE_UPLINK_PROXY" not in ic.COLLECTOR_FILE.read_text(
        encoding="utf-8"
    )
