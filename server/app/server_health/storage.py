"""Database size, disk use and where both are heading."""

from __future__ import annotations

import json
import logging
import shutil
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import text
from sqlalchemy.orm import Session

from app.models import ServerDbDaily, ServerStorage
from app.server_health.machine import (
    host_root,
    hostinfo_dir,
)

log = logging.getLogger("app.server_health")  # one logger name for the whole package, as before the split


FORECAST_DAYS = 7
FORECAST_FAR_DAYS = 365

# What the database holds, in the order the Database tab shows it. Tables not listed
# fall into "Settings and accounts".
CATEGORIES = [
    {"key": "tests", "title": "Test results", "tables": ["test_results"]},
    {"key": "wifi", "title": "Wi-Fi observations", "tables": ["wifi_observations"]},
    {"key": "synthetic", "title": "Synthetic traffic", "tables": ["synthetic_samples", "synthetic_runs", "synthetic_profiles"]},
    {"key": "airwaves", "title": "Airwaves", "tables": ["rf_channel_stats", "rf_clients", "rf_alerts", "ap_inventory"]},
    {"key": "health", "title": "Pi health", "tables": ["monitor_health", "enrollment_checkins"]},
    {"key": "kpi", "title": "KPI", "tables": ["kpi_hourly", "kpi_daily"]},
    {"key": "server", "title": "Server health", "tables": ["server_samples", "server_advisories", "server_db_daily", "server_storage", "server_stuck"]},
    {"key": "speed", "title": "Speed tests", "tables": ["speed_tests", "speed_samples"]},
    {"key": "alerts", "title": "Alerts and issues", "tables": ["alert_events", "issues"]},
    {"key": "logs", "title": "Logs and audit", "tables": ["system_logs", "audit_events", "adhoc_traces"]},
    {"key": "settings", "title": "Settings and accounts", "tables": []},
]


def forecast(daily: list[tuple[date, int]], free_bytes: int) -> dict[str, Any]:
    """When a straight fit of daily database size would use up the free disk."""
    if len(daily) < FORECAST_DAYS:
        return {"ready": False, "growing": False, "full_on": None, "bytes_per_day": None, "far": False}
    origin = daily[0][0].toordinal()
    xs = [day.toordinal() - origin for day, _size in daily]
    ys = [size for _day, size in daily]
    mean_x = sum(xs) / len(xs)
    mean_y = sum(ys) / len(ys)
    spread = sum((x - mean_x) ** 2 for x in xs)
    if spread <= 0:
        return {"ready": True, "growing": False, "full_on": None, "bytes_per_day": 0, "far": False}
    slope = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys)) / spread
    if slope <= 0:
        return {"ready": True, "growing": False, "full_on": None, "bytes_per_day": round(slope), "far": False}
    intercept = mean_y - slope * mean_x
    target = ys[-1] + max(0, free_bytes)
    full_x = (target - intercept) / slope
    days_ahead = full_x - xs[-1]
    far = days_ahead > FORECAST_FAR_DAYS
    full_on = None
    if 0 <= days_ahead <= 365 * 200:
        full_on = (daily[-1][0] + timedelta(days=int(round(days_ahead)))).isoformat()
    return {
        "ready": True,
        "growing": True,
        "full_on": full_on,
        "bytes_per_day": round(slope),
        "far": far,
        "origin": daily[0][0].isoformat(),
        "intercept": intercept,
        "slope": slope,
    }


def predict_bytes(cast: dict[str, Any], when: datetime) -> Optional[float]:
    if not cast.get("growing"):
        return None
    origin = date.fromisoformat(cast["origin"]).toordinal()
    moment = when.astimezone(timezone.utc).date().toordinal() - origin
    return cast["intercept"] + cast["slope"] * moment


def read_database(db: Session) -> tuple[int, int, list[dict[str, Any]], list[dict[str, Any]]]:
    size = int(db.execute(text("SELECT pg_database_size(current_database())")).scalar() or 0)
    connections = int(
        db.execute(text("SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()")).scalar() or 0
    )
    rows = db.execute(
        text(
            """
            SELECT c.relname, pg_total_relation_size(c.oid)
            FROM pg_class c
            JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = 'public' AND c.relkind = 'r'
            ORDER BY pg_total_relation_size(c.oid) DESC
            """
        )
    ).all()
    tables = [{"name": name, "bytes": int(amount)} for name, amount in rows]
    return size, connections, tables[:5], category_usage(tables)


