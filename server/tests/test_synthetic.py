"""Synthetic traffic stays off the tunnel and reports from stored samples."""

import importlib.util
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

import pytest
from sqlalchemy import select

from app.auth import hash_password
from app.internet_tests import ensure_internet_tests
from app.models import Issue, IssueStatus, Monitor, SyntheticRun, SyntheticSample, User, UserRole
from app.synthetic import build_report, idle_remote_desktop, is_blackout, is_tunnel_target, launch_plan, public_host, send_args, software_evidence, software_finding
from conftest import login


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}", "X-Monitor-Name": quote("Pi Test", safe="")}


def _monitor(db) -> Monitor:
    monitor = db.scalar(select(Monitor).where(Monitor.slug == db.info["monitor_slug"]))
    assert monitor is not None
    return monitor


def test_tunnel_addresses_are_rejected():
    assert is_tunnel_target("10.7.0.1")
    assert is_tunnel_target("10.7.1.2")
    assert not is_tunnel_target("203.0.113.10")
    try:
        public_host("10.7.0.1:51820")
    except ValueError as exc:
        assert "tunnel" in str(exc)
    else:
        raise AssertionError("a tunnel endpoint was accepted")
    assert public_host("203.0.113.10:51820") == "203.0.113.10"


def test_public_target_uses_the_physical_nic():
    plan = launch_plan("wired", "203.0.113.10", "eth0")
    assert plan["interface"] == "eth0"
    for target in ("10.7.0.1", "10.7.1.1"):
        try:
            launch_plan("wired", target, "eth0")
        except ValueError as exc:
            assert "tunnel" in str(exc)
        else:
            raise AssertionError(target)
    try:
        launch_plan("wireless", "203.0.113.10", None)
    except ValueError as exc:
        assert "physical NIC" in str(exc)
    else:
        raise AssertionError("missing NIC")
    secret = "ab" * 30
    args = send_args(
        "rtnp-send",
        {
            "preset": "voip-g711a",
            "wire": "rtp",
            "rtp": "g711a",
            "ptime_ms": 20,
            "bidir": True,
            "rtcp_interval_s": 5,
            "report_interval_s": 10,
            "max_rtt_ms": 300,
            "max_jitter_ms": 30,
            "max_loss_pct": 1,
        },
        "203.0.113.10",
        control_host="10.7.0.1",
        key_file="/tmp/rtnp.key",
        srtp_key_file="/tmp/rtnp-srtp.key",
        forever=True,
    )
    assert "203.0.113.10:8998" in args
    assert "10.7.0.1:8999" in args
    assert "--meter" not in args
    assert secret not in args
    assert "--srtp-key-file" in args
    assert "--bidir" in args
    plain = send_args(
        "rtnp-send",
        {
            "preset": "remote-desktop",
            "report_interval_s": 10,
            "max_rtt_ms": 300,
            "max_jitter_ms": 30,
            "max_loss_pct": 1,
        },
        "203.0.113.10",
        control_host="10.7.0.1",
        key_file="/tmp/rtnp.key",
        srtp_key_file="/tmp/rtnp-srtp.key",
        forever=True,
    )
    assert "--wire" not in plain
    assert "--srtp-key-file" not in plain
    # No RTCP without RTP, so the agent asks for reflected packets and a real round trip.
    assert plain[plain.index("--meter") + 1] == "rtt"
    try:
        send_args(
            "rtnp-send",
            {"preset": "remote-desktop", "meter": "rtt", "report_interval_s": 10, "max_rtt_ms": 300, "max_jitter_ms": 30, "max_loss_pct": 1},
            "203.0.113.10",
            control_host="10.7.0.1",
            key_file="/tmp/rtnp.key",
            srtp_key_file="/tmp/rtnp-srtp.key",
            forever=True,
        )
    except ValueError as exc:
        assert "reflection" in str(exc)
    else:
        raise AssertionError("meter rtt was accepted")


