"""Dashboard reads: the summary, results, logs, metrics, issues, and Wi-Fi scans."""

from __future__ import annotations

import math
from datetime import datetime, timedelta, timezone
from typing import Annotated, NamedTuple, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import Select, desc, func, literal, or_, select, text, union_all
from sqlalchemy.orm import Session, joinedload

from app.api.rf_routes import rf_alert_severity, trusted_bssids
from app.auth import get_current_user
from app.db import get_db
from app.internet_tests import (
    explain_result,
    is_web_check,
    load_web_stability,
    log_slug_filter,
    matrix_column,
    stability_config,
)
from app.models import (
    Issue,
    IssueSeverity,
    IssueStatus,
    Monitor,
    Network,
    ResultStatus,
    RfAlert,
    SyntheticProfile,
    SyntheticRun,
    SyntheticSample,
    SystemLog,
    Test,
    TestResult,
    User,
    WifiObservation,
)
from app.schemas import (
    HealthCell,
    HomeOut,
    HopMetric,
    IssueOut,
    IssueSummary,
    MetricsPoint,
    MetricsResponse,
    ResultOut,
    ResultPage,
    SummaryResponse,
    ThroughputMbps,
    UnifiedEventOut,
    UnifiedEventPage,
    WifiObservationOut,
)
from app.services import home_correlation
from app.services.home_correlation import Home
from app.services.stability import cell_quorum, service_status
from app.synthetic import PRESETS, RETIRED_PRESETS, SOFTWARE_REASON, software_evidence

router = APIRouter(prefix="/api/v1")

def _result_to_out(r: TestResult) -> ResultOut:
    test = r.test
    return ResultOut(
        id=r.id,
        external_id=r.external_id,
        test_id=r.test_id,
        test_slug=test.slug,
        test_name=test.name,
        test_kind=test.kind.value,
        monitor_id=test.monitor_id,
        monitor_slug=test.monitor.slug,
        network_id=test.network_id,
        network_slug=test.network.slug,
        network_name=test.network.name,
        started_at=r.started_at,
        finished_at=r.finished_at,
        status=r.status.value,
        stages=r.stages or [],
        metrics=r.metrics or {},
        message=r.message,
        status_reason=r.status_reason
        or explain_result(test.kind.value, r.status.value, r.metrics, r.stages, r.message),
    )


def _fill_web_quorum(tests, latest_by_test, cell_map, cfg) -> None:
    """Web Services cell color comes from how many services are steadily bad, not one sample."""
    groups: dict[tuple, dict[str, dict[str, Test]]] = {}
    for test in tests:
        if not test.enabled:
            continue
        column = matrix_column(test.network.slug, test.slug)
        if column != "web" or not is_web_check(test.slug):
            continue
        kind, _, key = test.slug.partition("-")
        groups.setdefault((test.monitor_id, test.network_id, column), {}).setdefault(key, {})[kind] = test

    now = datetime.now(timezone.utc)
    for cell_key, services in groups.items():
        cell = cell_map.get(cell_key)
        if cell is None:
            continue
        statuses = []
        sustained_fail = False
        last_at = None
        for kinds in services.values():
            http = kinds.get("http")
            icmp = kinds.get("icmp")
            for probe in (http, icmp):
                if probe is None:
                    continue
                result = latest_by_test.get(probe.id)
                if result is not None and (last_at is None or result.started_at > last_at):
                    last_at = result.started_at
            http_status = http.stable_status if http is not None and latest_by_test.get(http.id) else None
            icmp_status = icmp.stable_status if icmp is not None and latest_by_test.get(icmp.id) else None
            stable = service_status(http_status, icmp_status)
            if stable is None:
                continue
            statuses.append(stable)
            if (
                http is not None
                and http.stable_status == ResultStatus.fail
                and http.state_since is not None
                and now - http.state_since >= timedelta(minutes=15)
            ):
                sustained_fail = True
        if not statuses:
            continue
        status, bad, total = cell_quorum(statuses, cfg, sustained_fail)
        cell.status = status
        cell.failing_tests = bad
        cell.last_test_at = last_at
        cell.quorum = {"bad": bad, "total": total}


def _fill_app_cells(db: Session, monitors: list[Monitor], networks: list[Network], cell_map: dict) -> None:
    """Real-time application health (voice, video, etc.) per link over recent samples."""
    runs = db.scalars(
        select(SyntheticRun).where(SyntheticRun.mode == "continuous", SyntheticRun.status == "running")
    ).all()
    if not runs:
        return
    net_by_slug = {(n.group_id, n.slug): n for n in networks}
    mon_by_id = {m.id: m for m in monitors}
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(minutes=15)
    rank = {"ok": 0, "degraded": 1, "fail": 2, "unknown": -1}

    for run in runs:
        monitor = mon_by_id.get(run.monitor_id)
        if monitor is None:
            continue
        for link in run.links or []:
            net_slug = "wifi" if link == "wireless" else "wired"
            network = net_by_slug.get((monitor.group_id, net_slug))
            if network is None:
                continue
            cell = cell_map.get((monitor.id, network.id, "apps"))
            if cell is None:
                continue
            rows = db.scalars(
                select(SyntheticSample)
                .where(
                    SyntheticSample.run_id == run.id,
                    SyntheticSample.link == link,
                    ~SyntheticSample.sample_key.startswith("hour:"),
                    ~SyntheticSample.sample_key.startswith("day:"),
                )
                .order_by(desc(SyntheticSample.recorded_at))
                .limit(RECENT_APP_SAMPLES)
            ).all()
            if not rows or rows[0].recorded_at < cutoff:
                continue
            # A fault that comes and goes passes on one link at the instant the page asks. Remember it.
            if sum(1 for row in rows if row.recorded_at >= cutoff and row.verdict == "fail") >= 2:
                cell.recently_bad = True
            rows = rows[:3]
            if cell.last_test_at is None or rows[0].recorded_at > cell.last_test_at:
                cell.last_test_at = rows[0].recorded_at
            fails = sum(1 for row in rows if row.verdict == "fail")
            if len(rows) >= 3 and fails == 3:
                flow_status = "fail"
            elif fails >= 2 or rows[0].verdict == "fail":
                flow_status = "degraded"
            else:
                flow_status = "ok"
            if rank[flow_status] > rank[cell.status]:
                cell.status = flow_status
            if flow_status in ("fail", "degraded"):
                cell.failing_tests += 1


# How many of a stream's newest samples (within 15 minutes) decide whether its link was bad lately.
RECENT_APP_SAMPLES = 15

