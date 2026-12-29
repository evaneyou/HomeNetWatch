"""Airwaves Security: alert filters, LAN scan request/ingest, tunnel rejection."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from sqlalchemy import select

from app.auth import hash_password
from app.models import ApInventory, Issue, LanScanRun, Monitor, RfAlert, User, UserRole
from tests.conftest import login


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Monitor-Name": quote("Pi Test", safe="")}


def _monitor(db) -> Monitor:
    monitor = db.scalar(select(Monitor).where(Monitor.slug == db.info["monitor_slug"]))
    assert monitor is not None
    return monitor


def _user(db, username: str, role: UserRole) -> None:
    if db.scalar(select(User).where(User.username == username)) is None:
        password = "admin-change-me" if role == UserRole.admin else username
        db.add(User(username=username, password_hash=hash_password(password), role=role, is_active=True))
        db.commit()


def test_rf_alerts_filter_by_severity_trusted_and_search(client, db):
    monitor = _monitor(db)
    _user(db, "admin", UserRole.admin)
    now = datetime.now(timezone.utc)
    db.add(
        ApInventory(
            monitor_id=monitor.id,
            bssid="aa:bb:cc:dd:ee:01",
            trusted=True,
            trust_source="manual",
            label="",
            first_seen=now,
            last_seen=now,
        )
    )
    db.add_all(
        [
            RfAlert(
                monitor_id=monitor.id,
                observed_at=now - timedelta(minutes=5),
                dedupe_key="1",
                alert_type="DEAUTHFLOOD",
                bssid="aa:bb:cc:dd:ee:01",
                text="trusted deauth",
            ),
            RfAlert(
                monitor_id=monitor.id,
                observed_at=now - timedelta(minutes=4),
                dedupe_key="2",
                alert_type="PROBE",
                bssid="11:22:33:44:55:66",
                text="info noise",
            ),
            RfAlert(
                monitor_id=monitor.id,
                observed_at=now - timedelta(minutes=3),
                dedupe_key="3",
                alert_type="WPA3DOWNGRADE",
                bssid="11:22:33:44:55:66",
                text="warning untrusted",
            ),
        ]
    )
    db.commit()
    headers = login(client)
    critical = client.get(f"/api/v1/rf/alerts?agent_id={monitor.id}&range=1h&severity=critical", headers=headers)
    assert critical.status_code == 200
    assert [row["alert_type"] for row in critical.json()] == ["DEAUTHFLOOD"]
    trusted = client.get(f"/api/v1/rf/alerts?agent_id={monitor.id}&range=1h&trusted=true", headers=headers)
    assert [row["bssid"] for row in trusted.json()] == ["aa:bb:cc:dd:ee:01"]
    search = client.get(f"/api/v1/rf/alerts?agent_id={monitor.id}&range=1h&q=downgrade", headers=headers)
    assert [row["alert_type"] for row in search.json()] == ["WPA3DOWNGRADE"]


OWN_AP = "aa:bb:cc:dd:ee:01"
NEIGHBOUR_AP = "11:22:33:44:55:66"


def _alerts_on_two_networks(db, monitor: Monitor) -> None:
    """One trusted access point, and the same kinds of alert on it and on a neighbour's."""
    now = datetime.now(timezone.utc)
    db.add(
        ApInventory(
            monitor_id=monitor.id,
            bssid=OWN_AP,
            trusted=True,
            trust_source="manual",
            label="",
            first_seen=now,
            last_seen=now,
        )
    )
    # A neighbour's access point is in the inventory too, untrusted.
    db.add(
        ApInventory(
            monitor_id=monitor.id,
            bssid=NEIGHBOUR_AP,
            trusted=False,
            trust_source="auto",
            label="",
            first_seen=now,
            last_seen=now,
        )
    )
    rows = [
        ("DEAUTHFLOOD", OWN_AP, "own deauth"),
        ("DEAUTHFLOOD", NEIGHBOUR_AP, "neighbour deauth"),
        ("DEAUTHFLOOD", NEIGHBOUR_AP.upper(), "neighbour deauth in capitals"),
        ("DEAUTHFLOOD", "", "deauth with no access point named"),
        ("CRYPTODROP", NEIGHBOUR_AP, "neighbour crypto drop"),
        ("WPA3DOWNGRADE", OWN_AP, "own downgrade"),
        ("WPA3DOWNGRADE", NEIGHBOUR_AP, "neighbour downgrade"),
        # An impostor is never trusted: it keeps its rating wherever it is seen.
        ("APSPOOF", "de:ad:be:ef:00:01", "copy of the home network"),
        ("EVILTWIN", "de:ad:be:ef:00:02", "evil twin"),
        ("KARMA", "de:ad:be:ef:00:03", "karma"),
        ("ARPSPOOF", "de:ad:be:ef:00:04", "arp spoof from a device"),
        ("PROBE", NEIGHBOUR_AP, "noise"),
    ]
    for index, (kind, bssid, text) in enumerate(rows):
        db.add(
            RfAlert(
                monitor_id=monitor.id,
                observed_at=now - timedelta(minutes=30 - index),
                dedupe_key=f"own-network-{index}",
                alert_type=kind,
                bssid=bssid,
                text=text,
            )
        )
    db.commit()


