"""One device going offline is not the home network going down: alerts, dashboard summary and log."""

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app import alerts
from app.models import Network, NetworkKind, ResultStatus, SystemLog, Test, TestKind, TestResult
from app.services import home_correlation
from tests.conftest import login
from tests.test_ingest import _make_monitor
from tests.test_telegram import Outbox, _clean, _configure  # noqa: F401 - _clean is an autouse fixture

MIN = timedelta(minutes=1)


@pytest.fixture
def pair(db):
    """A Pi and a Shield in the same home, both reporting."""
    now = datetime.now(timezone.utc)
    pi, _ = _make_monitor(db, f"Pi {uuid.uuid4().hex[:6]}")
    shield, _ = _make_monitor(db, f"Shield {uuid.uuid4().hex[:6]}")
    shield.platform = "android"
    pi.last_seen_at = shield.last_seen_at = now
    db.commit()
    return pi, shield, now


def _conditions(db, now, *monitors) -> dict:
    ids = {str(m.id) for m in monitors}
    return {c.key: c for c in alerts.evaluate(db, now) if any(i in c.key for i in ids)}


def _state(db, now, monitor) -> str:
    home = next(h for h in alerts.current_homes(db, now) if monitor.id in h.states)
    return home.states[monitor.id]


@pytest.mark.parametrize("off", ["shield", "pi"])
def test_one_device_offline_is_a_device_alert_and_not_a_network_one(db, pair, off):
    pi, shield, now = pair
    dead, alive = (shield, pi) if off == "shield" else (pi, shield)
    dead.last_seen_at = now - 20 * MIN
    db.commit()
    found = _conditions(db, now, pi, shield)
    assert set(found) == {f"pi-offline:{dead.id}"}
    alert = found[f"pi-offline:{dead.id}"]
    assert alert.severity == "warning" and alert.category == "pi"
    assert "home network is up" in alert.detail and alive.name in alert.detail


def test_every_device_going_quiet_together_is_one_network_alert(db, pair):
    pi, shield, now = pair
    _configure(db)
    out = Outbox()
    pi.last_seen_at, shield.last_seen_at = now - 6 * MIN, now - 6 * MIN - timedelta(seconds=40)
    db.commit()
    alerts.run_cycle(db, now=now, sender=out)
    alerts.run_cycle(db, now=now + 3 * MIN, sender=out)
    mine = out.about(pi.name)
    assert len(mine) == 1 and mine == out.about(shield.name)
    assert "The home network is down" in mine[0] and mine[0].startswith("\U0001F534")

    # The Pi is back first. The Shield is still booting, so it is not announced as offline straight away.
    back = now + 5 * MIN
    pi.last_seen_at = back
    db.commit()
    alerts.run_cycle(db, now=back, sender=out)
    assert sum("Resolved: The home network is down" in text for text in out.messages) == 1
    assert out.about(f"{shield.name} is offline") == []
    # It never returns: now it is a device alert.
    pi.last_seen_at = back + 3 * MIN
    db.commit()
    alerts.run_cycle(db, now=back + 3 * MIN, sender=out)
    assert len(out.about(f"{shield.name} is offline")) == 1


def test_an_outage_still_reaches_someone_who_turned_network_alerts_off(db, pair):
    pi, shield, now = pair
    _configure(db, notify_network=False)
    out = Outbox()
    pi.last_seen_at = shield.last_seen_at = now - 6 * MIN
    db.commit()
    alerts.run_cycle(db, now=now, sender=out)
    alerts.run_cycle(db, now=now + 3 * MIN, sender=out)
    assert len(out.about(f"{pi.name} is offline")) == 1


def test_a_device_already_off_does_not_turn_the_next_one_into_an_outage(db, pair):
    pi, shield, now = pair
    shield.last_seen_at, pi.last_seen_at = now - timedelta(days=2), now - 10 * MIN
    db.commit()
    assert _state(db, now, shield) == "device"
    assert _state(db, now, pi) == "unknown"
    alert = _conditions(db, now, pi)[f"pi-offline:{pi.id}"]
    assert alert.severity == "critical" and "already offline" in alert.detail


def test_nothing_is_concluded_while_the_other_device_is_late_too(db, pair):
    pi, shield, now = pair
    shield.last_seen_at, pi.last_seen_at = now - timedelta(seconds=310), now - timedelta(seconds=280)
    db.commit()
    assert _state(db, now, shield) == "checking"