# A device checks in every minute. On the dashboard it reads as offline once it has missed two check-ins and
# half of a third. It used to take five minutes, during which a device with no power still read as online.
# (The "offline" alert in app/alerts.py keeps its own, longer wait, so a server restart does not send one.)
OFFLINE_AFTER_SECONDS = 150
# A cell goes back to "no data" when its newest result is older than this many of its fastest check's intervals.
STALE_INTERVALS = 3
STALE_FLOOR_SECONDS = 180


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def went_quiet(monitor, now_utc: datetime) -> bool:
    """True when a device has not checked in for long enough to show it as offline."""
    if monitor.last_seen_at is None:
        return False
    wait = max(OFFLINE_AFTER_SECONDS, 2.5 * int(monitor.health_interval_seconds or 60))
    return now_utc - _aware(monitor.last_seen_at) > timedelta(seconds=wait)


def mark_stale(tests: list, cell_map: dict, now_utc: datetime) -> None:
    """Turn a cell whose newest result is old back to "unknown", marked stale.

    A cell shows the last result it was sent. A device that loses power sends no failures, so its last results
    are passes, and its Wi-Fi, Wired and Web rows stayed green for as long as it was off. A result older than
    three intervals of the cell's fastest check (and three minutes) is no longer shown as the current state.
    """
    fastest: dict[tuple, int] = {}
    for test in tests:
        # The trace runs far less often than the checks that decide the cell, and decides nothing itself.
        if not test.enabled or test.slug == "mtr-path":
            continue
        column = matrix_column(test.network.slug, test.slug)
        if column is None:
            continue
        key = (test.monitor_id, test.network_id, column)
        interval = int(test.interval_seconds or 60)
        fastest[key] = min(fastest.get(key, interval), interval)
    for key, interval in fastest.items():
        cell = cell_map.get(key)
        if cell is None or cell.last_test_at is None or cell.status == "unknown":
            continue
        limit = timedelta(seconds=max(STALE_FLOOR_SECONDS, STALE_INTERVALS * interval))
        if now_utc - _aware(cell.last_test_at) > limit:
            cell.status = "unknown"
            cell.stale = True
            cell.failing_tests = 0
            cell.quorum = None
            cell.cause = None


# How bad a cell is, for promoting one cell to at least another's state.
_RANK = {"ok": 0, "degraded": 1, "fail": 2, "unknown": -1}
_BAD_STATES = {"degraded", "fail"}


class _Cells(NamedTuple):
    """One agent's Internet, Web and Apps cells on each link. A link the agent lacks has None."""

    w_inet: Optional[HealthCell]
    f_inet: Optional[HealthCell]
    w_web: Optional[HealthCell]
    f_web: Optional[HealthCell]
    w_apps: Optional[HealthCell]
    f_apps: Optional[HealthCell]


_OFFLINE_TITLES = {"device": "Only this device is offline", "network": "The home network is down"}


def _blame_offline_agent(
    monitor: Monitor, cells: _Cells, diagnoses: dict[str, dict[str, str]], home: Optional[Home] = None
) -> None:
    """The agent stopped checking in: its bad cells are the agent's fault, unless its whole home went quiet."""
    w_inet, f_inet, w_web, f_web, w_apps, f_apps = cells
    bad_states = _BAD_STATES
    state = home.states[monitor.id] if home is not None else "unknown"
    cause = "wan" if state == "network" else "agent"
    diagnoses[str(monitor.id)] = {
        "cause": cause,
        "title": _OFFLINE_TITLES.get(state, "Device offline"),
        "summary": home_correlation.offline_detail(home, monitor)
        if home is not None and state in home_correlation.OFFLINE_STATES
        else "This device has stopped checking in. Check its power and its network connection.",
    }
    for cell in (w_inet, f_inet, w_web, f_web, w_apps, f_apps):
        if cell is not None and cell.status in bad_states:
            cell.cause = cause


def _blame_tunnel(monitor: Monitor, cells: _Cells, diagnoses: dict[str, dict[str, str]], now_utc: datetime) -> bool:
    """A link's measurement tunnel is down while its public web works. True when that explains the agent's cells."""
    w_inet, f_inet, w_web, f_web, w_apps, f_apps = cells
    bad_states = _BAD_STATES
    from app.services.link_correlation import tunnel_configured, tunnel_is_stale

    # Measurement tunnel down: public web on that link still works, path/apps to the server do not.
    tunnel_hit = False
    for link_name, inet, web, apps, label in (
        ("wireless", f_inet, f_web, f_apps, "Wi-Fi"),
        ("wired", w_inet, w_web, w_apps, "Wired"),
    ):
        web_ok = web is not None and web.status == "ok"
        path_or_apps_bad = (inet is not None and inet.status in bad_states) or (
            apps is not None and apps.status in bad_states
        )
        if not (
            web_ok
            and path_or_apps_bad
            and tunnel_configured(monitor, link_name)
            and tunnel_is_stale(monitor, link_name, now_utc)
        ):
            continue
        if inet is not None:
            inet.cause = "tunnel"
        if apps is not None and apps.status in bad_states:
            apps.cause = "tunnel"
        if str(monitor.id) not in diagnoses:
            diagnoses[str(monitor.id)] = {
                "cause": "tunnel",
                "title": f"{label} measurement tunnel is down",
                "summary": (
                    f"Public web on {label} still works, but the WireGuard measurement tunnel "
                    "to the server has no recent handshake. Path and app checks on that link "
                    "will fail until the tunnel is restored."
                ),
            }
        tunnel_hit = True
    return tunnel_hit