def test_agent_module_matches_the_path_rule():
    path = Path(__file__).resolve().parents[2] / "monitor" / "synthetic.py"
    if not path.is_file():
        return
    spec = importlib.util.spec_from_file_location("monitor_synthetic", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    assert module.launch_plan("wired", "203.0.113.10", "end0")["interface"] == "end0"
    try:
        module.launch_plan("wired", "10.7.0.1", "end0")
    except ValueError:
        pass
    else:
        raise AssertionError("agent accepted a tunnel target")
    assert module.route_is_physical("203.0.113.10 dev end0 src 192.0.2.10", "end0")
    assert not module.route_is_physical("10.7.0.1 dev wg0 src 10.7.0.2", "end0")
    limits = {"report_interval_s": 10, "max_rtt_ms": 300, "max_jitter_ms": 30, "max_loss_pct": 1}
    files = {"control_host": "10.7.0.1", "key_file": "/k", "srtp_key_file": "/s", "forever": True}
    # The Pi times a real round trip for flows without RTP, as the Android agent does.
    rdp = module.send_args("rtnp-send", {"preset": "remote-desktop", **limits}, "203.0.113.10", **files)
    assert rdp[rdp.index("--meter") + 1] == "rtt"
    voice = module.send_args("rtnp-send", {"preset": "voip-g711a", "wire": "rtp", **limits}, "203.0.113.10", **files)
    assert "--meter" not in voice
    original_is_file = module.Path.is_file

    def deny_wireguard_config(self, *args, **kwargs):
        if "wireguard" in str(self):
            raise PermissionError(13, "Permission denied", str(self))
        return original_is_file(self, *args, **kwargs)

    module.Path.is_file = deny_wireguard_config
    try:
        assert module.tunnel_warning() == ""
        assert "Permission denied" not in module._endpoint_text()
    finally:
        module.Path.is_file = original_is_file
    module._tunnel_text = lambda: "AllowedIPs = 0.0.0.0/0"
    assert "0.0.0.0/0" in module.tunnel_warning()
    module._tunnel_text = lambda: "AllowedIPs = 10.7.0.1/32"
    assert module.tunnel_warning() == ""
    started: list = []
    module.tunnel_warning = lambda: ""
    module._ensure = lambda *args: started.append(args)
    module._write_key = lambda *_args: None
    module._write_srtp = lambda *_args: None
    module._running.clear()

    def get_json(*_args):
        return {
            "target_host": "203.0.113.50",
            "jobs": [
                {"run_id": "1", "link": "wired", "options": {}},
                {"run_id": "2", "link": "wireless", "options": {}},
            ]
        }

    module.sync(
        {"server_url": "http://example.test", "token": "t", "name": "n", "measurement_host": "203.0.113.10"},
        get_json,
        lambda *_args: None,
    )
    assert len(started) == 2
    assert {item[1][1] for item in started} == {"wired", "wireless"}
    assert {item[3] for item in started} == {"203.0.113.50"}
    # A link carries every check asked of it, and continuous ones are ordered first.
    chosen = module.jobs_for_links(
        [
            {"run_id": "manual", "link": "wired", "mode": "manual"},
            {"run_id": "continuous", "link": "wired", "mode": "continuous"},
            {"run_id": "wifi", "link": "wireless", "mode": "continuous"},
        ]
    )
    assert set(chosen) == {("manual", "wired"), ("continuous", "wired"), ("wifi", "wireless")}
    assert list(chosen)[0] == ("continuous", "wired")
    # The same run on the same link is still one flow.
    repeated = module.jobs_for_links(
        [
            {"run_id": "continuous", "link": "wired", "mode": "continuous"},
            {"run_id": "continuous", "link": "wired", "mode": "continuous"},
        ]
    )
    assert set(repeated) == {("continuous", "wired")}
    assert module.route_get_args("203.0.113.10", "192.0.2.10") == [
        "ip",
        "route",
        "get",
        "203.0.113.10",
        "from",
        "192.0.2.10",
    ]


def test_agent_key_writes_skip_unchanged_files(tmp_path: Path):
    path = Path(__file__).resolve().parents[2] / "monitor" / "synthetic.py"
    if not path.is_file():
        return
    spec = importlib.util.spec_from_file_location("monitor_synthetic_keys", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    module.KEY_PATH = tmp_path / "rtnp.key"
    module.SRTP_PATH = tmp_path / "rtnp-srtp.key"
    module._write_key("secret-key")
    key_inode = module.KEY_PATH.stat().st_ino
    module._write_key("secret-key")
    assert module.KEY_PATH.stat().st_ino == key_inode
    srtp_hex = "ab" * 30
    module._write_srtp(srtp_hex)
    srtp_inode = module.SRTP_PATH.stat().st_ino
    assert module.SRTP_PATH.read_text(encoding="utf-8") == srtp_hex + "\n"
    module._write_srtp(srtp_hex)
    assert module.SRTP_PATH.stat().st_ino == srtp_inode


def test_recommended_profiles_and_comparison_report(client, db, monitor_token):
    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
        db.commit()
    monitor = _monitor(db)
    headers = login(client)
    listed = client.get(f"/api/v1/synthetic/profiles?monitor_id={monitor.id}")
    assert listed.status_code == 200, listed.text
    slugs = [item["slug"] for item in listed.json()["profiles"]]
    assert "voip-g711a" in slugs
    assert "remote-desktop" in slugs
    for retired in ("voip-g723", "fortnite", "call-of-duty", "market-data"):
        assert retired not in slugs
    voice = next(item for item in listed.json()["profiles"] if item["slug"] == "voip-g711a")
    assert voice["category"] == "voice"
    assert voice["options"]["report_interval_s"] == 10
    assert voice["options"]["max_rtt_ms"] == 300

    created = client.post(
        "/api/v1/synthetic/manual",
        headers=headers,
        json={
            "monitor_id": str(monitor.id),
            "profile_slug": "voip-g711a",
            "links": ["wired", "wireless"],
            "duration_seconds": 30,
            "options": {"max_rtt_ms": 300, "max_jitter_ms": 30, "max_loss_pct": 1},
        },
    )
    assert created.status_code == 200, created.text
    run_id = created.json()["id"]
    for link, rtt in (("wired", 20), ("wireless", 400)):
        sample = client.post(
            "/api/v1/synthetic/samples",
            headers=_headers(monitor_token),
            json={
                "run_id": run_id,
                "link": link,
                "interval_index": 1,
                "recorded_at": datetime(2026, 10, 13, 15, 0, tzinfo=timezone.utc).isoformat(),
                "metrics": {
                    "type": "interval",
                    "index": 1,
                    "flows": [
                        {
                            "rtt": {"avg_ms": rtt, "jitter_ms": 2},
                            "loss_pct": 0,
                            "verdict": {"pass": rtt < 50},
                        }
                    ],
                },
            },
        )
        assert sample.status_code == 200, sample.text
    report = client.get(f"/api/v1/synthetic/runs/{run_id}/report")
    assert report.status_code == 200, report.text
    columns = {item["label"]: item for item in report.json()["links"]}
    assert set(columns) == {"Wired", "Wi-Fi"}
    assert columns["Wired"]["verdict"] == "pass"
    assert columns["Wi-Fi"]["verdict"] == "fail"
    stored = db.get(SyntheticRun, report.json()["run_id"])
    assert stored is not None
    rows = db.scalars(select(SyntheticSample).where(SyntheticSample.run_id == stored.id)).all()
    assert len(rows) == 2
    again = build_report(stored, list(rows), "Voice G.711")
    assert [item["label"] for item in again["links"]] == ["Wired", "Wi-Fi"]

    wired_only = client.post(
        "/api/v1/synthetic/manual",
        headers=headers,
        json={
            "monitor_id": str(monitor.id),
            "profile_slug": "remote-desktop",
            "links": ["wired"],
            "duration_seconds": 20,
            "options": {},
        },
    )
    assert wired_only.status_code == 200, wired_only.text
    wired_id = wired_only.json()["id"]
    ingested = client.post(
        "/api/v1/synthetic/samples",
        headers=_headers(monitor_token),
        json={
            "run_id": wired_id,
            "link": "wired",
            "interval_index": 1,
            "recorded_at": datetime(2026, 10, 13, 15, 1, tzinfo=timezone.utc).isoformat(),
            "metrics": {
                "type": "interval",
                "index": 1,
                "flows": [{"rtt": {"avg_ms": 18, "jitter_ms": 1}, "loss_pct": 0, "verdict": {"pass": True}}],
            },
        },
    )
    assert ingested.status_code == 200, ingested.text
    wired_report = client.get(f"/api/v1/synthetic/runs/{wired_id}/report")
    assert wired_report.status_code == 200, wired_report.text
    assert [item["label"] for item in wired_report.json()["links"]] == ["Wired"]
    assert wired_report.json()["links"][0]["verdict"] == "pass"

    detail = client.get(f"/api/v1/monitors/{monitor.id}")
    assert detail.status_code == 200, detail.text
    assert [item["slug"] for item in detail.json()["probes"]] == ["voip-g711a", "remote-desktop"]
    voice_log = client.get(f"/api/v1/monitors/{monitor.id}/log?probe=rtnp:voip-g711a")
    assert voice_log.status_code == 200, voice_log.text
    assert voice_log.json()["total"] == 2
    repeated = client.post(
        "/api/v1/synthetic/samples",
        headers=_headers(monitor_token),
        json={
            "run_id": run_id,
            "link": "wireless",
            "interval_index": 1,
            "recorded_at": datetime(2026, 10, 13, 15, 5, tzinfo=timezone.utc).isoformat(),
            "metrics": {
                "type": "interval",
                "index": 1,
                "flows": [
                    {
                        "rtt": {"avg_ms": 40, "jitter_ms": 2},
                        "loss_pct": 0,
                        "verdict": {"pass": True},
                    }
                ],
            },
        },
    )
    assert repeated.status_code == 200, repeated.text
    voice_again = client.get(f"/api/v1/monitors/{monitor.id}/log?probe=rtnp:voip-g711a")
    assert voice_again.json()["total"] == 3
    by_network = {item["network_slug"]: item for item in voice_log.json()["items"]}
    assert set(by_network) == {"wired", "wifi"}
    assert by_network["wifi"]["test_name"] == "Voice G.711 A-law"
    assert by_network["wifi"]["status"] == "fail"
    assert by_network["wifi"]["metrics"]["rtt_ms"] == 400
    assert by_network["wired"]["status"] == "ok"
    combined = client.get(f"/api/v1/monitors/{monitor.id}/log?probe=rtnp")
    assert combined.status_code == 200, combined.text
    assert combined.json()["total"] == 4
    assert client.get(f"/api/v1/monitors/{monitor.id}/log?probe=rtnp:not-a-probe").status_code == 400


def test_guest_cannot_start_a_check_or_see_the_home_address(client, db, monitor_token):
    from app.models import UserRole
    from app.redact import BLUR

    if db.scalar(select(User).where(User.username == "guest")) is None:
        db.add(User(username="guest", password_hash=hash_password("guest"), role=UserRole.guest, is_active=True))
        db.commit()
    monitor = _monitor(db)
    monitor.public_ip = "203.0.113.50"
    db.commit()
    guest = login(client, "guest", "guest")
    listed = client.get("/api/v1/monitors", headers=guest)
    assert listed.status_code == 200
    mine = next(item for item in listed.json() if item["id"] == str(monitor.id))
    assert mine["public_ip"] == BLUR + "###.#.###.##"
    denied = client.put(
        "/api/v1/synthetic/continuous",
        headers=guest,
        json={"monitor_id": str(monitor.id), "profile_slug": "voip-g711a", "links": ["wired"], "options": {}},
    )
    assert denied.status_code == 403
    manual = client.post(
        "/api/v1/synthetic/manual",
        headers=guest,
        json={
            "monitor_id": str(monitor.id),
            "profile_slug": "voip-g711a",
            "links": ["wired"],
            "duration_seconds": 30,
            "options": {},
        },
    )
    assert manual.status_code == 403
    turned_off = client.put(
        "/api/v1/synthetic/continuous",
        headers=guest,
        json={"monitor_id": str(monitor.id), "profile_slug": "voip-g711a", "links": [], "options": {}},
    )
    assert turned_off.status_code == 403
    scan = client.post(f"/api/v1/rf/scan-now?agent_id={monitor.id}", headers=guest)
    assert scan.status_code == 403


def test_presets_group_by_category_and_skip_empty_or_unknown():
    from app.synthetic import PROFILES, group_profiles

    groups = group_profiles(PROFILES)
    assert [group["category"] for group in groups] == ["voice", "video", "enterprise"]
    assert [item["slug"] for item in groups[0]["profiles"]] == ["voip-g711a", "voip-g711", "voip-g729"]
    assert [item["slug"] for item in groups[2]["profiles"]] == ["remote-desktop"]
    without_video = [item for item in PROFILES if item.get("category") != "video"]
    without_video.append({"slug": "other", "category": "satellite"})
    grouped = group_profiles(without_video)
    assert [group["category"] for group in grouped] == ["voice", "enterprise"]
    assert all(item["slug"] != "other" for group in grouped for item in group["profiles"])


def test_out_of_range_settings_are_rejected(client, db):
    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
        db.commit()
    monitor = _monitor(db)
    headers = login(client)
    base = {"monitor_id": str(monitor.id), "profile_slug": "voip-g711a", "links": ["wired"]}
    rejected = [
        {"report_interval_s": 0},
        {"report_interval_s": 301},
        {"max_rtt_ms": 0},
        {"max_rtt_ms": 10001},
        {"max_jitter_ms": -1},
        {"max_jitter_ms": 1001},
        {"max_loss_pct": -0.1},
        {"max_loss_pct": 100.1},
        {"ptime_ms": 9},
        {"ptime_ms": 201},
    ]
    for options in rejected:
        response = client.put(
            "/api/v1/synthetic/continuous",
            headers=headers,
            json={**base, "options": options},
        )
        assert response.status_code == 400, options
    for duration in (4, 3601):
        response = client.post(
            "/api/v1/synthetic/manual",
            headers=headers,
            json={**base, "duration_seconds": duration, "options": {}},
        )
        assert response.status_code == 422, duration


def test_srtp_key_is_a_file_and_never_an_argument(tmp_path, monkeypatch):
    from uuid import uuid4

    from app.config import get_settings
    from app.wireguard_tunnel import ensure_srtp_key

    (tmp_path / "wg").mkdir()
    (tmp_path / "rtnp").mkdir()
    monkeypatch.setenv("WIREGUARD_STATE_DIR", str(tmp_path / "wg"))
    monkeypatch.setenv("RTNP_STATE_DIR", str(tmp_path / "rtnp"))
    get_settings.cache_clear()
    try:
        monitor_id = uuid4()
        key = ensure_srtp_key(monitor_id)
        assert key is not None and len(key) == 30
        assert ensure_srtp_key(monitor_id) == key
        stored = (tmp_path / "wg" / "srtp" / "shared.bin").read_bytes()
        assert key not in stored
        published = (tmp_path / "rtnp" / "keys" / "shared").read_bytes()
        assert published == key
        args = send_args(
            "rtnp-send",
            {
                "preset": "voip-g711a",
                "wire": "rtp",
                "bidir": True,
                "report_interval_s": 10,
                "max_rtt_ms": 300,
                "max_jitter_ms": 30,
                "max_loss_pct": 1,
            },
            "203.0.113.10",
            control_host="10.7.0.1",
            key_file="/tmp/rtnp.key",
            srtp_key_file="/tmp/rtnp-srtp.key",
            forever=True,
        )
        rendered = " ".join(args)
        assert key.hex() not in rendered
        assert "--srtp-key-file" in args
    finally:
        get_settings.cache_clear()


def test_guest_middleware_hashes_the_streamed_json_body(monkeypatch):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from app import redact as redact_mod
    from app.redact import GuestAnonymizeMiddleware, BLUR

    monkeypatch.setattr(redact_mod, "_request_is_guest", lambda _request: True)
    mini = FastAPI()
    mini.add_middleware(GuestAnonymizeMiddleware)

    @mini.get("/probe")
    def probe():
        response = JSONResponse({"public_ip": "203.0.113.9", "rtt_ms": 12})
        response.set_cookie("hns_session", "refreshed", max_age=180, path="/")
        return response

    client = TestClient(mini)
    response = client.get("/probe")
    assert response.status_code == 200, response.text
    assert response.json() == {"public_ip": BLUR + "###.#.###.#", "rtt_ms": 12}
    assert response.cookies.get("hns_session") == "refreshed"


def test_guest_redaction_drops_markings_and_leaves_admin_results():
    from app.redact import redact, BLUR

    payload = {
        "public_ip": "203.0.113.9",
        "lan_ip": "",
        "latitude": 40.1,
        "hostname": "living-room",
        "metrics": {"tos": 184, "dscp": 46, "rtt_ms": 20},
        "aps": [{"ssid": "Home", "bssid": "aa:bb"}, {"ssid": "Cafe", "bssid": "cc:dd"}],
    }
    hidden = redact(payload, UserRole.guest)
    assert hidden["public_ip"] == BLUR + "###.#.###.#"
    assert hidden["lan_ip"] == ""
    assert hidden["latitude"] == BLUR + "##.#"  # no monitor_id, so this is not the probe's own place
    assert hidden["hostname"] == BLUR + "######-####"
    assert hidden["metrics"] == {"rtt_ms": 20}
    assert hidden["aps"][0]["ssid"] == BLUR + "####"
    assert hidden["aps"][0]["bssid"] == BLUR + "##:##"
    assert hidden["aps"][0]["anon_key"] != hidden["aps"][1]["anon_key"]
    probe = {
        "monitor_id": "m1",
        "location_label": "Living room",
        "region": "New York",
        "country": "United States",
        "latitude": 40.75,
        "longitude": -73.98,
        "public_ip": "203.0.113.9",
    }
    shown = redact(probe, UserRole.guest)
    assert shown["location_label"] == BLUR + "###### ####"
    assert shown["region"] == "New York"
    assert shown["latitude"] == 40.75
    assert shown["public_ip"] == BLUR + "###.#.###.#"
    visitor = redact({"country": "Canada", "region": "Ontario", "city": "Toronto"}, UserRole.guest)
    assert visitor["country"] == BLUR + "######"
    assert visitor["region"] == BLUR + "#######"
    visible = redact(payload, UserRole.admin)
    assert visible["metrics"]["tos"] == 184
    assert visible["public_ip"] == "203.0.113.9"


def test_guest_redaction_never_sends_the_real_value():
    import json

    from app.redact import redact

    payload = {
        "public_ip": "203.0.113.9",
        "hostname": "living-room",
        "ssid": "HomeNet",
        "mac": "aa:bb:cc:dd:ee:ff",
        "location": {"monitor_id": "m1", "location_label": "Springfield", "region": "Ohio", "country": "US"},
    }
    text = json.dumps(redact(payload, UserRole.guest), ensure_ascii=False)
    for secret in ("203.0.113.9", "living-room", "HomeNet", "aa:bb:cc:dd:ee:ff", "Springfield"):
        assert secret not in text
    assert "Ohio" in text


def test_allowlist_keeps_ipv4_peer_endpoints_only():
    from app.rtnp_allowlist import endpoints_from_wg, nft_commands

    text = "\n".join(
        [
            "peerA 203.0.113.10:51820",
            "peerB (none)",
            "peerC [2001:db8::5]:51820",
            "peerD 203.0.113.10:51820",
        ]
    )
    assert endpoints_from_wg(text) == ["203.0.113.10"]
    empty = [" ".join(command) for command in nft_commands([])]
    assert any(command.endswith("drop") for command in empty)
    assert not any("accept" in command for command in empty)
    assert not any("203.0.113.10" in command for command in empty)
    assert any("jump RTNP_IN" in command for command in empty)
    allowed = [" ".join(command) for command in nft_commands(["203.0.113.10"], "jump RTNP_IN", "jump RTNP_IN")]
    assert any("203.0.113.10" in command and "rtnp_sources" in command for command in allowed)
    assert any("@rtnp_sources accept" in command for command in allowed)
    assert any(command.endswith("drop") for command in allowed)
    assert not any("jump RTNP_IN" in command for command in allowed)


def test_agent_restarts_a_flow_that_loses_every_packet():
    path = Path(__file__).resolve().parents[2] / "monitor" / "synthetic.py"
    spec = importlib.util.spec_from_file_location("monitor_synthetic_flow", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    assert module.flow_state({"rx": None, "loss_pct": None}) == "missing"
    assert module.flow_state({"rx": 0, "loss_pct": 100.0}) == "lost"
    assert module.flow_state({"rx": 100, "loss_pct": 0.4}) == ""
    # a few lost packets are not an outage
    assert module.flow_state({"rx": 90, "loss_pct": 10.0}) == ""
    assert module.SILENT_INTERVALS > module.MISSING_INTERVALS
    assert module.restart_pending(1, 2) is True
    assert module.restart_pending(2, 2) is False
    assert module.restart_pending(None, 0) is False


def test_blackout_needs_no_timing_and_a_partial_loss_is_not_one():
    assert is_blackout(0, 0, 100)
    assert is_blackout(None, None, 100)
    assert not is_blackout(80, 0, 100)
    assert not is_blackout(0, 4, 100)
    assert not is_blackout(20, 2, 1)


def _post_sample(client, token, run_id, link, when, rtt, jitter, loss, passed, index):
    return client.post(
        "/api/v1/synthetic/samples",
        headers=_headers(token),
        json={
            "run_id": str(run_id),
            "link": link,
            "interval_index": index,
            "recorded_at": when.isoformat(),
            "metrics": {
                "type": "interval",
                "index": index,
                "flows": [
                    {
                        "rtt": {"avg_ms": rtt, "jitter_ms": jitter},
                        "loss_pct": loss,
                        "verdict": {"pass": passed},
                    }
                ],
            },
        },
    )


def test_a_blackout_beside_a_healthy_check_is_a_software_issue(client, db, monitor_token, monkeypatch):
    # Video runs in bursts on the clock. This test is about restarts, so the burst is always on here.
    monkeypatch.setattr("app.api.synthetic_routes.burst_on", lambda *_args: True)
    monitor = _monitor(db)
    voice = SyntheticRun(
        monitor_id=monitor.id, profile_slug="voip-g711a", mode="continuous", links=["wireless"], options={}, status="running", finished_links=[]
    )
    video = SyntheticRun(
        monitor_id=monitor.id,
        profile_slug="video-conference",
        mode="continuous",
        links=["wireless"],
        options={},
        status="running",
        finished_links=[],
    )
    alone = SyntheticRun(
        monitor_id=monitor.id, profile_slug="video-conference", mode="continuous", links=["wired"], options={}, status="running", finished_links=[]
    )
    db.add_all([voice, video, alone])
    db.commit()
    start = datetime(2026, 10, 19, 23, 20, tzinfo=timezone.utc)

    def software_issue():
        db.expire_all()
        return db.scalar(select(Issue).where(Issue.monitor_id == monitor.id, Issue.root_cause_stage == "software"))

    # Voice keeps measuring every 10 seconds; video gets nothing back from 10 seconds in.
    for step in range(0, 13):
        when = start + timedelta(seconds=10 * step)
        healthy = _post_sample(client, monitor_token, voice.id, "wireless", when, 40, 2, 0, True, step + 1)
        assert healthy.status_code == 200, healthy.text
        if step == 0:
            continue
        marked = _post_sample(client, monitor_token, video.id, "wireless", when + timedelta(seconds=2), 0, 0, 100, False, step)
        assert marked.status_code == 200, marked.text
        if step == 1:
            db.expire_all()
            stored = db.scalar(select(SyntheticSample).where(SyntheticSample.run_id == video.id))
            assert stored is not None
            assert stored.verdict == "software"
            assert stored.metrics.get("impact") == "software"
            assert db.get(SyntheticRun, video.id).options["software_restarts"]["wireless"]["token"] == 1
        if step < 7:
            # Under a minute: left out of the KPI, but no issue for a brief blackout.
            assert software_issue() is None, step
    issue = software_issue()
    assert issue is not None and issue.status == IssueStatus.open
    assert issue.title == "Video conference test on Wi-Fi stalled (a test fault, not the network)"
    assert "not in your network" in issue.summary
    # The issue starts at the first empty report, not when it was noticed.
    assert issue.opened_at == start + timedelta(seconds=12)
    db.expire_all()
    # A restart is asked for at most once every two minutes.
    assert db.get(SyntheticRun, video.id).options["software_restarts"]["wireless"]["token"] == 1

    recovered = _post_sample(client, monitor_token, video.id, "wireless", start + timedelta(seconds=132), 90, 4, 0, True, 20)
    assert recovered.status_code == 200, recovered.text
    assert software_issue().status == IssueStatus.resolved

    # The issue page gets what the stalled test reported. These reports carried no sent count.
    evidence = software_evidence(db, software_issue())
    assert evidence is not None and len(evidence["reports"]) == 12
    assert evidence["finding"].startswith("No sender report was kept")

    real = _post_sample(client, monitor_token, alone.id, "wired", start, 0, 0, 100, False, 1)
    assert real.status_code == 200, real.text
    db.expire_all()
    wired = db.scalar(select(SyntheticSample).where(SyntheticSample.run_id == alone.id))
    assert wired is not None and wired.verdict == "fail"

    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
        db.commit()
    log = client.get(f"/api/v1/monitors/{monitor.id}/log?probe=rtnp:video-conference", headers=login(client))
    assert log.status_code == 200, log.text
    items = log.json()["items"]
    assert any(item["network_slug"] == "wifi" and item["status"] == "software" for item in items)
    assert any(item["network_slug"] == "wired" and item["status"] == "fail" for item in items)
    assignment = client.get("/api/v1/synthetic/assignment", headers=_headers(monitor_token))
    assert assignment.status_code == 200, assignment.text
    job = next(item for item in assignment.json()["jobs"] if item["run_id"] == str(video.id))
    assert job["restart_token"] == 1


def test_an_outage_on_every_check_is_not_a_test_fault(client, db, monitor_token, monkeypatch):
    # On 2026-12-02 three checks on both links blacked out together and each filed its own "stopped in the
    # monitor" issue: a good report from minutes before the outage counted as proof that the link was fine.
    monkeypatch.setattr("app.api.synthetic_routes.burst_on", lambda *_args: True)
    monitor = _monitor(db)
    voice = SyntheticRun(
        monitor_id=monitor.id, profile_slug="voip-g711a", mode="continuous", links=["wireless"], options={}, status="running", finished_links=[]
    )
    desktop = SyntheticRun(
        monitor_id=monitor.id, profile_slug="remote-desktop", mode="continuous", links=["wireless"], options={}, status="running", finished_links=[]
    )
    db.add_all([voice, desktop])
    db.commit()
    start = datetime(2026, 12, 2, 17, 10, tzinfo=timezone.utc)
    for step in range(0, 6):
        when = start + timedelta(seconds=10 * step)
        assert _post_sample(client, monitor_token, voice.id, "wireless", when, 40, 2, 0, True, step + 1).status_code == 200
        assert _post_sample(client, monitor_token, desktop.id, "wireless", when + timedelta(seconds=3), 45, 3, 0, True, step + 1).status_code == 200
    outage = start + timedelta(seconds=60)
    for step in range(0, 12):
        when = outage + timedelta(seconds=10 * step)
        assert _post_sample(client, monitor_token, voice.id, "wireless", when, 0, 0, 100, False, step + 10).status_code == 200
        assert _post_sample(client, monitor_token, desktop.id, "wireless", when + timedelta(seconds=3), 0, 0, 100, False, step + 10).status_code == 200
    db.expire_all()
    assert db.scalar(select(Issue).where(Issue.monitor_id == monitor.id, Issue.root_cause_stage == "software")) is None
    # Once the good reports from before the outage are out of reach, the outage counts as a real failure.
    late = db.scalars(
        select(SyntheticSample).where(SyntheticSample.run_id == desktop.id, SyntheticSample.recorded_at >= outage + timedelta(seconds=30))
    ).all()
    assert late and all(sample.verdict == "fail" for sample in late)


def test_a_quiet_remote_desktop_interval_is_not_a_blackout(client, db, monitor_token):
    quiet = {"flows": [{"sent": 0, "lost": 1, "loss_pct": 100.0, "rtt": None, "rx": {"packets": 0, "delay_avg_ms": 0.0}}]}
    assert idle_remote_desktop("remote-desktop", quiet)
    assert not idle_remote_desktop("video-conference", quiet)
    assert not idle_remote_desktop("remote-desktop", {"flows": [{"sent": 400, "loss_pct": 100.0}]})
    assert not idle_remote_desktop("remote-desktop", {"flows": [{"loss_pct": 100.0}]})

    monitor = _monitor(db)
    voice = SyntheticRun(
        monitor_id=monitor.id, profile_slug="voip-g711a", mode="continuous", links=["wireless"], options={}, status="running", finished_links=[]
    )
    desktop = SyntheticRun(
        monitor_id=monitor.id, profile_slug="remote-desktop", mode="continuous", links=["wireless"], options={}, status="running", finished_links=[]
    )
    video = SyntheticRun(
        monitor_id=monitor.id, profile_slug="video-conference", mode="continuous", links=["wireless"], options={}, status="running", finished_links=[]
    )
    db.add_all([voice, desktop, video])
    db.commit()
    start = datetime(2026, 11, 17, 0, 53, tzinfo=timezone.utc)
    healthy = _post_sample(client, monitor_token, voice.id, "wireless", start, 89, 2, 0, True, 548)
    assert healthy.status_code == 200, healthy.text

    gap = client.post(
        "/api/v1/synthetic/samples",
        headers=_headers(monitor_token),
        json={
            "run_id": str(desktop.id),
            "link": "wireless",
            "interval_index": 548,
            "recorded_at": start.isoformat(),
            "metrics": {
                "type": "interval",
                "flows": [
                    {
                        "sent": 0,
                        "lost": 1,
                        "tx_kbps": 0.0,
                        "loss_pct": 100.0,
                        "rtt": None,
                        "rx": {"packets": 0, "delay_avg_ms": 0.0, "jitter_rfc3550_ms": 0.0},
                        "verdict": {"pass": False, "notes": ["round trip not measured"], "failures": ["loss 100.00% exceeds 1%"]},
                    }
                ],
            },
        },
    )
    assert gap.status_code == 200, gap.text
    db.expire_all()
    assert db.scalar(select(SyntheticSample).where(SyntheticSample.run_id == desktop.id)) is None
    assert db.scalar(select(Issue).where(Issue.monitor_id == monitor.id, Issue.title.contains("Remote desktop"))) is None
    assert "software_restarts" not in (db.get(SyntheticRun, desktop.id).options or {})

    real = _post_sample(client, monitor_token, desktop.id, "wireless", start + timedelta(seconds=10), 0, 0, 100, False, 549)
    assert real.status_code == 200, real.text
    db.expire_all()
    stored = db.scalar(select(SyntheticSample).where(SyntheticSample.run_id == desktop.id))
    assert stored is not None and stored.verdict == "software"
    # One empty report is left out of the KPI but does not open an issue.
    assert db.scalar(select(Issue).where(Issue.monitor_id == monitor.id, Issue.root_cause_stage == "software")) is None
    assert _post_sample(client, monitor_token, voice.id, "wireless", start + timedelta(seconds=15), 89, 2, 0, True, 549).status_code == 200

    dead_video = client.post(
        "/api/v1/synthetic/samples",
        headers=_headers(monitor_token),
        json={
            "run_id": str(video.id),
            "link": "wireless",
            "interval_index": 1,
            "recorded_at": (start + timedelta(seconds=20)).isoformat(),
            "metrics": {"type": "interval", "flows": [{"sent": 0, "loss_pct": 100.0, "rtt": None, "rx": {"packets": 0}, "verdict": {"pass": False}}]},
        },
    )
    assert dead_video.status_code == 200, dead_video.text
    db.expire_all()
    assert db.scalar(select(SyntheticSample).where(SyntheticSample.run_id == video.id)).verdict == "software"


def test_health_uses_the_running_checks_limits(client, db):
    monitor = _monitor(db)
    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
        db.commit()
    db.add(
        SyntheticRun(
            monitor_id=monitor.id,
            profile_slug="voip-g711a",
            mode="continuous",
            links=["wired"],
            options={"max_rtt_ms": 250, "max_jitter_ms": 20, "max_loss_pct": 0.5},
            status="running",
            finished_links=[],
        )
    )
    db.commit()
    body = client.get(f"/api/v1/synthetic/health?monitor_id={monitor.id}&link=wired", headers=login(client))
    assert body.status_code == 200, body.text
    voice = next(item for item in body.json()["types"] if item["slug"] == "voip-g711a")
    assert voice["limits"]["max_rtt_ms"] == 250
    assert voice["limits"]["max_jitter_ms"] == 20
    assert voice["limits"]["max_loss_pct"] == 0.5


def test_long_range_health_is_averaged_and_keeps_every_spike(client, db):
    monitor = _monitor(db)
    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
    run = SyntheticRun(
        monitor_id=monitor.id,
        profile_slug="voip-g711a",
        mode="continuous",
        links=["wired"],
        options={"max_rtt_ms": 300, "max_jitter_ms": 30, "max_loss_pct": 1},
        status="running",
        finished_links=[],
    )
    db.add(run)
    db.commit()
    hour = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0) - timedelta(hours=30)
    # (seconds into the hour, rtt, jitter, loss, verdict): a quiet hour with one RTT spike and two loss spikes.
    readings = [(i * 10, 20.0, 2.0, 0.0, "pass") for i in range(100)]
    readings += [(1200, 900.0, 2.0, 0.0, "fail"), (1300, 20.0, 2.0, 5.0, "fail"), (1400, 20.0, 2.0, 40.0, "fail")]
    readings += [(3600 + i * 10, 30.0, 3.0, 0.0, "pass") for i in range(10)]
    for index, (offset, rtt, jitter, loss, verdict) in enumerate(readings):
        db.add(
            SyntheticSample(
                run_id=run.id,
                link="wired",
                sample_key=f"{index}:long",
                interval_index=index,
                recorded_at=hour + timedelta(seconds=offset),
                rtt_ms=rtt,
                jitter_ms=jitter,
                loss_pct=loss,
                verdict=verdict,
                metrics={},
            )
        )
    db.commit()
    headers = login(client)

    def voice(range_):
        body = client.get(f"/api/v1/synthetic/health?monitor_id={monitor.id}&link=wired&range={range_}", headers=headers)
        assert body.status_code == 200, body.text
        return next(item for item in body.json()["types"] if item["slug"] == "voip-g711a")

    month = voice("30d")
    first, second = month["points"]
    assert datetime.fromisoformat(first["t"]) == hour
    assert first["rtt_ms"] == pytest.approx((102 * 20 + 900) / 103)
    assert first["loss_pct"] == pytest.approx(45 / 103)
    assert (first["verdict"], second["verdict"]) == ("fail", "pass")
    # The worst real report for each metric over its limit, at its own time. The smaller loss spike is not needed.
    assert [(datetime.fromisoformat(p["t"]) - hour, p["rtt_ms"], p["loss_pct"]) for p in month["peaks"]] == [
        (timedelta(seconds=1200), 900.0, 0.0),
        (timedelta(seconds=1400), 20.0, 40.0),
    ]
    assert month["latest"] == {"rtt_ms": 30.0, "jitter_ms": 3.0, "loss_pct": 0.0, "verdict": "pass"}
    # Nothing in the last day, and short ranges are still every report.
    assert voice("24h")["points"] == []
    db.add(
        SyntheticSample(
            run_id=run.id, link="wired", sample_key="now:1", interval_index=1,
            recorded_at=datetime.now(timezone.utc) - timedelta(minutes=5),
            rtt_ms=25.0, jitter_ms=1.0, loss_pct=0.0, verdict="pass", metrics={},
        )
    )
    db.commit()
    hour_view = voice("1h")
    assert [point["rtt_ms"] for point in hour_view["points"]] == [25.0]
    assert hour_view["peaks"] == []


def test_rfc3550_jitter_and_remote_desktop_rtcp_and_cross_link_diagnosis(client, db, monitor_token):
    from app.synthetic import PROFILES, metrics_from_interval

    extracted = metrics_from_interval(
        {
            "flows": [
                {
                    "rx": {"jitter_ms": 48.2, "jitter_rfc3550_ms": 6.4, "loss_pct": 0.0},
                    "rtt": {"avg_ms": 22.0, "jitter_ms": 19.5},
                    "verdict": {"pass": True},
                }
            ]
        }
    )
    assert extracted["jitter_ms"] == 6.4

    rdp = next(item for item in PROFILES if item["slug"] == "remote-desktop")
    assert "wire" not in rdp["options"]
    assert "rtcp_interval_s" not in rdp["options"]
    video = next(item for item in PROFILES if item["slug"] == "video-conference")
    assert video["options"]["wire"] == "rtp"
    assert video["options"]["video"] is True

    monitor = _monitor(db)
    # The Wired and Wi-Fi networks only exist once the monitor's Internet tests are set up.
    ensure_internet_tests(db, monitor)
    db.commit()
    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
        db.commit()
    run = SyntheticRun(
        monitor_id=monitor.id,
        profile_slug="voip-g711a",
        mode="continuous",
        links=["wired", "wireless"],
        options={},
        status="running",
        finished_links=[],
    )
    db.add(run)
    db.commit()
    now = datetime.now(timezone.utc)
    for idx in range(3):
        _post_sample(client, monitor_token, run.id, "wired", now - timedelta(seconds=30 - idx * 10), 18, 2, 0, True, idx + 1)
        _post_sample(client, monitor_token, run.id, "wireless", now - timedelta(seconds=30 - idx * 10), 45, 5, 2.5, False, idx + 1)

    headers = login(client)
    wifi_health = client.get(f"/api/v1/synthetic/health?monitor_id={monitor.id}&link=wireless", headers=headers)
    assert wifi_health.status_code == 200
    assert wifi_health.json()["diagnosis"]["cause"] == "wifi"

    summary = client.get("/api/v1/summary", headers=headers)
    assert summary.status_code == 200
    data = summary.json()
    assert data["diagnoses"][str(monitor.id)]["cause"] == "wifi"
    # Matched by the network's id: another group's tests may have left a network with the same name.
    from app.models import Network

    wifi_id = str(db.scalar(select(Network.id).where(Network.group_id == monitor.group_id, Network.slug == "wifi")))
    wifi_apps = next(c for c in data["matrix"] if c["monitor_id"] == str(monitor.id) and c["network_id"] == wifi_id and c["column"] == "apps")
    wifi_inet = next(c for c in data["matrix"] if c["monitor_id"] == str(monitor.id) and c["network_id"] == wifi_id and c["column"] == "internet")
    assert wifi_apps["cause"] == "wifi"
    assert wifi_inet["cause"] == "wifi"
    assert wifi_inet["status"] in ("degraded", "fail")



def test_agent_has_no_traffic_cap(tmp_path: Path):
    path = Path(__file__).resolve().parents[2] / "monitor" / "synthetic.py"
    if not path.is_file():
        return
    spec = importlib.util.spec_from_file_location("monitor_synthetic_budget", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))

    # No cap by the day, and none by the run: the run cap was counted across every flow together and
    # stopped all of them about every 93 minutes.
    for gone in ("DAILY_BYTES", "MAX_RUN_BYTES", "_over_budget", "_budget", "_charge", "BUDGET_PATH"):
        assert not hasattr(module, gone), gone

    # However much a flow has sent, a normal interval does not stop it.
    steady = {"interval_s": 10, "flows": [{"sent": 500, "tx_kbps": 4000}]}
    for _ in range(1000):
        assert module._over_rate(steady) is False

    # The packet-rate limit still stops a runaway sender.
    assert module._over_rate({"interval_s": 1, "flows": [{"sent": module.MAX_PPS + 1, "tx_kbps": 1}]}) is True
    assert module._over_rate({"interval_s": 0, "flows": [{"sent": 10**6}]}) is False


def test_bandwidth_collapse_diagnosed_as_root_cause_on_synthetic_health(client, db, monitor_token):
    from app.models import Network, ResultStatus, Test, TestResult

    monitor = _monitor(db)
    ensure_internet_tests(db, monitor)
    db.commit()
    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
        db.commit()

    now = datetime.now(timezone.utc)
    for slug, up_val in (("wired", 0.6), ("wifi", 0.5)):
        net = db.scalar(select(Network).where(Network.group_id == monitor.group_id, Network.slug == slug))
        speed = db.scalar(select(Test).where(Test.monitor_id == monitor.id, Test.network_id == net.id, Test.slug == "librespeed"))
        for i in range(4):
            t = now - timedelta(hours=5 - i)
            db.add(
                TestResult(
                    external_id=f"bw-base-{monitor.id.hex[:6]}-{slug}-{i}",
                    test_id=speed.id,
                    started_at=t,
                    finished_at=t + timedelta(seconds=10),
                    status=ResultStatus.ok,
                    metrics={"down_mbps": 280.0, "up_mbps": 31.0},
                )
            )
        db.add(
            TestResult(
                external_id=f"bw-drop-{monitor.id.hex[:6]}-{slug}",
                test_id=speed.id,
                started_at=now - timedelta(minutes=5),
                finished_at=now - timedelta(minutes=4),
                status=ResultStatus.degraded,
                status_reason=f"Upload {up_val} Mbps is more than 25% below the recent normal of 31.0 Mbps.",
                metrics={"down_mbps": 250.0, "up_mbps": up_val},
            )
        )

    for profile in ("voip-g711a", "video-conference"):
        run = SyntheticRun(
            monitor_id=monitor.id,
            profile_slug=profile,
            mode="continuous",
            links=["wired", "wireless"],
            options={},
            status="running",
            finished_links=[],
        )
        db.add(run)
        db.commit()
        for idx in range(3):
            _post_sample(client, monitor_token, run.id, "wired", now - timedelta(seconds=30 - idx * 10), 40, 8, 9.5, False, idx + 1)
            _post_sample(client, monitor_token, run.id, "wireless", now - timedelta(seconds=30 - idx * 10), 45, 9, 11.0, False, idx + 1)

    headers = login(client)
    res = client.get(f"/api/v1/synthetic/health?monitor_id={monitor.id}&link=wired", headers=headers)
    assert res.status_code == 200
    diag = res.json()["diagnosis"]
    assert diag is not None
    assert diag["cause"] == "bandwidth"
    assert "0.6 Mbps" in diag["summary"]
    assert "0.5 Mbps" in diag["summary"]

    summary = client.get("/api/v1/summary", headers=headers).json()
    assert summary["diagnoses"][str(monitor.id)]["cause"] == "bandwidth"
    ids = {slug: str(db.scalar(select(Network.id).where(Network.group_id == monitor.group_id, Network.slug == slug))) for slug in ("wired", "wifi")}
    wired_inet = next(c for c in summary["matrix"] if c["monitor_id"] == str(monitor.id) and c["network_id"] == ids["wired"] and c["column"] == "internet")
    wifi_inet = next(c for c in summary["matrix"] if c["monitor_id"] == str(monitor.id) and c["network_id"] == ids["wifi"] and c["column"] == "internet")
    assert wired_inet["status"] in ("degraded", "fail") and wired_inet["cause"] == "bandwidth"
    assert wifi_inet["status"] in ("degraded", "fail") and wifi_inet["cause"] == "bandwidth"


def _srtp_dirs(tmp_path, monkeypatch):
    from app.config import get_settings

    (tmp_path / "wg").mkdir()
    (tmp_path / "rtnp").mkdir()
    monkeypatch.setenv("WIREGUARD_STATE_DIR", str(tmp_path / "wg"))
    monkeypatch.setenv("RTNP_STATE_DIR", str(tmp_path / "rtnp"))
    get_settings.cache_clear()


def test_every_agent_shares_the_one_srtp_key_the_receiver_reads(tmp_path, monkeypatch):
    from uuid import uuid4

    from app.config import get_settings
    from app.wireguard_tunnel import ensure_srtp_key

    _srtp_dirs(tmp_path, monkeypatch)
    try:
        first = ensure_srtp_key(uuid4())
        assert ensure_srtp_key(uuid4()) == first
        # RTNP 0.2.1's receiver will not start with more than one key file.
        assert [item.name for item in (tmp_path / "rtnp" / "keys").iterdir()] == ["shared"]
    finally:
        # Put the environment back before clearing, so later tests do not cache these temporary folders.
        monkeypatch.undo()
        get_settings.cache_clear()


def test_a_server_with_per_agent_keys_keeps_the_oldest(tmp_path, monkeypatch):
    import os
    import secrets
    from uuid import uuid4

    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    from app.config import get_settings
    from app.wireguard_tunnel import _srtp_master, ensure_srtp_key

    _srtp_dirs(tmp_path, monkeypatch)
    try:
        master = _srtp_master(tmp_path / "wg")
        store = tmp_path / "wg" / "srtp"
        store.mkdir()
        keys = tmp_path / "rtnp" / "keys"
        keys.mkdir()
        oldest, newer = secrets.token_bytes(30), secrets.token_bytes(30)
        for index, key in enumerate((oldest, newer)):
            nonce = secrets.token_bytes(12)
            path = store / f"{uuid4()}.bin"
            path.write_bytes(nonce + AESGCM(master).encrypt(nonce, key, None))
            os.utime(path, (1_000_000 + index, 1_000_000 + index))
            (keys / path.stem).write_bytes(key)
        # The oldest key is the one a running receiver loaded, so the first agent keeps working unchanged.
        assert ensure_srtp_key(uuid4()) == oldest
        assert [item.name for item in keys.iterdir()] == ["shared"]
        assert (keys / "shared").read_bytes() == oldest
    finally:
        # Put the environment back before clearing, so later tests do not cache these temporary folders.
        monkeypatch.undo()
        get_settings.cache_clear()


def test_ulaw_voice_runs_both_ways_on_every_agent():
    """G.711 u-law sits next to A-law: the server, the Pi agent and its two-way voice rule all accept it."""
    from app.synthetic import PROFILES, VOICE_PRESETS

    ulaw = next(item for item in PROFILES if item["slug"] == "voip-g711")
    assert ulaw["options"]["rtp"] == "g711" and ulaw["options"]["bidir"] is True
    assert "voip-g711" in VOICE_PRESETS
    voice = sorted((item["position"], item["slug"]) for item in PROFILES if item["category"] == "voice")
    assert [slug for _position, slug in voice] == ["voip-g711a", "voip-g711", "voip-g729"]
    args = send_args(
        "rtnp-send",
        ulaw["options"],
        "203.0.113.10",
        control_host="10.7.0.1",
        key_file="/tmp/rtnp.key",
        srtp_key_file="/tmp/rtnp-srtp.key",
        forever=True,
    )
    assert args[args.index("--preset") + 1] == "voip-g711"
    assert "--bidir" in args

    path = Path(__file__).resolve().parents[2] / "monitor" / "synthetic.py"
    spec = importlib.util.spec_from_file_location("monitor_synthetic_ulaw", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(path.parent))
    pi = module.send_args(
        "rtnp-send", ulaw["options"], "203.0.113.10", control_host="10.7.0.1", key_file="/k", srtp_key_file="/s", forever=True
    )
    assert "--bidir" in pi and pi[pi.index("--rtp") + 1] == "g711"



def test_retired_presets_cannot_start_and_running_ones_stop(client, db):
    """G.723.1, Market data, Fortnite and Call of Duty were taken off Real-Time Application Health."""
    if db.scalar(select(User).where(User.username == "admin")) is None:
        db.add(User(username="admin", password_hash=hash_password("admin-change-me"), role=UserRole.admin, is_active=True))
        db.commit()
    monitor = _monitor(db)
    leftover = SyntheticRun(
        monitor_id=monitor.id,
        profile_slug="fortnite",
        mode="continuous",
        links=["wired"],
        options={"preset": "fortnite", "report_interval_s": 10, "max_rtt_ms": 300, "max_jitter_ms": 30, "max_loss_pct": 1},
        status="running",
        finished_links=[],
    )
    db.add(leftover)
    db.commit()
    headers = login(client)

    listed = client.get(f"/api/v1/synthetic/profiles?monitor_id={monitor.id}")
    assert listed.status_code == 200, listed.text
    db.refresh(leftover)
    assert leftover.status == "stopped"
    assert leftover.finished_at is not None

    for slug in ("voip-g723", "fortnite", "call-of-duty", "market-data"):
        manual = client.post(
            "/api/v1/synthetic/manual",
            headers=headers,
            json={"monitor_id": str(monitor.id), "profile_slug": slug, "links": ["wired"], "duration_seconds": 20, "options": {}},
        )
        assert manual.status_code == 404, manual.text
        continuous = client.put(
            "/api/v1/synthetic/continuous",
            headers=headers,
            json={"monitor_id": str(monitor.id), "profile_slug": slug, "links": ["wired"], "options": {}},
        )
        assert continuous.status_code == 404, continuous.text

    # Stored history for a retired preset can still be filtered.
    history = client.get(f"/api/v1/monitors/{monitor.id}/log?probe=rtnp:fortnite")
    assert history.status_code == 200, history.text


def test_video_conference_is_on_for_75_seconds_of_every_five_minutes(monkeypatch):
    from app.synthetic import BURSTS, burst_on

    assert BURSTS == {"video-conference": (75, 300)}
    between = datetime(2026, 11, 24, 12, 2, tzinfo=timezone.utc)
    assert not burst_on("video-conference", "continuous", between)
    assert not burst_on("video-conference", "continuous", between, "pi")
    # An Android agent older than 0.5.3 does not start video gently, so a burst (a restart every five
    # minutes) is not for it. From 0.5.3 it runs in bursts like the Pi.
    assert burst_on("video-conference", "continuous", between, "android")
    assert burst_on("video-conference", "continuous", between, "android", "0.5.2")
    assert burst_on("video-conference", "continuous", between, "android", "not a version")
    assert not burst_on("video-conference", "continuous", between, "android", "0.5.3")
    # The Android agent reports itself with a prefix, "android-0.5.3".
    assert burst_on("video-conference", "continuous", between, "android", "android-0.5.2")
    assert not burst_on("video-conference", "continuous", between, "android", "android-0.5.3")
    assert not burst_on("video-conference", "continuous", between, "android", "android-0.10.0")
    assert not burst_on("video-conference", "continuous", between, "android", "0.6.0")
    assert not burst_on("video-conference", "continuous", between, "android", "1.0")
    assert burst_on("video-conference", "continuous", between, "something-else", "9.9.9")
    # With no burst set, every check runs all the time.
    monkeypatch.delitem(BURSTS, "video-conference")
    assert burst_on("video-conference", "continuous", between)
    monkeypatch.setitem(BURSTS, "video-conference", (75, 300))

    start = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    assert burst_on("video-conference", "continuous", start)
    assert burst_on("video-conference", "continuous", start + timedelta(seconds=74))
    assert not burst_on("video-conference", "continuous", start + timedelta(seconds=75))
    assert not burst_on("video-conference", "continuous", start + timedelta(seconds=299))
    assert burst_on("video-conference", "continuous", start + timedelta(seconds=300))
    # Voice and remote desktop run all the time, and a run someone started by hand is never cut short.
    assert burst_on("voip-g711a", "continuous", start + timedelta(seconds=200))
    assert burst_on("remote-desktop", "continuous", start + timedelta(seconds=200))
    assert burst_on("video-conference", "manual", start + timedelta(seconds=200))
    assert burst_on("video-conference", "stress", start + timedelta(seconds=200))


def test_between_bursts_the_video_job_is_left_out_of_the_assignment(client, db, monitor_token, monkeypatch):
    monitor = _monitor(db)
    voice = SyntheticRun(monitor_id=monitor.id, profile_slug="voip-g711a", mode="continuous", links=["wired"], options={}, status="running", finished_links=[])
    video = SyntheticRun(monitor_id=monitor.id, profile_slug="video-conference", mode="continuous", links=["wired"], options={}, status="running", finished_links=[])
    db.add_all([voice, video])
    db.commit()
    from app.synthetic import BURSTS

    monkeypatch.setitem(BURSTS, "video-conference", (75, 300))

    def jobs_at(second: int) -> set[str]:
        moment = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc) + timedelta(seconds=second)
        monkeypatch.setattr("app.api.synthetic_routes._now", lambda: moment)
        answer = client.get("/api/v1/synthetic/assignment", headers=_headers(monitor_token))
        assert answer.status_code == 200, answer.text
        return {job["profile_slug"] for job in answer.json()["jobs"]}

    assert jobs_at(10) == {"voip-g711a", "video-conference"}
    assert jobs_at(120) == {"voip-g711a"}
    assert jobs_at(310) == {"voip-g711a", "video-conference"}