def category_usage(tables: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """How much of the database each kind of data uses, largest first."""
    by_table = {table["name"]: table["bytes"] for table in tables}
    claimed: set[str] = set()
    groups = []
    for category in CATEGORIES:
        names = category["tables"]
        claimed.update(names)
        children = [{"name": name, "bytes": by_table.get(name, 0)} for name in names]
        children = [child for child in children if child["bytes"] > 0]
        children.sort(key=lambda child: -child["bytes"])
        groups.append({"key": category["key"], "title": category["title"], "bytes": sum(child["bytes"] for child in children), "children": children})
    leftover = [{"name": name, "bytes": amount} for name, amount in by_table.items() if name not in claimed and amount > 0]
    leftover.sort(key=lambda child: -child["bytes"])
    settings = groups[-1]
    settings["children"].extend(leftover)
    settings["bytes"] += sum(child["bytes"] for child in leftover)
    groups = [group for group in groups if group["bytes"] > 0]
    groups.sort(key=lambda group: -group["bytes"])
    return groups


PROJECTION_DAYS = 365  # how far ahead the storage line is drawn when the disk is not about to fill
STORAGE_EVERY = timedelta(hours=6)
STORAGE_HOME_CHILDREN = 3


def disk_projection(rows: list[ServerDbDaily], now: datetime) -> dict[str, Any]:
    """Where used disk is heading, from a straight fit of the daily readings."""
    readings = [(row.day, row.disk_used_bytes, row.disk_total_bytes) for row in rows if row.disk_used_bytes and row.disk_total_bytes]
    empty = {"ready": False, "growing": False, "bytes_per_day": None, "full_on": None, "far": False, "line": []}
    if len(readings) < FORECAST_DAYS:
        return empty
    free = max(0, readings[-1][2] - readings[-1][1])
    cast = forecast([(day, used) for day, used, _total in readings], free)
    if not cast["growing"]:
        return {**empty, "ready": True}
    slope = float(cast["slope"])
    used = float(readings[-1][1])
    days_to_full = free / slope if slope > 0 else None
    reach = min(days_to_full, PROJECTION_DAYS) if days_to_full is not None else PROJECTION_DAYS
    end = now + timedelta(days=reach)
    full_on = (now + timedelta(days=days_to_full)).date().isoformat() if days_to_full is not None and days_to_full < 365 * 200 else None
    return {
        "ready": True,
        "growing": True,
        "bytes_per_day": round(slope),
        "full_on": full_on,
        "far": days_to_full is None or days_to_full > PROJECTION_DAYS,
        "line": [{"t": now, "bytes": used}, {"t": end, "bytes": used + slope * reach}],
    }


def _du(path: Path, timeout: int = 600) -> Optional[int]:
    """Bytes under a path on the same filesystem, or None when it cannot be read."""
    if not path.exists():
        return None
    try:
        done = subprocess.run(
            ["nice", "-n", "19", "du", "-sxb", str(path)], capture_output=True, text=True, timeout=timeout, check=False
        )
    except (OSError, subprocess.SubprocessError):
        return None
    first = (done.stdout or "").split("\t", 1)[0].strip()
    return int(first) if first.isdigit() else None


def measure_storage(root: Path, used_bytes: int, total_bytes: int, db_bytes: int) -> dict[str, Any]:
    """What uses the disk, in groups with the parts inside them. Slow: it walks big folders."""
    layers = _du(root / "var" / "lib" / "containerd") or 0
    docker_dir = _du(root / "var" / "lib" / "docker") or 0
    volumes = _du(root / "var" / "lib" / "docker" / "volumes") or 0
    layers += max(0, docker_dir - volumes)

    home_children: list[dict[str, Any]] = []
    home_dir = root / "home"
    users = sorted(path for path in home_dir.iterdir() if path.is_dir()) if home_dir.is_dir() else []
    for user in users:
        try:
            entries = sorted(user.iterdir())
        except OSError:
            continue
        for entry in entries:
            size = _du(entry)
            if size:
                name = entry.name if len(users) == 1 else f"{user.name}/{entry.name}"
                home_children.append({"name": name, "bytes": size})
    home_children.sort(key=lambda child: -child["bytes"])
    home_total = _du(home_dir) or sum(child["bytes"] for child in home_children)
    shown = home_children[:STORAGE_HOME_CHILDREN]
    rest = home_total - sum(child["bytes"] for child in shown)
    if rest > 0:
        shown.append({"name": "Other", "bytes": rest})

    system = _du(root / "usr") or 0
    groups = [
        {
            "key": "docker",
            "title": "Docker images and build cache",
            "bytes": layers,
            "children": [
                {
                    "name": "Image layers and build cache",
                    "bytes": layers,
                    "note": "Container image layers, plus any deploy build cache still on disk. docker builder prune removes the cache.",
                }
            ],
        },
        {"key": "home", "title": "Home folders", "bytes": home_total, "children": shown},
        {
            "key": "system",
            "title": "System programs",
            "bytes": system,
            "children": [{"name": "Installed programs and libraries", "bytes": system, "note": "/usr"}],
        },
        {
            "key": "volumes",
            "title": "Docker volumes",
            "bytes": volumes,
            "children": [
                {"name": "Database", "bytes": min(db_bytes, volumes)},
                {"name": "Other volumes", "bytes": max(0, volumes - db_bytes)},
            ],
        },
    ]
    measured = sum(group["bytes"] for group in groups)
    rest_bytes = max(0, used_bytes - measured)
    groups.append(
        {
            "key": "other",
            "title": "Everything else",
            "bytes": rest_bytes,
            "children": [{"name": "Logs, snaps, package caches, boot files", "bytes": rest_bytes, "note": "What is left after the groups above."}],
        }
    )
    for group in groups:
        group["children"] = [child for child in group["children"] if child["bytes"] > 0]
    groups = [group for group in groups if group["bytes"] > 0]
    groups.sort(key=lambda group: -group["bytes"])
    return {"version": 1, "used_bytes": used_bytes, "total_bytes": total_bytes, "groups": groups}


def storage_due(db: Session, now: datetime) -> bool:
    row = db.get(ServerStorage, 1)
    if row is None:
        return True
    last = row.checked_at if row.checked_at.tzinfo else row.checked_at.replace(tzinfo=timezone.utc)
    return now - last >= STORAGE_EVERY


def read_storage_snapshot(path: Path, db_bytes: int) -> Optional[tuple[datetime, dict[str, Any]]]:
    """The hoststat container's disk measurement, with the database split out of the Docker volumes."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        measured_at = datetime.fromisoformat(data["measured_at"])
        payload = data["payload"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for group in payload.get("groups") or []:
        if group.get("key") == "volumes":
            volumes = int(group.get("bytes") or 0)
            group["children"] = [
                child
                for child in (
                    {"name": "Database", "bytes": min(db_bytes, volumes)},
                    {"name": "Other volumes", "bytes": max(0, volumes - db_bytes)},
                )
                if child["bytes"] > 0
            ]
    return measured_at, payload


def run_storage() -> None:
    """Measure what uses the disk when the last measurement is old. It walks big folders, so it runs apart."""
    from app.db import SessionLocal

    now = datetime.now(timezone.utc)
    db = SessionLocal()
    try:
        if not storage_due(db, now):
            return
        db_bytes = read_database(db)[0]
    finally:
        db.close()
    snapshot = hostinfo_dir()
    measured_at = now
    if snapshot is not None:
        found = read_storage_snapshot(snapshot / "storage.json", db_bytes)
        if found is None:
            return
        measured_at, payload = found
    else:
        root = host_root()
        disk = shutil.disk_usage(root if root.exists() else "/")
        payload = measure_storage(root, disk.used, disk.total, db_bytes)
    now = measured_at
    db = SessionLocal()
    try:
        row = db.get(ServerStorage, 1)
        if row is None:
            db.add(ServerStorage(id=1, checked_at=now, payload=payload))
        else:
            row.checked_at = now
            row.payload = payload
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