def _blame_shared_fault(
    monitor: Monitor, cells: _Cells, diagnoses: dict[str, dict[str, str]], bw_links: set[str]
) -> bool:
    """A fault both links share (cases 1a to 2): bandwidth, ISP or WAN, or the server. True when one was found."""
    w_inet, f_inet, w_web, f_web, w_apps, f_apps = cells
    rank = _RANK
    bad_states = _BAD_STATES
    both_inet_bad = (
        w_inet is not None
        and f_inet is not None
        and w_inet.status in bad_states
        and f_inet.status in bad_states
    )
    both_web_bad = (
        w_web is not None
        and f_web is not None
        and w_web.status in bad_states
        and f_web.status in bad_states
    )
    any_web_ok = (w_web is not None and w_web.status == "ok") or (
        f_web is not None and f_web.status == "ok"
    )
    # Bad on both links now, or bad on one now and on the other within the last 15 minutes. Loss that
    # comes and goes on both links is upstream, whichever link happens to pass at this instant.
    both_apps_bad = (
        w_apps is not None
        and f_apps is not None
        and (
            (w_apps.status in bad_states and (f_apps.status in bad_states or f_apps.recently_bad))
            or (f_apps.status in bad_states and w_apps.recently_bad)
        )
    )

    # Case 1a: Bandwidth collapse across both links (or one link with both apps failing) -> shared ISP bandwidth issue
    if ("wired" in bw_links and "wifi" in bw_links) or (bw_links and both_apps_bad):
        diagnoses[str(monitor.id)] = {
            "cause": "bandwidth",
            "title": "Upstream ISP bandwidth collapse",
            "summary": "Bandwidth Test throughput dropped below normal across the internet connection, starving real-time voice and video streams on both Wired and Wi-Fi.",
        }
        for cell in (w_inet, f_inet):
            if cell is not None and rank["degraded"] > rank[cell.status]:
                cell.status = "degraded"
            if cell is not None:
                cell.cause = "bandwidth"
        for cell in (w_web, f_web, w_apps, f_apps):
            if cell is not None and cell.status in bad_states:
                cell.cause = "bandwidth"
        return True

    # Case 1b: All tests failing across both Wired and Wi-Fi (ISP/WAN + Web)
    if both_inet_bad and both_web_bad:
        diagnoses[str(monitor.id)] = {
            "cause": "wan",
            "title": "ISP / WAN or upstream outage",
            "summary": "All checks across both Wired and Wi-Fi are failing simultaneously. This indicates an ISP outage, modem/router issue, or unreachable server rather than individual apps.",
        }
        for cell in (w_inet, f_inet, w_web, f_web, w_apps, f_apps):
            if cell is not None and cell.status in bad_states:
                cell.cause = "wan"
        return True

    # Case 1c: Both links have degraded/failing Apps (e.g., upstream upload starvation before next LibreSpeed run)
    # Do NOT let single-link logic blame only Wi-Fi when Wired Apps are also degraded/failing!
    if both_apps_bad:
        diagnoses[str(monitor.id)] = {
            "cause": "wan",
            "title": "Upstream ISP or shared network degradation",
            "summary": "Real-time application streams are experiencing packet loss or jitter across both Wired and Wi-Fi simultaneously, pointing to upstream ISP bandwidth or path congestion.",
        }
        for cell in (w_inet, f_inet):
            if cell is not None and rank["degraded"] > rank[cell.status]:
                cell.status = "degraded"
                if cell.failing_tests == 0:
                    cell.failing_tests = 1
            if cell is not None and cell.status in bad_states:
                cell.cause = "wan"
        for cell in (w_web, f_web, w_apps, f_apps):
            if cell is not None and cell.status in bad_states:
                cell.cause = "wan"
        return True

    # Case 2: External Web is OK, but server-targeted checks (path or synthetic apps) fail on both links
    if any_web_ok and (both_inet_bad or (both_apps_bad and not both_web_bad)):
        if both_inet_bad or (
            w_inet is not None
            and f_inet is not None
            and w_inet.status == "ok"
            and f_inet.status == "ok"
            and both_apps_bad
        ):
            diagnoses[str(monitor.id)] = {
                "cause": "server",
                "title": "Server or agent synthetic service issue",
                "summary": "External web services are reachable, but checks to the HomeNetWatch server are failing on both links. Check the server receiver or agent tunnel.",
            }
            for cell in (w_inet, f_inet, w_apps, f_apps):
                if cell is not None and cell.status in bad_states:
                    cell.cause = "server"
            return True
    return False


def _blame_single_link(monitor: Monitor, cells: _Cells, diagnoses: dict[str, dict[str, str]]) -> None:
    """Case 3: one link is bad while the other is healthy, so the bad link is the cause."""
    w_inet, f_inet, w_web, f_web, w_apps, f_apps = cells
    rank = _RANK
    bad_states = _BAD_STATES
    # Case 3: Symmetric Single-Link Degradation (Wi-Fi bad while Wired OK, or Wired bad while Wi-Fi OK)
    link_pairs = [
        ("wifi", f_inet, f_web, f_apps, w_inet, w_web, w_apps, "Local Wi-Fi network degradation", "Wi-Fi", "Wired Ethernet"),
        ("wired", w_inet, w_web, w_apps, f_inet, f_web, f_apps, "Local Wired Ethernet degradation", "Wired Ethernet", "Wi-Fi"),
    ]
    for cause_key, a_inet, a_web, a_apps, b_inet, b_web, b_apps, title, a_label, b_label in link_pairs:
        link_degraded = False
        worst_promoted = "degraded"
        # Only attribute to a single link when the sibling link has no degraded/failing checks
        if any(c is not None and c.status in bad_states for c in (b_inet, b_web, b_apps)):
            continue
        for a_cell, b_cell in ((a_web, b_web), (a_apps, b_apps)):
            if (
                a_cell is not None
                and b_cell is not None
                and a_cell.status in bad_states
                and b_cell.status == "ok"
            ):
                a_cell.cause = cause_key
                link_degraded = True
                if a_cell.status == "fail" and a_web is not None and a_apps is not None and a_web.status == "fail" and a_apps.status == "fail":
                    worst_promoted = "fail"
        if (
            a_inet is not None
            and b_inet is not None
            and a_inet.status in bad_states
            and b_inet.status == "ok"
        ):
            a_inet.cause = cause_key
            link_degraded = True

        if link_degraded:
            promoted = False
            if a_inet is not None and rank[worst_promoted] > rank[a_inet.status]:
                a_inet.status = worst_promoted
                a_inet.cause = cause_key
                a_inet.promoted = True
                promoted = True
                if a_inet.failing_tests == 0:
                    a_inet.failing_tests = 1
            elif a_inet is not None and a_inet.cause is None:
                a_inet.cause = cause_key
            if str(monitor.id) not in diagnoses:
                diagnoses[str(monitor.id)] = {
                    "cause": cause_key,
                    "title": title,
                    "summary": (
                        # The link's own path to the server passes: do not call it packet loss or latency.
                        f"Web or app checks on {a_label} are not passing while {b_label} is healthy. "
                        f"The {a_label} path to the server itself is passing."
                        if promoted
                        else f"Checks on {a_label} experienced packet loss or elevated latency while {b_label} remained healthy."
                    ),
                }