EXPECTED_RATING = {
    "own deauth": "critical",
    "neighbour deauth": "info",
    "neighbour deauth in capitals": "info",
    "deauth with no access point named": "critical",
    "neighbour crypto drop": "info",
    "own downgrade": "warning",
    "neighbour downgrade": "info",
    "copy of the home network": "critical",
    "evil twin": "critical",
    "karma": "critical",
    "arp spoof from a device": "warning",
    "noise": "info",
}
LOWERED = {"neighbour deauth", "neighbour deauth in capitals", "neighbour crypto drop", "neighbour downgrade"}


def test_an_attack_on_someone_elses_access_point_is_rated_info(client, db):
    monitor = _monitor(db)
    _user(db, "admin", UserRole.admin)
    _alerts_on_two_networks(db, monitor)
    headers = login(client)

    listed = client.get(f"/api/v1/rf/alerts?agent_id={monitor.id}&range=1h&limit=200", headers=headers)
    assert listed.status_code == 200, listed.text
    assert {row["text"]: row["severity"] for row in listed.json()} == EXPECTED_RATING
    assert {row["text"] for row in listed.json() if row["other_network"]} == LOWERED

    critical = client.get(f"/api/v1/rf/alerts?agent_id={monitor.id}&range=1h&severity=critical", headers=headers)
    assert {row["text"] for row in critical.json()} == {
        text for text, rating in EXPECTED_RATING.items() if rating == "critical"
    }
    info = client.get(f"/api/v1/rf/alerts?agent_id={monitor.id}&range=1h&severity=info", headers=headers)
    assert {row["text"] for row in info.json()} == LOWERED | {"noise"}

    overview = client.get(f"/api/v1/rf/overview?agent_id={monitor.id}&range=1h", headers=headers)
    assert overview.status_code == 200, overview.text
    for row in overview.json()["alerts"]:
        assert row["severity"] == EXPECTED_RATING[row["text"]], row
        assert row["other_network"] == (row["text"] in LOWERED), row


def test_the_agent_log_and_the_unified_log_rate_alerts_the_same_way(client, db):
    monitor = _monitor(db)
    _user(db, "admin", UserRole.admin)
    _alerts_on_two_networks(db, monitor)
    headers = login(client)
    status_for = {"critical": "fail", "warning": "degraded", "info": "info"}

    for probe in ("airwave", "all"):
        page = client.get(f"/api/v1/monitors/{monitor.id}/log?probe={probe}&limit=200", headers=headers)
        assert page.status_code == 200, page.text
        seen = {row["message"]: row["status"] for row in page.json()["items"] if row["test_kind"] == "airwave"}
        assert seen == {text: status_for[rating] for text, rating in EXPECTED_RATING.items()}, probe

    unified = client.get(
        f"/api/v1/logs/unified?monitor_id={monitor.id}&category=airwave&limit=500", headers=headers
    )
    assert unified.status_code == 200, unified.text
    assert unified.json()["total"] == len(EXPECTED_RATING)
    assert {row["message"]: row["severity"] for row in unified.json()["items"]} == EXPECTED_RATING

    only_critical = client.get(
        f"/api/v1/logs/unified?monitor_id={monitor.id}&category=airwave&severity=critical", headers=headers
    )
    assert {row["message"] for row in only_critical.json()["items"]} == {
        text for text, rating in EXPECTED_RATING.items() if rating == "critical"
    }