def test_devices_in_different_places_do_not_vouch_for_each_other(db, pair):
    pi, shield, now = pair
    pi.latitude, pi.longitude, shield.latitude, shield.longitude = 40.0, -74.0, 41.0, -74.0
    assert not home_correlation.same_home(pi, shield)
    shield.latitude = 40.001
    assert home_correlation.same_home(pi, shield)
    shield.latitude = shield.longitude = None
    pi.region, shield.region = "New York", "Ohio"
    assert not home_correlation.same_home(pi, shield)
    pi.public_ip = shield.public_ip = "198.51.100.7"
    assert home_correlation.same_home(pi, shield)


def _link(db, monitor, slug, kind) -> Network:
    network = db.scalar(select(Network).where(Network.group_id == monitor.group_id, Network.slug == slug))
    if network is None:
        network = Network(group_id=monitor.group_id, slug=slug, name=slug, kind=kind)
        db.add(network)
        db.flush()
    return network


def _check(db, monitor, network, slug, status, now) -> None:
    test = Test(
        monitor_id=monitor.id,
        network_id=network.id,
        slug=slug,
        name=slug,
        kind=TestKind.ping if slug == "icmp-path" else TestKind.http,
        target="x",
        enabled=True,
        stable_status=status,
        state_since=now - 5 * MIN,
    )
    db.add(test)
    db.flush()
    db.add(
        TestResult(
            external_id=uuid.uuid4().hex, test_id=test.id, started_at=now - MIN, finished_at=now - MIN, status=status, metrics={}
        )
    )


def test_a_lost_connection_the_other_device_does_not_see_is_not_an_outage(client: TestClient, db, pair):
    pi, shield, now = pair
    wired, wifi = _link(db, pi, "wired", NetworkKind.wired), _link(db, pi, "wifi", NetworkKind.wifi)
    _check(db, pi, wired, "icmp-path", ResultStatus.fail, now)
    _check(db, pi, wifi, "icmp-path", ResultStatus.fail, now)
    db.commit()

    # The Shield is checking in, but none of its own checks passed: nothing clears the network yet.
    alert = _conditions(db, now, pi)[f"net-down:{pi.id}:wan"]
    assert alert.severity == "critical" and "Internet outage" in alert.title

    _check(db, shield, wifi, "http-google", ResultStatus.ok, now)
    db.commit()
    alert = _conditions(db, now, pi)[f"net-down:{pi.id}:wan"]
    assert alert.severity == "warning" and "outage" not in alert.title.lower() and shield.name in alert.detail

    login(client)
    body = client.get("/api/v1/summary").json()
    home = next(h for h in body["homes"] if str(pi.id) in h["agents"])
    assert home["status"] == "up" and home["device_faults"] == [str(pi.id)]
    assert body["diagnoses"][str(pi.id)]["cause"] == "device"


def test_the_summary_says_whether_the_device_or_the_network_is_down(client: TestClient, db, pair):
    pi, shield, now = pair
    login(client)

    def look() -> tuple[dict, dict]:
        body = client.get("/api/v1/summary").json()
        return next(h for h in body["homes"] if str(pi.id) in h["agents"]), body["diagnoses"]

    shield.last_seen_at = now - 20 * MIN
    db.commit()
    home, diagnoses = look()
    assert home["status"] == "up" and home["agents"] == {str(pi.id): "reporting", str(shield.id): "device"}
    assert diagnoses[str(shield.id)]["title"] == "Only this device is offline"

    pi.last_seen_at = now - 20 * MIN
    db.commit()
    home, diagnoses = look()
    assert home["status"] == "down" and set(home["agents"].values()) == {"network"}
    assert diagnoses[str(shield.id)]["cause"] == "wan"


def test_the_log_records_each_change_once_and_names_what_is_down(client: TestClient, db, pair):
    pi, shield, now = pair
    login(client)

    def lines(monitor) -> list[dict]:
        items = client.get(f"/api/v1/monitors/{monitor.id}/log?probe=system").json()["items"]
        return [item for item in items if item["test_slug"] == "system:availability"]

    # Telegram is not set up here: the log does not depend on it.
    alerts.run_cycle(db, now=now, sender=Outbox())
    assert lines(shield) == []
    shield.last_seen_at = now - 10 * MIN
    db.commit()
    for step in range(3):
        alerts.run_cycle(db, now=now + timedelta(seconds=step), sender=Outbox())
    (line,) = lines(shield)
    assert line["status"] == "offline" and line["test_name"] == "Device status" and "home network is up" in line["message"]
    assert lines(pi) == []

    shield.last_seen_at = now + MIN
    db.commit()
    alerts.run_cycle(db, now=now + MIN, sender=Outbox())
    assert lines(shield)[0]["status"] == "online"

    alerts.run_cycle(db, now=now + 12 * MIN, sender=Outbox())
    assert lines(shield)[0]["status"] == lines(pi)[0]["status"] == "network_down"
    assert db.scalar(select(SystemLog.severity).where(SystemLog.monitor_id == pi.id)) == "critical"