def _attribute_root_causes(
    monitors: list[Monitor],
    networks: list[Network],
    cell_map: dict[tuple[UUID, UUID, str], HealthCell],
    now_utc: datetime,
    bandwidth_bad_links: Optional[dict[UUID, set[str]]] = None,
    homes: Optional[list[Home]] = None,
) -> dict[str, dict[str, str]]:
    """Correlate Wired vs Wi-Fi, ISP Path/Bandwidth vs External Web vs Synthetic Apps, and probe check-in."""
    net_by_slug = {(n.group_id, n.slug): n for n in networks}
    diagnoses: dict[str, dict[str, str]] = {}
    home_of = {member.id: home for home in homes or [] for member in home.members}

    for monitor in monitors:
        is_offline = went_quiet(monitor, now_utc) or monitor.status.value == "offline"

        wired_net = net_by_slug.get((monitor.group_id, "wired"))
        wifi_net = net_by_slug.get((monitor.group_id, "wifi"))

        def _cell(net: Optional[Network], col: str) -> Optional[HealthCell]:
            return cell_map.get((monitor.id, net.id, col)) if net is not None else None

        cells = _Cells(
            w_inet=_cell(wired_net, "internet"),
            f_inet=_cell(wifi_net, "internet"),
            w_web=_cell(wired_net, "web"),
            f_web=_cell(wifi_net, "web"),
            w_apps=_cell(wired_net, "apps"),
            f_apps=_cell(wifi_net, "apps"),
        )
        bw_links = (bandwidth_bad_links or {}).get(monitor.id, set())

        if is_offline:
            _blame_offline_agent(monitor, cells, diagnoses, home_of.get(monitor.id))
            continue
        if _blame_tunnel(monitor, cells, diagnoses, now_utc):
            continue
        if _blame_shared_fault(monitor, cells, diagnoses, bw_links):
            continue
        _blame_single_link(monitor, cells, diagnoses)


        # Case 4: Remaining bad service cells where ISP path is OK on that link -> service fault
        for cell in (cells.w_web, cells.f_web, cells.w_apps, cells.f_apps):
            if cell is not None and cell.status in _BAD_STATES and cell.cause is None:
                cell.cause = "service"

    return diagnoses


def _device_faults(
    db: Session, homes: list[Home], cell_map: dict, networks: list[Network], diagnoses: dict, now_utc: datetime
) -> set[UUID]:
    """Reporting agents that lost Wi-Fi, or both links, while another agent at the same home still works.

    Their own cards stay red, but the home network is up, so they do not count against it.
    """
    slug_of = {network.id: network.slug for network in networks}
    # An Android agent has no path checks: its voice stream is what shows its Wi-Fi works.
    android = {m.id for home in homes for m in home.members if m.platform == "android"}
    failing: dict[UUID, set[str]] = {}
    passing: dict[UUID, set[str]] = {}
    for (monitor_id, network_id, column), cell in cell_map.items():
        slug = slug_of.get(network_id)
        if slug not in ("wired", "wifi"):
            continue
        if column == ("apps" if monitor_id in android else "internet") and cell.status == "fail":
            failing.setdefault(monitor_id, set()).add(slug)
        # The web answering over a link proves the link: what fails there is the tunnel or the server.
        elif column == "web" and cell.status in ("ok", "degraded"):
            passing.setdefault(monitor_id, set()).add(slug)
    found: set[UUID] = set()
    for home in homes:
        for monitor in home.reporting():
            down = failing.get(monitor.id, set()) - passing.get(monitor.id, set())
            if "wifi" not in down:
                continue
            link = None if "wired" in down else "wireless"
            working = home_correlation.working_neighbours(db, home, monitor, now_utc, link)
            if not working:
                continue
            found.add(monitor.id)
            seen_by = home_correlation.names(working)
            what = "connection" if link is None else "Wi-Fi connection"
            diagnoses[str(monitor.id)] = {
                "cause": "device",
                "title": f"Only this device lost its {what}",
                "summary": f"The home network is up, because {seen_by} still {'works' if len(working) == 1 else 'work'}. "
                f"The problem is this device's own {what}.",
            }
    return found


@router.get("/summary", response_model=SummaryResponse)
def summary(
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
) -> SummaryResponse:
    monitors = db.scalars(select(Monitor).order_by(Monitor.name)).all()
    networks = db.scalars(select(Network).order_by(Network.name)).all()
    tests = db.scalars(
        select(Test).options(joinedload(Test.monitor), joinedload(Test.network))
    ).all()

    # Latest result per test via correlated index lookup (avoids full test_results scan)
    test_ids = [t.id for t in tests]
    latest_by_test: dict[UUID, TestResult] = {}
    if test_ids:
        latest_id_subq = (
            select(TestResult.id)
            .where(TestResult.test_id == Test.id)
            .order_by(TestResult.started_at.desc())
            .limit(1)
            .correlate(Test)
            .scalar_subquery()
        )
        latest_results = db.scalars(
            select(TestResult).where(
                TestResult.id.in_(select(latest_id_subq).where(Test.id.in_(test_ids)))
            )
        ).all()
        latest_by_test = {r.test_id: r for r in latest_results}

    # Build matrix cells keyed by monitor × network × column.
    # The Internet network splits into Internet Service and Web Services.
    cell_map: dict[tuple[UUID, UUID, str], HealthCell] = {}
    for monitor in monitors:
        for network in networks:
            # A monitor is only ever tested on its own group's networks. A cell for another group's network
            # could never be anything but "unknown", and would sit beside the real one under the same name.
            if network.group_id != monitor.group_id:
                continue
            columns = ["internet", "web", "apps"] if network.slug in {"wan", "wired", "wifi"} else [network.slug]
            for column in columns:
                cell_map[(monitor.id, network.id, column)] = HealthCell(
                    monitor_id=monitor.id,
                    monitor_slug=monitor.slug,
                    monitor_name=monitor.name,
                    network_id=network.id,
                    network_slug=network.slug,
                    network_name=network.name,
                    column=column,
                    status="unknown",
                    last_test_at=None,
                    failing_tests=0,
                )

    rank = {"ok": 0, "degraded": 1, "fail": 2, "unknown": -1}
    bandwidth_bad_links: dict[UUID, set[str]] = {}
    for test in tests:
        if not test.enabled:
            continue
        column = matrix_column(test.network.slug, test.slug)
        if column is None:
            continue
        cell = cell_map.get((test.monitor_id, test.network_id, column))
        if cell is None or column == "web":
            continue
        result = latest_by_test.get(test.id)
        if result is None:
            continue
        status_val = (
            test.stable_status.value
            if test.slug in ("http-path", "icmp-path", "librespeed") and test.stable_status is not None
            else result.status.value
        )
        if test.slug == "librespeed" and result.status in (ResultStatus.degraded, ResultStatus.fail):
            status_val = result.status.value
        if test.slug == "librespeed" and status_val in ("degraded", "fail"):
            bandwidth_bad_links.setdefault(test.monitor_id, set()).add(test.network.slug)
        if cell.last_test_at is None or result.started_at > cell.last_test_at:
            cell.last_test_at = result.started_at
        if test.slug == "mtr-path":
            # The trace is detail for the Path View. Many hosts drop trace probes,
            # so it must not turn the Wired, Wi-Fi or Internet tile red by itself.
            continue
        if rank[status_val] > rank[cell.status]:
            cell.status = status_val
        if status_val in ("fail", "degraded"):
            cell.failing_tests += 1

    _fill_web_quorum(tests, latest_by_test, cell_map, stability_config(load_web_stability(db)))
    _fill_app_cells(db, monitors, networks, cell_map)
    now_utc = datetime.now(timezone.utc)
    mark_stale(tests, cell_map, now_utc)
    quiet = {m.id for m in monitors if went_quiet(m, now_utc) or m.status.value == "offline"}
    homes = home_correlation.homes(monitors, quiet)
    diagnoses = _attribute_root_causes(monitors, networks, cell_map, now_utc, bandwidth_bad_links, homes)
    device_faults = _device_faults(db, homes, cell_map, networks, diagnoses, now_utc)

    open_issues = db.scalars(
        select(Issue)
        .where(Issue.status == IssueStatus.open, Issue.severity != IssueSeverity.info)
        .order_by(desc(Issue.opened_at))
        .limit(20)
    ).all()
    monitor_by_id = {s.id: s for s in monitors}
    network_by_id = {n.id: n for n in networks}
    test_by_id = {t.id: t for t in tests}
    issue_summaries = []
    for i in open_issues:
        latest = latest_by_test.get(i.test_id) if i.test_id else None
        if latest is not None and latest.status.value == "ok":
            continue
        issue_summaries.append(
            IssueSummary(
                id=i.id,
                title=i.title,
                severity=i.severity.value,
                status=i.status.value,
                opened_at=i.opened_at,
                root_cause_stage=i.root_cause_stage,
                monitor_slug=monitor_by_id[i.monitor_id].slug if i.monitor_id and i.monitor_id in monitor_by_id else None,
                monitor_name=monitor_by_id[i.monitor_id].name if i.monitor_id and i.monitor_id in monitor_by_id else None,
                network_slug=network_by_id[i.network_id].slug
                if i.network_id and i.network_id in network_by_id
                else None,
                network_name=network_by_id[i.network_id].name
                if i.network_id and i.network_id in network_by_id
                else None,
                test_name=test_by_id[i.test_id].name if i.test_id and i.test_id in test_by_id else None,
            )
        )

    return SummaryResponse(
        generated_at=now_utc,
        matrix=list(cell_map.values()),
        open_issues=issue_summaries,
        diagnoses=diagnoses,
        homes=[
            HomeOut(
                status=home.status,
                agents={str(member.id): home.states[member.id] for member in home.members},
                device_faults=[str(member.id) for member in home.members if member.id in device_faults],
            )
            for home in homes
        ],
        monitors=[
            {
                "id": str(s.id),
                "slug": s.slug,
                "name": s.name,
                "platform": s.platform,
                "status": "offline" if went_quiet(s, now_utc) else s.status.value,
                "location_label": s.location_label,
                "region": s.region,
                "last_seen_at": s.last_seen_at.isoformat() if s.last_seen_at else None,
            }
            for s in monitors
        ],
        networks=[
            {"id": str(n.id), "slug": n.slug, "name": n.name, "kind": n.kind.value} for n in networks
        ],
    )