def _report(run_id, link: str, when: datetime, index: int) -> dict:
    return {
        "run_id": str(run_id),
        "link": link,
        "interval_index": index,
        "recorded_at": when.isoformat(),
        "metrics": {"type": "interval", "index": index, "flows": [{"rtt": {"avg_ms": 40, "jitter_ms": 2}, "loss_pct": 0, "verdict": {"pass": True}}]},
    }


def test_a_batch_stores_every_report_and_skips_one_for_a_run_that_is_not_the_agents(client, db, monitor_token):
    import uuid as uuid_module

    from app.models import SpeedTest

    monitor = _monitor(db)
    voice = SyntheticRun(monitor_id=monitor.id, profile_slug="voip-g711a", mode="continuous", links=["wired", "wireless"], options={}, status="running", finished_links=[])
    db.add(voice)
    db.commit()
    when = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
    body = {
        "samples": [
            _report(voice.id, "wired", when, 1),
            _report(voice.id, "wireless", when, 1),
            _report(uuid_module.uuid4(), "wired", when, 1),
            _report(voice.id, "wired", when + timedelta(seconds=10), 2),
            # The same report twice, as after a retry: kept once.
            _report(voice.id, "wired", when + timedelta(seconds=10), 2),
        ]
    }
    answer = client.post("/api/v1/synthetic/samples/batch", headers=_headers(monitor_token), json=body)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"status": "ok", "stored": 4, "speedtest": False}
    db.expire_all()
    rows = db.scalars(select(SyntheticSample).where(SyntheticSample.run_id == voice.id)).all()
    assert sorted((row.link, row.interval_index) for row in rows) == [("wired", 1), ("wired", 2), ("wireless", 1)]
    assert all(row.verdict == "pass" for row in rows)

    # With a speed test waiting, both the batch answer and the command answer say so.
    db.add(SpeedTest(monitor_id=monitor.id, link="wired", status="pending", requested_by="admin", down_seconds=15, up_seconds=15))
    db.commit()
    again = client.post("/api/v1/synthetic/samples/batch", headers=_headers(monitor_token), json={"samples": []})
    assert again.status_code == 200, again.text
    assert again.json()["speedtest"] is True
    command = client.get("/api/v1/monitors/command", headers=_headers(monitor_token))
    assert command.status_code == 200, command.text
    assert command.json()["speedtest"] is True


