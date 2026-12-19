"""The order in which one agent's network faults become alerts (alerts.network_conditions, levels 2 and 3)."""

from datetime import datetime, timezone
from types import SimpleNamespace

from app.alerts import _BandwidthState, _single_link_condition, _wan_condition

NOW = datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc)
SINCE = datetime(2026, 12, 19, 11, 0, tzinfo=timezone.utc)
MONITOR = SimpleNamespace(id="m1", name="HomePi")


def link(name="wired", *, down=False, bw=None, degraded=False, services_bad=False):
    return {
        "link": name,
        "down": down,
        "down_since": SINCE if down else None,
        "bw": bw,
        "bw_bad": bool(bw and bw.bad),
        "degraded": degraded,
        "deg_since": None,
        "degraded_tests": [],
        "services_bad": services_bad,
        "services_failing": 3 if services_bad else 0,
        "services_total": 5,
    }


def slow(reason="Download fell to 12 Mbps."):
    return _BandwidthState(test=None, bad=True, since=SINCE, down_mbps=12.0, up_mbps=None, reason=reason, summary_bit="12 Mbps")


def test_both_links_down_is_one_internet_outage():
    states = {"wired": link(down=True), "wifi": link("wireless", down=True)}
    condition = _wan_condition(None, NOW, MONITOR, states, {})
    assert condition is not None
    assert condition.key == "net-down:m1:wan"
    assert condition.severity == "critical"
    assert "both Wired and Wi-Fi (HomePi)" in condition.title


def test_both_links_slow_is_one_isp_bandwidth_alert():
    states = {"wired": link(bw=slow()), "wifi": link("wireless", bw=slow("Upload fell."))}
    condition = _wan_condition(None, NOW, MONITOR, states, {})
    assert condition is not None
    assert condition.key == "net-bandwidth:m1:wan"
    assert condition.detail.startswith("Download fell to 12 Mbps.")
    assert "(12 Mbps, 12 Mbps)" in condition.detail


def test_one_link_down_is_not_a_whole_connection_alert():
    # With only one link reporting, its outage is a single-link alert (level 3).
    assert _wan_condition(None, NOW, MONITOR, {"wired": link(down=True)}, {}) is None


def test_a_down_link_outranks_its_other_faults():
    state = link(down=True, bw=slow(), services_bad=True)
    condition = _single_link_condition(None, NOW, MONITOR, "wired", state, {})
    assert condition.key == "net-down:m1:wired"
    assert condition.severity == "critical"


def test_slow_outranks_failing_web_services():
    state = link(bw=slow(), services_bad=True)
    condition = _single_link_condition(None, NOW, MONITOR, "wifi", state, {})
    assert condition.key == "net-bandwidth:m1:wifi"
    assert "Wi-Fi" in condition.title and "HomePi" in condition.title


def test_failing_web_services_alone():
    condition = _single_link_condition(None, NOW, MONITOR, "wired", link(services_bad=True), {})
    assert condition.key == "net-services:m1:wired"
    assert condition.detail.startswith("3 of 5 web services are failing from HomePi")


def test_a_healthy_link_raises_nothing():
    assert _single_link_condition(None, NOW, MONITOR, "wired", link(), {}) is None