@router.get("/results", response_model=list[ResultOut])
def results(
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
    monitor_id: Optional[UUID] = None,
    network_id: Optional[UUID] = None,
    test_id: Optional[UUID] = None,
    status_filter: Optional[str] = Query(None, alias="status"),
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    limit: int = Query(100, ge=1, le=500),
) -> list[ResultOut]:
    stmt: Select[tuple[TestResult]] = (
        select(TestResult)
        .join(Test)
        .options(
            joinedload(TestResult.test).joinedload(Test.monitor),
            joinedload(TestResult.test).joinedload(Test.network),
        )
        .order_by(desc(TestResult.started_at))
        .limit(limit)
    )
    if monitor_id:
        stmt = stmt.where(Test.monitor_id == monitor_id)
    if network_id:
        stmt = stmt.where(Test.network_id == network_id)
    if test_id:
        stmt = stmt.where(TestResult.test_id == test_id)
    if status_filter:
        try:
            stmt = stmt.where(TestResult.status == ResultStatus(status_filter))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid status") from exc
    if since:
        stmt = stmt.where(TestResult.started_at >= since)
    if until:
        stmt = stmt.where(TestResult.started_at <= until)

    rows = db.scalars(stmt).unique().all()
    return [_result_to_out(r) for r in rows]


_LOG_LINK = {"wired": ("wired", "Wired"), "wireless": ("wifi", "Wi-Fi")}


def _synthetic_slug(probe: str) -> Optional[str]:
    """'' for every application probe, a slug for one, or None when this is not that filter."""
    if probe == "rtnp":
        return ""
    if not probe.startswith("rtnp:"):
        return None
    slug = probe[5:]
    if slug not in PRESETS and slug not in RETIRED_PRESETS:
        raise ValueError("Invalid probe filter")
    return slug


def _sample_rows(monitor_id: UUID, slug: str):
    stmt = (
        select(SyntheticSample)
        .join(SyntheticRun, SyntheticSample.run_id == SyntheticRun.id)
        .where(
            SyntheticRun.monitor_id == monitor_id,
            SyntheticRun.mode != "stress",
            ~SyntheticSample.sample_key.startswith("hour:"),
            ~SyntheticSample.sample_key.startswith("day:"),
        )
        .options(joinedload(SyntheticSample.run))
    )
    if slug:
        stmt = stmt.where(SyntheticRun.profile_slug == slug)
    return stmt


def _profile_names(db: Session, slugs: set[str]) -> dict[str, str]:
    if not slugs:
        return {}
    rows = db.scalars(select(SyntheticProfile).where(SyntheticProfile.slug.in_(slugs))).all()
    return {row.slug: row.name for row in rows}


def _synthetic_out(sample: SyntheticSample, monitor: Monitor, names: dict[str, str]) -> ResultOut:
    network_slug, network_name = _LOG_LINK.get(sample.link, (sample.link, sample.link))
    if sample.verdict == "pass":
        status, reason = "ok", "Within the round-trip, jitter, and loss limits."
    elif sample.verdict == "software":
        status, reason = "software", SOFTWARE_REASON
    elif sample.verdict == "fail":
        status, reason = "fail", "Outside the round-trip, jitter, or loss limit."
    else:
        status, reason = "unknown", None
    metrics = {
        key: value
        for key, value in (
            ("rtt_ms", sample.rtt_ms),
            ("jitter_ms", sample.jitter_ms),
            ("loss_pct", sample.loss_pct),
        )
        if value is not None
    }
    slug = sample.run.profile_slug
    return ResultOut(
        id=sample.id,
        external_id=sample.sample_key,
        test_id=sample.run_id,
        test_slug=slug,
        test_name=names.get(slug, slug),
        test_kind="rtnp",
        monitor_id=monitor.id,
        monitor_slug=monitor.slug,
        network_id=monitor.id,
        network_slug=network_slug,
        network_name=network_name,
        started_at=sample.recorded_at,
        finished_at=sample.recorded_at,
        status=status,
        stages=[],
        metrics=metrics,
        status_reason=reason,
    )


