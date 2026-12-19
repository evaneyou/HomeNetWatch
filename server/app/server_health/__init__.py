"""Samples of the HomeNetWatch server itself: CPU, memory, disk, database, and the host NIC.

The container's own /proc hides the host NIC, so production mounts the host at /host.
A missing mount falls back to this process, which is what tests and a local run use.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from app.models import ServerAdvisory, ServerDbDaily, ServerSample, ServerStorage, ServerStuck
from app.server_health.machine import (
    SAMPLE_KEEP,
    _read,
    busiest_processes,
    byte_rates,
    cpu_cores,
    cpu_counters,
    cpu_percent,
    host_proc,
    host_root,
    judge_stuck,
    largest_processes,
    list_processes,
    machine_traffic,
    memory_mb,
    read_iface,
)
from app.server_health.backups import (
    current_backups,
)
from app.server_health.packages import (
    PAYLOAD_VERSION,
    advisory_names,
    build_advisory_payload,
    fetch_newest,
    fetch_vulns,
    kernel_version,
    os_package_group,
    parse_dpkg,
    parse_dpkg_sources,
    parse_os_release,
    postgres_group,
    python_group,
)
from app.server_health.storage import (
    disk_projection,
    forecast,
    predict_bytes,
    read_database,
)

# Re-exported so callers keep importing from the package, as before the split.
from app.server_health.machine import (
    SLEEP_MINUTES as SLEEP_MINUTES,
    HOT_MINUTES as HOT_MINUTES,
    HOT_SHARE as HOT_SHARE,
    hostinfo_dir as hostinfo_dir,
    skipped_iface as skipped_iface,
    parse_net as parse_net,
    choose_iface as choose_iface,
    TRAFFIC_PERIODS as TRAFFIC_PERIODS,
    TRAFFIC_SLACK as TRAFFIC_SLACK,
    TRAFFIC_MONTH_DAYS as TRAFFIC_MONTH_DAYS,
    counter_increase as counter_increase,
    traffic_totals as traffic_totals,
    parse_stat as parse_stat,
)
from app.server_health.backups import (
    BACKUP_KINDS as BACKUP_KINDS,
    BACKUP_KEEP as BACKUP_KEEP,
    BACKUP_STALE as BACKUP_STALE,
    _BACKUP_STAMP as _BACKUP_STAMP,
    _backup_stamp as _backup_stamp,
    backup_directory as backup_directory,
    _NO_BACKUPS as _NO_BACKUPS,
    list_backups as list_backups,
    summarize_backups as summarize_backups,
)
from app.server_health.packages import (
    RISK_ORDER as RISK_ORDER,
    MAX_DETAILS as MAX_DETAILS,
    MAX_PAGES as MAX_PAGES,
    _dpkg_order as _dpkg_order,
    _dpkg_part as _dpkg_part,
    compare_versions as compare_versions,
    version_is_newer as version_is_newer,
    KERNEL_META as KERNEL_META,
    KERNEL_WRAPPERS as KERNEL_WRAPPERS,
    parse_packages as parse_packages,
    WORD_RISK as WORD_RISK,
    _CVSS3_WEIGHTS as _CVSS3_WEIGHTS,
    cvss3_score as cvss3_score,
    risk_from_number as risk_from_number,
    risk_of as risk_of,
    KERNEL_BOILERPLATE as KERNEL_BOILERPLATE,
    advisory_summary as advisory_summary,
    advisories_from_osv as advisories_from_osv,
    package_rows as package_rows,
    support_row as support_row,
    machine_arch as machine_arch,
    package_urls as package_urls,
    fetch_details as fetch_details,
    fetch_support as fetch_support,
    python_requirements as python_requirements,
    fetch_pypi_latest as fetch_pypi_latest,
)
from app.server_health.storage import (
    FORECAST_DAYS as FORECAST_DAYS,
    FORECAST_FAR_DAYS as FORECAST_FAR_DAYS,
    CATEGORIES as CATEGORIES,
    category_usage as category_usage,
    PROJECTION_DAYS as PROJECTION_DAYS,
    STORAGE_EVERY as STORAGE_EVERY,
    STORAGE_HOME_CHILDREN as STORAGE_HOME_CHILDREN,
    _du as _du,
    measure_storage as measure_storage,
    storage_due as storage_due,
    read_storage_snapshot as read_storage_snapshot,
    run_storage as run_storage,
)

log = logging.getLogger(__name__)


EASTERN = ZoneInfo("America/New_York")
DAILY_KEEP_YEARS = 2

# How long each kind of row is kept, longest first. Matches services/retention.py. Measurements keep full
# detail for 60 days, then hourly averages through 12 months and daily averages until they are deleted at 2 years.
RETENTION = [
    {"kept": "5 years", "items": ["KPI"]},
    {
        "kept": "2 years",
        "items": [
            "Test results",
            "Wi-Fi",
            "Channels",
            "Clients",
            "Synthetic samples",
            "Logs",
            "Airwave alerts",
            "Audit",
            "Speed-test results",
            "Resolved issues",
            "Daily database and disk size",
        ],
    },
    {"kept": "1 year", "items": ["Guest visits"]},
    {"kept": "90 days", "items": ["Resolved alerts"]},
    {"kept": "30 days", "items": ["Stress runs", "Speed samples", "Expired unused codes"]},
    {"kept": "7 days", "items": ["Pi health", "Traces", "Server samples"]},
]


def next_sunday_3am(after: datetime) -> datetime:
    local = after.astimezone(EASTERN)
    days = (6 - local.weekday()) % 7
    candidate = (local + timedelta(days=days)).replace(hour=3, minute=0, second=0, microsecond=0)
    if candidate <= local:
        candidate += timedelta(days=7)
    return candidate.astimezone(timezone.utc)


def check_due(now: datetime, last: Optional[datetime]) -> bool:
    if last is None:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc) >= next_sunday_3am(last)


def _mb(value: int) -> int:
    return int(value // (1024 * 1024))


def read_machine(proc: Path, root: Path, previous_cpu: Optional[tuple[int, int]]) -> dict[str, Any]:
    counters = cpu_counters(_read(proc / "stat"))
    used_mb, total_mb = memory_mb(_read(proc / "meminfo"))
    try:
        disk = shutil.disk_usage(root if root.exists() else "/")
    except OSError:
        disk = shutil.disk_usage("/")
    # proc/net follows this process, so inside the container it is the app's eth0.
    # proc/1/net is the host init process, which sees the machine's real interface.
    # The hoststat copy has no net/dev of its own: this container's /proc/net/dev is the same reading.
    own = proc / "net" / "dev"
    iface, rx, tx = read_iface(_read(own if own.is_file() else Path("/proc/net/dev")))
    host_iface, host_rx, host_tx = read_iface(_read(proc / "1" / "net" / "dev"))
    return {
        "cpu_percent": cpu_percent(previous_cpu, counters),
        "cpu_counters": counters,
        "mem_used_mb": used_mb,
        "mem_total_mb": total_mb,
        "disk_used_bytes": disk.used,
        "disk_total_bytes": disk.total,
        "disk_free_bytes": disk.free,
        "disk_used_mb": _mb(disk.used),
        "disk_total_mb": _mb(disk.total),
        "iface": iface,
        "rx_bytes": rx or 0,
        "tx_bytes": tx or 0,
        "host_iface": host_iface,
        "host_rx_bytes": host_rx,
        "host_tx_bytes": host_tx,
    }


_last_cpu: Optional[tuple[int, int]] = None


def record_sample(db: Session, now: Optional[datetime] = None, *, proc: Optional[Path] = None, root: Optional[Path] = None) -> ServerSample:
    global _last_cpu
    now = now or datetime.now(timezone.utc)
    machine = read_machine(proc or host_proc(), root or host_root(), _last_cpu)
    _last_cpu = machine["cpu_counters"]
    db_bytes, connections, _tables, _categories = read_database(db)
    sample = ServerSample(
        recorded_at=now,
        cpu_percent=machine["cpu_percent"],
        mem_used_mb=machine["mem_used_mb"],
        mem_total_mb=machine["mem_total_mb"],
        disk_used_mb=machine["disk_used_mb"],
        disk_total_mb=machine["disk_total_mb"],
        db_bytes=db_bytes,
        connections=connections,
        iface=machine["iface"],
        rx_bytes=machine["rx_bytes"],
        tx_bytes=machine["tx_bytes"],
        host_iface=machine["host_iface"],
        host_rx_bytes=machine["host_rx_bytes"],
        host_tx_bytes=machine["host_tx_bytes"],
    )
    db.add(sample)
    day = now.astimezone(timezone.utc).date()
    daily = db.get(ServerDbDaily, day)
    if daily is None:
        daily = ServerDbDaily(day=day, db_bytes=db_bytes, free_bytes=machine["disk_free_bytes"])
        db.add(daily)
    else:
        daily.db_bytes = db_bytes
        daily.free_bytes = machine["disk_free_bytes"]
    daily.disk_used_bytes = machine["disk_used_bytes"]
    daily.disk_total_bytes = machine["disk_total_bytes"]
    _store_stuck(db, list_processes(proc or host_proc()), now)
    return sample


def _store_stuck(db: Session, processes: list[dict[str, Any]], now: datetime) -> None:
    previous = {
        row.pid: {
            "state": row.state,
            "reason": row.reason,
            "first_seen": row.first_seen,
            "d_minutes": row.d_minutes,
            "hot_minutes": row.hot_minutes,
            "cpu_ticks": row.cpu_ticks,
        }
        for row in db.scalars(select(ServerStuck)).all()
    }
    try:
        clk = os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        clk = 100
    judged = judge_stuck(previous, processes, now, clk_tck=int(clk))
    db.execute(delete(ServerStuck))
    db.flush()
    for row in judged:
        db.add(ServerStuck(**row))


def refresh_advisories(
    db: Session,
    now: datetime,
    *,
    installed: dict[str, str],
    newest: dict[str, str],
    vulns: dict[str, list[dict[str, str]]],
    os_name: str,
    kernel: str,
    error: str = "",
    groups: Optional[list[dict[str, Any]]] = None,
) -> None:
    payload = build_advisory_payload(
        os_name=os_name, kernel=kernel, installed=installed, newest=newest, vulns=vulns, error=error, groups=groups
    )
    row = db.get(ServerAdvisory, 1)
    if row is None:
        db.add(ServerAdvisory(id=1, checked_at=now, payload=payload))
    else:
        row.checked_at = now
        row.payload = payload


def refresh_advisories_live(db: Session, now: datetime, *, proc: Optional[Path] = None, root: Optional[Path] = None) -> None:
    proc = proc or host_proc()
    root = root or host_root()
    release = parse_os_release(_read(root / "etc" / "os-release"))
    status = _read(root / "var" / "lib" / "dpkg" / "status")
    installed = parse_dpkg(status)
    os_name = release.get("PRETTY_NAME") or release.get("NAME") or "Linux"
    kernel = kernel_version(proc)
    error = ""
    newest: dict[str, str] = {}
    vulns: dict[str, list[dict[str, str]]] = {}
    groups: list[dict[str, Any]] = []
    today = now.astimezone(timezone.utc).date()
    cache: dict[str, dict[str, Any]] = {}
    if not installed:
        error = "The host package list could not be read."
    try:
        with httpx.Client(timeout=60, follow_redirects=True) as client:
            if installed:
                codename = release.get("VERSION_CODENAME") or ""
                version_id = release.get("VERSION_ID") or ""
                if codename:
                    newest = fetch_newest(release.get("ID", "ubuntu"), codename, client)
                if version_id:
                    ecosystem = f"Ubuntu:{version_id}:LTS" if "LTS" in os_name else f"Ubuntu:{version_id}"
                    vulns = fetch_vulns(installed, ecosystem, client, cache, advisory_names(installed, parse_dpkg_sources(status)))
            for build in (
                lambda: postgres_group(db, client, today),
                lambda: python_group(client, cache, today),
                lambda: os_package_group("Server container", Path("/"), client, cache),
            ):
                try:
                    groups.append(build())
                except Exception:
                    log.exception("software group failed")
    except httpx.HTTPError as exc:
        error = "The version check could not be finished."
        log.warning("advisory refresh failed: %s", exc)
    refresh_advisories(
        db,
        now,
        installed=installed,
        newest=newest,
        vulns=vulns,
        os_name=os_name,
        kernel=kernel,
        error=error,
        groups=groups,
    )


def maybe_refresh_advisories(db: Session, now: datetime) -> None:
    row = db.get(ServerAdvisory, 1)
    last = row.checked_at if row is not None else None
    old_format = row is not None and (row.payload or {}).get("version") != PAYLOAD_VERSION
    if old_format or check_due(now, last):
        refresh_advisories_live(db, now)


def prune(db: Session, now: datetime) -> int:
    samples = db.execute(delete(ServerSample).where(ServerSample.recorded_at < now - SAMPLE_KEEP)).rowcount or 0
    cutoff = date(now.year - DAILY_KEEP_YEARS, now.month, now.day) if now.month != 2 or now.day != 29 else date(now.year - DAILY_KEEP_YEARS, 2, 28)
    daily = db.execute(delete(ServerDbDaily).where(ServerDbDaily.day < cutoff)).rowcount or 0
    stuck = db.execute(delete(ServerStuck).where(ServerStuck.seen_at < now - timedelta(hours=1))).rowcount or 0
    return samples + daily + stuck


def _range_start(name: str, now: datetime) -> datetime:
    hours = {"1h": 1, "6h": 6, "24h": 24, "7d": 24 * 7}.get(name, 1)
    return now - timedelta(hours=hours)


PREVIEW_ADVISORIES = 3  # what a row hover shows; the details page has the rest


def source_key(title: str) -> str:
    """A URL-safe name for a software source such as "Server container"."""
    return re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-") or "source"


def _preview(row: dict[str, Any]) -> dict[str, Any]:
    """A package row with only its worst advisories, so one kernel does not send a thousand."""
    advisories = row.get("advisories") or []
    return {**row, "advisories": advisories[:PREVIEW_ADVISORIES], "advisory_count": len(advisories)}


def slim_advisories(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        **payload,
        "packages": [_preview(row) for row in payload.get("packages") or []],
        "groups": [
            {**group, "key": source_key(str(group.get("title") or "")), "packages": [_preview(row) for row in group.get("packages") or []]}
            for group in payload.get("groups") or []
        ],
    }


def package_detail(db: Session, source: str, name: str) -> Optional[dict[str, Any]]:
    """One package from the cached weekly check, with every advisory."""
    advisory = db.get(ServerAdvisory, 1)
    if advisory is None:
        return None
    payload = advisory.payload
    title = "Host"
    rows = payload.get("packages") or []
    if source != "host":
        group = next((g for g in payload.get("groups") or [] if source_key(str(g.get("title") or "")) == source), None)
        if group is None:
            return None
        title = str(group.get("title") or "")
        rows = group.get("packages") or []
    row = next((item for item in rows if item.get("name") == name), None)
    if row is None:
        return None
    return {
        "source": source,
        "source_title": title,
        "os": payload.get("os", ""),
        "kernel": payload.get("kernel", ""),
        "checked_at": advisory.checked_at,
        "package": row,
    }


def report(db: Session, range_name: str, now: Optional[datetime] = None) -> dict[str, Any]:
    now = now or datetime.now(timezone.utc)
    since = _range_start(range_name, now)
    samples = db.scalars(
        select(ServerSample).where(ServerSample.recorded_at >= since).order_by(ServerSample.recorded_at)
    ).all()
    daily_rows = db.scalars(select(ServerDbDaily).order_by(ServerDbDaily.day)).all()
    free = daily_rows[-1].free_bytes if daily_rows else 0
    cast = forecast([(row.day, row.db_bytes) for row in daily_rows], free)
    earlier = db.scalar(
        select(ServerSample).where(ServerSample.recorded_at < since).order_by(ServerSample.recorded_at.desc()).limit(1)
    )
    previous: Optional[tuple[datetime, int, int]] = (
        (earlier.recorded_at, earlier.rx_bytes, earlier.tx_bytes) if earlier is not None else None
    )
    host_previous: Optional[tuple[datetime, int, int]] = None
    if earlier is not None and earlier.host_rx_bytes is not None and earlier.host_tx_bytes is not None:
        host_previous = (earlier.recorded_at, earlier.host_rx_bytes, earlier.host_tx_bytes)
    points = []
    for sample in samples:
        rx_bps, tx_bps = byte_rates(previous, (sample.recorded_at, sample.rx_bytes, sample.tx_bytes))
        previous = (sample.recorded_at, sample.rx_bytes, sample.tx_bytes)
        host_rx_bps: Optional[float] = None
        host_tx_bps: Optional[float] = None
        if sample.host_rx_bytes is not None and sample.host_tx_bytes is not None:
            host_rx_bps, host_tx_bps = byte_rates(
                host_previous, (sample.recorded_at, sample.host_rx_bytes, sample.host_tx_bytes)
            )
            host_previous = (sample.recorded_at, sample.host_rx_bytes, sample.host_tx_bytes)
        else:
            host_previous = None
        # The same name means both readings are one interface, so the machine line would repeat the app line.
        host_iface = sample.host_iface or ""
        if host_iface == (sample.iface or ""):
            host_iface = ""
            host_rx_bps = None
            host_tx_bps = None
        points.append(
            {
                "t": sample.recorded_at,
                "cpu": sample.cpu_percent,
                "mem_used_mb": sample.mem_used_mb,
                "mem_total_mb": sample.mem_total_mb,
                "disk_used_mb": sample.disk_used_mb,
                "disk_total_mb": sample.disk_total_mb,
                "db_bytes": sample.db_bytes,
                "forecast_bytes": predict_bytes(cast, sample.recorded_at),
                "rx_bps": rx_bps,
                "tx_bps": tx_bps,
                "iface": sample.iface,
                "host_rx_bps": host_rx_bps,
                "host_tx_bps": host_tx_bps,
                "host_iface": host_iface,
                "connections": sample.connections,
            }
        )
    latest = points[-1] if points else None
    _size, connections, tables, categories = read_database(db)
    if latest is not None:
        latest = {**latest, "connections": connections}
    advisory = db.get(ServerAdvisory, 1)
    measured = db.get(ServerStorage, 1)
    tracked = db.scalars(select(ServerStuck)).all()
    stuck = [
        {
            "pid": row.pid,
            "name": row.name,
            "state": row.state,
            "reason": row.reason,
            "since": row.first_seen,
        }
        for row in sorted((row for row in tracked if row.reason), key=lambda row: row.first_seen)
    ]
    try:
        clk = os.sysconf("SC_CLK_TCK")
    except (AttributeError, ValueError, OSError):
        clk = 100
    live = list_processes(host_proc())
    processes = busiest_processes(
        {row.pid: {"name": row.name, "cpu_ticks": row.cpu_ticks, "seen_at": row.seen_at} for row in tracked},
        live,
        now,
        clk_tck=int(clk),
        cores=cpu_cores(_read(host_proc() / "stat")),
    )
    total_bytes = int(latest["mem_total_mb"]) * 1024 * 1024 if latest is not None else 0
    memory = largest_processes(live, total_bytes)
    public_cast = {key: cast[key] for key in ("ready", "growing", "full_on", "bytes_per_day", "far")}
    return {
        "latest": latest,
        "points": points,
        "tables": tables,
        "categories": categories,
        "forecast": public_cast,
        "retention": RETENTION,
        "advisories": (
            {"checked_at": advisory.checked_at, **slim_advisories(advisory.payload)} if advisory is not None else None
        ),
        "stuck": stuck,
        "processes": processes,
        "memory": memory,
        "storage": {
            "projection": disk_projection(daily_rows, now),
            "breakdown": {"checked_at": measured.checked_at, **measured.payload} if measured is not None else None,
        },
        "backups": current_backups(now),
        "traffic": machine_traffic(db, now),
    }


def run_once() -> None:
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        now = datetime.now(timezone.utc)
        record_sample(db, now)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def run_advisories() -> None:
    """The weekly check. It downloads package lists, so it runs apart from the minute sample."""
    from app.db import SessionLocal

    db = SessionLocal()
    try:
        maybe_refresh_advisories(db, datetime.now(timezone.utc))
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