def test_the_path_trace_is_scheduled_every_15_minutes(db):
    from app.models import Test

    monitor = _monitor(db)
    ensure_internet_tests(db, monitor)
    db.commit()
    traces = db.scalars(select(Test).where(Test.monitor_id == monitor.id, Test.slug == "mtr-path")).all()
    assert traces and all(test.interval_seconds == 900 for test in traces)


def test_a_video_job_is_sent_how_gently_to_start(client, db, monitor_token, monkeypatch):
    from app.synthetic import VIDEO_EASE_IN_MS, with_start_options

    # Video runs in bursts on the clock. This test is about the job's options, so the burst is always on here.
    monkeypatch.setattr("app.api.synthetic_routes.burst_on", lambda *_args: True)

    assert with_start_options({"video": True, "wire": "rtp"})["video_ease_in_ms"] == VIDEO_EASE_IN_MS == 250
    # Voice has no keyframe to spread, and a value someone set is kept.
    assert "video_ease_in_ms" not in with_start_options({"rtp": "g711a", "wire": "rtp"})
    assert with_start_options({"video": True, "video_ease_in_ms": 100})["video_ease_in_ms"] == 100
    assert with_start_options(None) == {}

    monitor = _monitor(db)
    stored = {"preset": "video-conference", "wire": "rtp", "video": True, "report_interval_s": 10}
    video = SyntheticRun(monitor_id=monitor.id, profile_slug="video-conference", mode="continuous", links=["wired"], options=dict(stored), status="running", finished_links=[])
    voice = SyntheticRun(monitor_id=monitor.id, profile_slug="voip-g711a", mode="continuous", links=["wired"], options={"rtp": "g711a"}, status="running", finished_links=[])
    db.add_all([video, voice])
    db.commit()
    answer = client.get("/api/v1/synthetic/assignment", headers=_headers(monitor_token))
    assert answer.status_code == 200, answer.text
    jobs = {job["profile_slug"]: job["options"] for job in answer.json()["jobs"]}
    assert jobs["video-conference"]["video_ease_in_ms"] == 250
    assert "video_ease_in_ms" not in jobs["voip-g711a"]
    # The run itself is not rewritten: the value is added on the way out.
    db.expire_all()
    assert db.get(SyntheticRun, video.id).options == stored


def test_a_stall_says_whether_the_sender_was_transmitting():
    sending = software_finding([500, 480, None])
    assert "980 packets in 2 reports" in sending and "sender was working" in sending
    assert "fault was in the sender itself" in software_finding([0, 0])
    assert software_finding([]).startswith("No sender report was kept")