def _synthetic_page(db: Session, monitor: Monitor, slug: str, offset: int, limit: int) -> ResultPage:
    filters = [
        SyntheticRun.monitor_id == monitor.id,
        SyntheticRun.mode != "stress",
        ~SyntheticSample.sample_key.startswith("hour:"),
        ~SyntheticSample.sample_key.startswith("day:"),
    ]
    if slug:
        filters.append(SyntheticRun.profile_slug == slug)
    total = db.scalar(
        select(func.count(SyntheticSample.id))
        .join(SyntheticRun, SyntheticSample.run_id == SyntheticRun.id)
        .where(*filters)
    ) or 0
    rows = db.scalars(
        _sample_rows(monitor.id, slug)
        .order_by(desc(SyntheticSample.recorded_at), desc(SyntheticSample.id))
        .offset(offset)
        .limit(limit)
    ).unique().all()
    names = _profile_names(db, {row.run.profile_slug for row in rows})
    return ResultPage(
        total=total,
        offset=offset,
        limit=limit,
        items=[_synthetic_out(row, monitor, names) for row in rows],
    )


def _rf_alert_out(alert: RfAlert, monitor: Monitor, trusted: set[str]) -> ResultOut:
    sev = rf_alert_severity(alert.alert_type, alert.bssid, trusted)
    if sev == "critical":
        status = "fail"
    elif sev == "warning":
        status = "degraded"
    else:
        status = "info"
    label = f"Airwave {alert.alert_type}" + (f" ({alert.bssid})" if alert.bssid else "")
    return ResultOut(
        id=alert.id,
        external_id=alert.dedupe_key,
        test_id=monitor.id,
        test_slug=f"airwave:{alert.alert_type.lower()}",
        test_name=label,
        test_kind="airwave",
        monitor_id=monitor.id,
        monitor_slug=monitor.slug,
        network_id=monitor.id,
        network_slug="wifi",
        network_name="Wi-Fi",
        started_at=alert.observed_at,
        finished_at=alert.observed_at,
        status=status,
        stages=[],
        metrics={},
        message=alert.text,
        status_reason=alert.text,
    )


def _airwave_page(db: Session, monitor: Monitor, offset: int, limit: int) -> ResultPage:
    total = db.scalar(select(func.count(RfAlert.id)).where(RfAlert.monitor_id == monitor.id)) or 0
    rows = db.scalars(
        select(RfAlert)
        .where(RfAlert.monitor_id == monitor.id)
        .order_by(desc(RfAlert.observed_at), desc(RfAlert.id))
        .offset(offset)
        .limit(limit)
    ).all()
    trusted = trusted_bssids(db, monitor.id)
    return ResultPage(
        total=total,
        offset=offset,
        limit=limit,
        items=[_rf_alert_out(row, monitor, trusted) for row in rows],
    )


def _system_log_out(row: SystemLog, monitor: Monitor) -> ResultOut:
    sev = (row.severity or "info").lower()
    if sev == "critical":
        status = "fail"
    elif sev == "warning":
        status = "degraded"
    else:
        status = "info"
    source_label = "Agent" if row.source == "agent" else "Server"
    name = f"{source_label} {row.subsystem}"
    network_slug, network_name = "wan", source_label
    if row.subsystem == home_correlation.LOG_SUBSYSTEM:
        # Say what the line is about: this device being off is not the home network being down.
        state = (row.detail or {}).get("state")
        status = {"reporting": "online", "network": "network_down"}.get(state, "offline")
        name = "Home network" if state == "network" else "Device status"
        network_slug, network_name = "home", "Home" if state == "network" else "Device"
    return ResultOut(
        id=row.id,
        external_id=f"syslog-{row.id}",
        test_id=monitor.id,
        test_slug=f"system:{row.subsystem}",
        test_name=name,
        test_kind="system",
        monitor_id=monitor.id,
        monitor_slug=monitor.slug,
        network_id=monitor.id,
        network_slug=network_slug,
        network_name=network_name,
        started_at=row.recorded_at,
        finished_at=row.recorded_at,
        status=status,
        stages=[],
        metrics={},
        message=row.message,
        status_reason=row.message,
    )


def _system_log_page(db: Session, monitor: Monitor, offset: int, limit: int) -> ResultPage:
    cond = or_(SystemLog.monitor_id == monitor.id, SystemLog.monitor_id.is_(None))
    total = db.scalar(select(func.count(SystemLog.id)).where(cond)) or 0
    rows = db.scalars(
        select(SystemLog)
        .where(cond)
        .order_by(desc(SystemLog.recorded_at), desc(SystemLog.id))
        .offset(offset)
        .limit(limit)
    ).all()
    return ResultPage(
        total=total,
        offset=offset,
        limit=limit,
        items=[_system_log_out(row, monitor) for row in rows],
    )