def test_an_alert_on_a_trusted_access_point_still_opens_an_issue(client, db, monitor_token):
    """Lowering the rating shown for a neighbour changes nothing about issues: those were own-network only."""
    monitor = _monitor(db)
    now = datetime.now(timezone.utc)
    db.add(
        ApInventory(
            monitor_id=monitor.id, bssid=OWN_AP, trusted=True, trust_source="manual", label="", first_seen=now, last_seen=now
        )
    )
    db.commit()
    body = {
        "captured_at": now.isoformat(),
        "aps": [],
        "clients": [],
        "channels": [],
        "alerts": [
            {"type": "DEAUTHFLOOD", "bssid": OWN_AP, "text": "own", "ts": int(now.timestamp())},
            {"type": "DEAUTHFLOOD", "bssid": NEIGHBOUR_AP, "text": "neighbour", "ts": int(now.timestamp())},
        ],
    }
    sent = client.post("/api/v1/monitors/rf-capture", headers=_headers(monitor_token), json=body)
    assert sent.status_code == 200, sent.text
    db.expire_all()
    issues = db.scalars(select(Issue).where(Issue.monitor_id == monitor.id, Issue.root_cause_stage == "airwave")).all()
    assert [(issue.title, issue.severity.value) for issue in issues] == [(f"Airwave DEAUTHFLOOD on {OWN_AP}", "critical")]


def test_lan_scan_request_command_ingest_and_rejects_tunnel(client, db, monitor_token):
    monitor = _monitor(db)
    _user(db, "admin", UserRole.admin)
    headers = login(client)
    first = client.post(f"/api/v1/rf/lan-scan?agent_id={monitor.id}", headers=headers)
    assert first.status_code == 200, first.text
    run_id = first.json()["run_id"]
    assert first.json()["lan_scan_requested_at"]
    second = client.post(f"/api/v1/rf/lan-scan?agent_id={monitor.id}", headers=headers)
    assert second.status_code == 409

    command = client.get("/api/v1/monitors/command", headers=_headers(monitor_token))
    assert command.status_code == 200
    assert command.json()["lan_scan"] is True

    bad = client.post(
        "/api/v1/monitors/lan-scan",
        headers=_headers(monitor_token),
        json={
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "status": "finished",
            "subnet": "10.7.0.0/24",
            "hosts": [],
        },
    )
    assert bad.status_code == 400

    ok = client.post(
        "/api/v1/monitors/lan-scan",
        headers=_headers(monitor_token),
        json={
            "started_at": datetime.now(timezone.utc).isoformat(),
            "finished_at": datetime.now(timezone.utc).isoformat(),
            "status": "finished",
            "subnet": "192.168.1.0/24",
            "hosts": [
                {"ip": "192.168.1.1", "mac": "aa:bb:cc:dd:ee:ff", "vendor": "Router", "hostname": "gateway.local.", "ports": [80, 443]},
                {"ip": "192.168.1.20", "mac": "aa:bb:cc:00:11:22", "ports": []},  # older agent: no hostname field
            ],
        },
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["run_id"] == run_id
    db.refresh(monitor)
    assert monitor.lan_scan_requested_at is None
    run = db.get(LanScanRun, run_id)
    assert run is not None
    assert run.status == "finished"
    assert run.subnet == "192.168.1.0/24"
    assert len(run.hosts) == 2
    by_ip = {host.ip: host for host in run.hosts}
    assert by_ip["192.168.1.1"].ports == [80, 443]
    assert by_ip["192.168.1.1"].hostname == "gateway.local"  # trailing dot trimmed
    assert by_ip["192.168.1.20"].hostname == ""

    listed = client.get(f"/api/v1/rf/lan-scans?agent_id={monitor.id}", headers=headers)
    assert listed.status_code == 200
    assert listed.json()[0]["id"] == run_id
    hosts_out = {host["ip"]: host for host in listed.json()[0]["hosts"]}
    assert hosts_out["192.168.1.1"]["hostname"] == "gateway.local"
    assert hosts_out["192.168.1.1"]["vendor"] == "Router"
    summary = client.get(f"/api/v1/rf/security?agent_id={monitor.id}", headers=headers)
    assert summary.status_code == 200
    assert summary.json()["last_lan_scan"]["id"] == run_id
