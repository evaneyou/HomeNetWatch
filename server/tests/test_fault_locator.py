"""Network alerts name where a slowdown is, and quote the checks that were over the limit."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app import alerts
from app.internet_tests import ensure_internet_tests
from app.models import MonitorStatus, Network, ResultStatus, Test, TestKind, TestResult
from tests.test_ingest import _make_monitor

NOW = datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc)
SINCE = NOW - timedelta(minutes=10)


@pytest.fixture(autouse=True)
def _no_lookups(monkeypatch):
    monkeypatch.setattr(alerts, "TRACE_ENRICH", None)


def _setup(db, name: str):
    monitor, _token = _make_monitor(db, name)
    monitor.status = MonitorStatus.online
    monitor.last_seen_at = NOW
    monitor.isp = "Comcast Cable Communications"
    ensure_internet_tests(db, monitor)
    db.commit()
    tests = db.execute(
        select(Test, Network).join(Network, Test.network_id == Network.id).where(Test.monitor_id == monitor.id)
    ).all()
    by = {(network.slug, test.slug): test for test, network in tests}
    for test, _network in tests:
        test.stable_status = ResultStatus.ok
        test.state_since = NOW - timedelta(hours=3)
    db.commit()
    return monitor, by


def _result(db, test: Test, at: datetime, status: ResultStatus, reason: str, metrics: dict) -> None:
    db.add(
        TestResult(
            external_id=f"{test.id.hex[:10]}-{int(at.timestamp())}",
            test_id=test.id,
            started_at=at,
            finished_at=at + timedelta(seconds=5),
            status=status,
            status_reason=reason,
            metrics=metrics,
        )
    )


def _degrade(db, test: Test) -> None:
    test.stable_status = ResultStatus.degraded
    test.state_since = SINCE
    _result(db, test, SINCE + timedelta(minutes=1), ResultStatus.degraded,
            "Round-trip 310 ms is slower than 169 ms (recent normal 84.4 ms, tolerance 100%).", {"rtt_ms": 310.0})
    _result(db, test, SINCE + timedelta(minutes=2), ResultStatus.degraded,
            "Round-trip 240 ms is slower than 169 ms (recent normal 84.4 ms, tolerance 100%).", {"rtt_ms": 240.0})
    # The latest check is normal again: it must not be quoted as the reason.
    _result(db, test, NOW - timedelta(seconds=30), ResultStatus.ok,
            "Round-trip 87.0 ms, within 100% of the recent normal of 84.4 ms.", {"rtt_ms": 87.0})


def _hops(router: float, isp: float, far: float, end: float) -> dict:
    return {
        "hops": [
            {"hop": 1, "host": "192.168.1.1", "avg_ms": router, "loss_pct": 0},
            {"hop": 2, "host": "96.120.1.1", "avg_ms": isp, "loss_pct": 0},
            {"hop": 3, "host": "68.86.2.2", "avg_ms": isp + 2, "loss_pct": 0},
            {"hop": 4, "host": "4.69.3.3", "avg_ms": far, "loss_pct": 0},
            {"hop": 5, "host": "129.213.4.4", "avg_ms": end, "loss_pct": 0},
        ]
    }


def _traces(db, test: Test, current: dict) -> None:
    for i in range(6):
        at = NOW - timedelta(hours=6 - i)
        _result(db, test, at, ResultStatus.ok, "", _hops(2, 12, 30, 40))
    _result(db, test, NOW - timedelta(minutes=3), ResultStatus.ok, "", current)


def _condition(db, monitor, link: str):
    found = [c for c in alerts.network_conditions(db, NOW, set()) if c.key == f"net-degraded:{monitor.id}:{link}"]
    assert len(found) == 1
    return found[0]


def test_wifi_only_slowdown_blames_wifi_not_isp_and_quotes_the_bad_check(db):
    monitor, by = _setup(db, "Wifi Only Pi")
    _degrade(db, by[("wifi", "icmp-path")])
    db.commit()

    alert = _condition(db, monitor, "wifi")
    assert alert.title == "Wi-Fi problem on Wifi Only Pi: the wired link is normal"
    assert "ISP /" not in alert.title
    assert "not Comcast Cable Communications" in alert.detail
    assert "2 of the last 3 checks" in alert.detail
    assert "Round-trip 310 ms is slower than 169 ms" in alert.detail
    assert "87.0 ms" not in alert.detail


def test_wired_only_slowdown_blames_the_ethernet_connection(db):
    monitor, by = _setup(db, "Wired Only Pi")
    _degrade(db, by[("wired", "http-path")])
    db.commit()

    alert = _condition(db, monitor, "wired")
    assert alert.title.startswith("Wired connection problem on Wired Only Pi")
    assert "Ethernet connection" in alert.detail


def test_both_links_slow_from_the_router_is_a_home_network_problem(db):
    monitor, by = _setup(db, "Router Pi")
    _degrade(db, by[("wired", "icmp-path")])
    _degrade(db, by[("wifi", "icmp-path")])
    _traces(db, by[("wired", "mtr-path")], _hops(60, 75, 95, 105))
    db.commit()

    alert = _condition(db, monitor, "wan")
    assert alert.title == "Home network problem on Router Pi: delay starts at the router"
    assert "hop 1" in alert.detail


def test_both_links_slow_from_an_isp_hop_names_the_isp(db):
    monitor, by = _setup(db, "Isp Pi")
    _degrade(db, by[("wired", "icmp-path")])
    _degrade(db, by[("wifi", "icmp-path")])
    _traces(db, by[("wired", "mtr-path")], _hops(2, 80, 100, 110))
    db.commit()

    alert = _condition(db, monitor, "wan")
    assert alert.title == "Comcast Cable Communications problem: Isp Pi is slow on both links"
    assert "hop 2" in alert.detail
    assert "hops in your home are normal" in alert.detail


def test_a_single_slow_router_hop_that_does_not_carry_on_is_ignored(db):
    monitor, by = _setup(db, "Noisy Hop Pi")
    _degrade(db, by[("wired", "icmp-path")])
    _degrade(db, by[("wifi", "icmp-path")])
    current = _hops(2, 12, 30, 40)
    current["hops"][1]["avg_ms"] = 200  # answers traceroute slowly, the path behind it is normal
    _traces(db, by[("wired", "mtr-path")], current)
    db.commit()

    alert = _condition(db, monitor, "wan")
    assert "Comcast Cable Communications problem" not in alert.title


def test_server_route_only_when_web_services_are_normal(db):
    monitor, by = _setup(db, "Route Pi")
    _degrade(db, by[("wired", "icmp-path")])
    _degrade(db, by[("wifi", "icmp-path")])
    _traces(db, by[("wired", "mtr-path")], _hops(2, 12, 30, 40))
    db.commit()

    alert = _condition(db, monitor, "wan")
    assert alert.title.startswith("Only the route to the HomeNetWatch server is slow")
    assert "found no slower hop" in alert.detail


def test_unknown_when_nothing_pins_it_down(db):
    monitor, by = _setup(db, "Unknown Pi")
    _degrade(db, by[("wired", "icmp-path")])
    _degrade(db, by[("wifi", "icmp-path")])
    for (network, slug), test in by.items():
        if slug.startswith("http-") and slug != "http-path":
            test.stable_status = ResultStatus.degraded
    db.commit()

    alert = _condition(db, monitor, "wan")
    assert alert.title == "Unknown Pi is slow to the server on both links: location not pinned down"
    assert "No trace has run since it began" in alert.detail