def _merged_page(db: Session, monitor: Monitor, offset: int, limit: int) -> ResultPage:
    tests = (
        select(
            TestResult.started_at.label("at"),
            TestResult.id.label("row_id"),
            literal("test").label("src"),
        )
        .join(Test, TestResult.test_id == Test.id)
        .where(Test.monitor_id == monitor.id)
    )
    samples = (
        select(
            SyntheticSample.recorded_at.label("at"),
            SyntheticSample.id.label("row_id"),
            literal("sample").label("src"),
        )
        .join(SyntheticRun, SyntheticSample.run_id == SyntheticRun.id)
        .where(
            SyntheticRun.monitor_id == monitor.id,
            SyntheticRun.mode != "stress",
            ~SyntheticSample.sample_key.startswith("hour:"),
            ~SyntheticSample.sample_key.startswith("day:"),
        )
    )
    airwaves = (
        select(
            RfAlert.observed_at.label("at"),
            RfAlert.id.label("row_id"),
            literal("airwave").label("src"),
        )
        .where(RfAlert.monitor_id == monitor.id)
    )
    syslogs = (
        select(
            SystemLog.recorded_at.label("at"),
            SystemLog.id.label("row_id"),
            literal("syslog").label("src"),
        )
        .where(or_(SystemLog.monitor_id == monitor.id, SystemLog.monitor_id.is_(None)))
    )
    merged = union_all(tests, samples, airwaves, syslogs).subquery()
    total = db.scalar(select(func.count()).select_from(merged)) or 0
    picked = db.execute(
        select(merged.c.row_id, merged.c.src)
        .order_by(desc(merged.c.at), desc(merged.c.row_id))
        .offset(offset)
        .limit(limit)
    ).all()
    test_ids = [row_id for row_id, src in picked if src == "test"]
    sample_ids = [row_id for row_id, src in picked if src == "sample"]
    airwave_ids = [row_id for row_id, src in picked if src == "airwave"]
    syslog_ids = [row_id for row_id, src in picked if src == "syslog"]
    test_rows = {}
    if test_ids:
        test_rows = {
            row.id: row
            for row in db.scalars(
                select(TestResult)
                .where(TestResult.id.in_(test_ids))
                .options(
                    joinedload(TestResult.test).joinedload(Test.monitor),
                    joinedload(TestResult.test).joinedload(Test.network),
                )
            ).unique().all()
        }
    sample_rows = {}
    if sample_ids:
        sample_rows = {
            row.id: row
            for row in db.scalars(
                select(SyntheticSample)
                .where(SyntheticSample.id.in_(sample_ids))
                .options(joinedload(SyntheticSample.run))
            ).unique().all()
        }
    airwave_rows = {}
    if airwave_ids:
        airwave_rows = {
            row.id: row
            for row in db.scalars(
                select(RfAlert).where(RfAlert.id.in_(airwave_ids))
            ).all()
        }
    syslog_rows = {}
    if syslog_ids:
        syslog_rows = {
            row.id: row
            for row in db.scalars(
                select(SystemLog).where(SystemLog.id.in_(syslog_ids))
            ).all()
        }
    names = _profile_names(db, {row.run.profile_slug for row in sample_rows.values()})
    trusted = trusted_bssids(db, monitor.id) if airwave_rows else set()
    items = []
    for row_id, src in picked:
        if src == "test" and row_id in test_rows:
            items.append(_result_to_out(test_rows[row_id]))
        elif src == "sample" and row_id in sample_rows:
            items.append(_synthetic_out(sample_rows[row_id], monitor, names))
        elif src == "airwave" and row_id in airwave_rows:
            items.append(_rf_alert_out(airwave_rows[row_id], monitor, trusted))
        elif src == "syslog" and row_id in syslog_rows:
            items.append(_system_log_out(syslog_rows[row_id], monitor))
    return ResultPage(total=total, offset=offset, limit=limit, items=items)


@router.get("/monitors/{monitor_id}/log", response_model=ResultPage)
def monitor_log(
    monitor_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    probe: str = Query("all"),
) -> ResultPage:
    monitor = db.get(Monitor, monitor_id)
    if monitor is None:
        raise HTTPException(status_code=404, detail="Remote agent not found")
    if probe == "airwave":
        return _airwave_page(db, monitor, offset, limit)
    if probe == "system":
        return _system_log_page(db, monitor, offset, limit)
    try:
        synthetic = _synthetic_slug(probe)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid probe filter") from exc
    if synthetic is not None:
        return _synthetic_page(db, monitor, synthetic, offset, limit)
    if probe in ("", "all"):
        return _merged_page(db, monitor, offset, limit)
    try:
        probe_filter = log_slug_filter(probe)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Invalid probe filter") from exc
    count_stmt = (
        select(func.count(TestResult.id))
        .select_from(TestResult)
        .join(Test)
        .where(Test.monitor_id == monitor_id)
    )
    rows_stmt = (
        select(TestResult)
        .join(Test)
        .where(Test.monitor_id == monitor_id)
        .options(
            joinedload(TestResult.test).joinedload(Test.monitor),
            joinedload(TestResult.test).joinedload(Test.network),
        )
        .order_by(desc(TestResult.started_at), desc(TestResult.id))
    )
    if probe_filter is not None:
        count_stmt = count_stmt.where(probe_filter)
        rows_stmt = rows_stmt.where(probe_filter)
    total = db.scalar(count_stmt) or 0
    rows = db.scalars(rows_stmt.offset(offset).limit(limit)).unique().all()
    return ResultPage(total=total, offset=offset, limit=limit, items=[_result_to_out(r) for r in rows])


@router.get("/logs/unified", response_model=UnifiedEventPage)
def unified_logs(
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
    monitor_id: Optional[UUID] = None,
    category: Optional[str] = None,
    severity: Optional[str] = None,
    since: Optional[datetime] = None,
    until: Optional[datetime] = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
) -> UnifiedEventPage:
    """Query the unified timeline view across all telemetry, alerts, issues, and system logs."""
    clauses: list[str] = []
    params: dict[str, object] = {"offset": offset, "limit": limit}
    if monitor_id is not None:
        clauses.append("(monitor_id = :monitor_id OR monitor_id IS NULL)")
        params["monitor_id"] = monitor_id
    if category:
        clauses.append("category = :category")
        params["category"] = category
    if severity:
        clauses.append("severity = :severity")
        params["severity"] = severity
    if since is not None:
        clauses.append("recorded_at >= :since")
        params["since"] = since
    if until is not None:
        clauses.append("recorded_at <= :until")
        params["until"] = until
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    total = int(db.execute(text(f"SELECT count(*) FROM v_unified_events {where_sql}"), params).scalar() or 0)
    rows = db.execute(
        text(
            f"""
            SELECT recorded_at, event_id, monitor_id, monitor_slug, monitor_name,
                   category, subsystem, network, severity, title, message,
                   rtt_ms, jitter_ms, loss_pct, down_mbps, up_mbps, metadata
            FROM v_unified_events
            {where_sql}
            ORDER BY recorded_at DESC, event_id DESC
            OFFSET :offset LIMIT :limit
            """
        ),
        params,
    ).mappings().all()
    return UnifiedEventPage(
        total=total,
        offset=offset,
        limit=limit,
        items=[UnifiedEventOut(**dict(row)) for row in rows],
    )


def _metric_float(metrics: Optional[dict], key: str) -> Optional[float]:
    value = (metrics or {}).get(key)
    if isinstance(value, (int, float)):
        return float(value)
    return None


def _metric_hops(metrics: Optional[dict]) -> list[HopMetric]:
    hops: list[HopMetric] = []
    for item in (metrics or {}).get("hops") or []:
        if not isinstance(item, dict):
            continue
        try:
            hops.append(
                HopMetric(
                    hop=int(item["hop"]),
                    host=str(item["host"]),
                    loss_pct=float(item["loss_pct"]),
                    best_ms=float(item["best_ms"]),
                    avg_ms=float(item["avg_ms"]),
                    worst_ms=float(item["worst_ms"]),
                )
            )
        except (KeyError, TypeError, ValueError):
            continue
    return hops


def _metric_throughput(metrics: Optional[dict]) -> Optional[ThroughputMbps]:
    raw = metrics or {}
    nested = raw.get("throughput_mbps") if isinstance(raw.get("throughput_mbps"), dict) else {}
    upload = nested.get("upload", raw.get("up_mbps"))
    download = nested.get("download", raw.get("down_mbps"))
    if not isinstance(upload, (int, float)) and not isinstance(download, (int, float)):
        return None
    return ThroughputMbps(
        upload=float(upload) if isinstance(upload, (int, float)) else None,
        download=float(download) if isinstance(download, (int, float)) else None,
    )


_MAX_METRIC_POINTS = 720


def _bounded_metric_rows(db: Session, test_id: UUID, since: datetime) -> list[TestResult]:
    """Evenly spaced samples once a range would pull in more than the chart can show.

    A month of checks is tens of thousands of rows, and each row carries its hop list.
    """
    window = (TestResult.test_id == test_id, TestResult.started_at >= since)
    total = db.scalar(select(func.count()).select_from(TestResult).where(*window)) or 0
    if total <= _MAX_METRIC_POINTS:
        return list(
            db.scalars(select(TestResult).where(*window).order_by(TestResult.started_at)).all()
        )
    step = max(1, math.ceil(total / _MAX_METRIC_POINTS))
    numbered = (
        select(
            TestResult.id.label("id"),
            func.row_number().over(order_by=TestResult.started_at).label("n"),
        )
        .where(*window)
        .subquery()
    )
    chosen = select(numbered.c.id).where(or_((numbered.c.n - 1) % step == 0, numbered.c.n == total))
    return list(
        db.scalars(select(TestResult).where(TestResult.id.in_(chosen)).order_by(TestResult.started_at)).all()
    )


@router.get("/metrics", response_model=MetricsResponse)
def metrics(
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
    test_id: UUID = Query(...),
    range: str = Query("1h", pattern="^(1h|3h|6h|8h|12h|24h|7d|30d)$"),
) -> MetricsResponse:
    delta = {
        "1h": timedelta(hours=1),
        "3h": timedelta(hours=3),
        "6h": timedelta(hours=6),
        "8h": timedelta(hours=8),
        "12h": timedelta(hours=12),
        "24h": timedelta(hours=24),
        "7d": timedelta(days=7),
        "30d": timedelta(days=30),
    }[range]
    since = datetime.now(timezone.utc) - delta
    test = db.get(Test, test_id)
    if test is None:
        raise HTTPException(status_code=404, detail="Test not found")

    rows = _bounded_metric_rows(db, test_id, since)

    points = [
        MetricsPoint(
            t=r.started_at,
            status=r.status.value,
            rtt_ms=_metric_float(r.metrics, "rtt_ms"),
            loss_pct=_metric_float(r.metrics, "loss_pct"),
            jitter_ms=_metric_float(r.metrics, "jitter_ms"),
            up_mbps=_metric_float(r.metrics, "up_mbps"),
            down_mbps=_metric_float(r.metrics, "down_mbps"),
            hops=_metric_hops(r.metrics),
            throughput_mbps=_metric_throughput(r.metrics),
            stages=r.stages or [],
        )
        for r in rows
    ]
    return MetricsResponse(test_id=test.id, test_slug=test.slug, points=points)


@router.get("/issues", response_model=list[IssueOut])
def list_issues(
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
    status_filter: Optional[str] = Query(None, alias="status"),
) -> list[IssueOut]:
    stmt = select(Issue).order_by(desc(Issue.opened_at))
    if status_filter:
        try:
            stmt = stmt.where(Issue.status == IssueStatus(status_filter))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Invalid status") from exc
    issues = db.scalars(stmt).all()
    return [_issue_to_out(db, i, include_failures=False) for i in issues]


@router.get("/issues/{issue_id}", response_model=IssueOut)
def get_issue(
    issue_id: UUID,
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
) -> IssueOut:
    issue = db.get(Issue, issue_id)
    if issue is None:
        raise HTTPException(status_code=404, detail="Issue not found")
    return _issue_to_out(db, issue, include_failures=True)


@router.get("/wifi-scans", response_model=list[WifiObservationOut])
def wifi_scans(
    db: Annotated[Session, Depends(get_db)],
    _user: Annotated[User, Depends(get_current_user)],
    monitor_id: UUID = Query(...),
    range: str = Query("1h", pattern="^(1h|24h|7d)$"),
) -> list[WifiObservationOut]:
    delta = {"1h": timedelta(hours=1), "24h": timedelta(hours=24), "7d": timedelta(days=7)}[range]
    since = datetime.now(timezone.utc) - delta
    if db.get(Monitor, monitor_id) is None:
        raise HTTPException(status_code=404, detail="Remote agent not found")
    rows = db.scalars(
        select(WifiObservation)
        .where(WifiObservation.monitor_id == monitor_id, WifiObservation.scanned_at >= since)
        .order_by(WifiObservation.scanned_at)
    ).all()
    return [
        WifiObservationOut(
            scanned_at=row.scanned_at,
            ssid=row.ssid,
            bssid=row.bssid,
            vendor=row.vendor,
            band=row.band,
            channel=row.channel,
            channel_width=row.channel_width,
            rssi_dbm=row.rssi_dbm,
            noise_dbm=row.noise_dbm,
            security=row.security,
            phy=row.phy,
            max_link_rate_mbps=row.max_link_rate_mbps,
        )
        for row in rows
    ]

def _issue_to_out(db: Session, issue: Issue, include_failures: bool) -> IssueOut:
    monitor = db.get(Monitor, issue.monitor_id) if issue.monitor_id else None
    network = db.get(Network, issue.network_id) if issue.network_id else None
    test = db.get(Test, issue.test_id) if issue.test_id else None
    failures: list[ResultOut] = []
    if include_failures and issue.test_id:
        rows = db.scalars(
            select(TestResult)
            .where(
                TestResult.test_id == issue.test_id,
                TestResult.status.in_([ResultStatus.fail, ResultStatus.degraded]),
            )
            .options(
                joinedload(TestResult.test).joinedload(Test.monitor),
                joinedload(TestResult.test).joinedload(Test.network),
            )
            .order_by(desc(TestResult.started_at))
            .limit(10)
        ).unique().all()
        failures = [_result_to_out(r) for r in rows]

    return IssueOut(
        id=issue.id,
        title=issue.title,
        summary=issue.summary,
        severity=issue.severity.value,
        status=issue.status.value,
        root_cause_stage=issue.root_cause_stage,
        opened_at=issue.opened_at,
        resolved_at=issue.resolved_at,
        monitor_id=issue.monitor_id,
        monitor_slug=monitor.slug if monitor else None,
        network_id=issue.network_id,
        network_slug=network.slug if network else None,
        test_id=issue.test_id,
        test_slug=test.slug if test else None,
        recent_failures=failures,
        evidence=software_evidence(db, issue) if include_failures else None,
    )
