"""The database backups the host keeps, as the hoststat sidecar lists them."""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional


from app.server_health.machine import (
    hostinfo_dir,
)

log = logging.getLogger("app.server_health")  # one logger name for the whole package, as before the split


# backup.sh names files db-<stamp>.sql.gz.age, wireguard-<stamp>.tar.gz.age, and
# tls-<stamp>.tar.gz.age. Older copies without .age are still listed.
BACKUP_KINDS = (
    ("db", "Database", ".sql.gz"),
    ("wireguard", "WireGuard", ".tar.gz"),
    ("tls", "Agent TLS", ".tar.gz"),
)
BACKUP_KEEP = 14
BACKUP_STALE = timedelta(hours=26)
_BACKUP_STAMP = re.compile(r"^\d{8}T\d{6}Z$")


def _backup_stamp(name: str, key: str, suffix: str) -> Optional[tuple[str, bool]]:
    """The UTC stamp and whether the file is age-encrypted, or None when the name is not one of ours."""
    prefix = f"{key}-"
    if not name.startswith(prefix):
        return None
    rest = name[len(prefix) :]
    if rest.endswith(suffix + ".age"):
        stamp = rest[: -(len(suffix) + 4)]
        encrypted = True
    elif rest.endswith(suffix):
        stamp = rest[: -len(suffix)]
        encrypted = False
    else:
        return None
    if _BACKUP_STAMP.fullmatch(stamp) is None:
        return None
    return stamp, encrypted


def backup_directory() -> Optional[Path]:
    configured = os.environ.get("HNS_BACKUP_DIR", "").strip()
    if not configured:
        return None
    return Path(configured)


_NO_BACKUPS: dict[str, Any] = {"available": False, "fresh": False, "newest": None, "kinds": []}


def current_backups(now: Optional[datetime] = None) -> dict[str, Any]:
    """The backup list from hoststat's copy (production), or from HNS_BACKUP_DIR when that is set (development)."""
    info = hostinfo_dir()
    snapshot = info / "backups.json" if info is not None else None
    if snapshot is not None and snapshot.is_file():
        try:
            entries = json.loads(snapshot.read_text(encoding="utf-8"))["entries"]
            return summarize_backups({str(name): int(size) for name, size in entries.items()}, now)
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            return dict(_NO_BACKUPS)
    return list_backups(backup_directory(), now)


def list_backups(root: Optional[Path], now: Optional[datetime] = None) -> dict[str, Any]:
    """Times and sizes of the backup copies in a folder. The files themselves stay on disk."""
    if root is None or not root.is_dir():
        return dict(_NO_BACKUPS)
    try:
        entries = {entry.name: entry.stat().st_size for entry in root.iterdir() if entry.is_file()}
    except OSError:
        return dict(_NO_BACKUPS)
    return summarize_backups(entries, now)


def summarize_backups(entries: dict[str, int], now: Optional[datetime] = None) -> dict[str, Any]:
    """Group backup file names and sizes by kind, newest first, and say whether every kind is recent."""
    now = now or datetime.now(timezone.utc)
    names = list(entries)
    kinds = []
    newest: Optional[datetime] = None
    fresh = True
    for key, title, suffix in BACKUP_KINDS:
        copies = []
        for name in names:
            found = _backup_stamp(name, key, suffix)
            if found is None:
                continue
            stamp, encrypted = found
            try:
                taken = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
                size = entries[name]
            except (OSError, ValueError):
                continue
            copies.append({"taken_at": taken, "bytes": size, "encrypted": encrypted})
        copies.sort(key=lambda item: item["taken_at"], reverse=True)
        copies = copies[:BACKUP_KEEP]
        latest = copies[0]["taken_at"] if copies else None
        if latest is not None and (newest is None or latest > newest):
            newest = latest
        if latest is None or now - latest > BACKUP_STALE:
            fresh = False
        kinds.append(
            {
                "key": key,
                "title": title,
                "count": len(copies),
                "copies": [
                    {"taken_at": item["taken_at"].isoformat(), "bytes": item["bytes"], "encrypted": item["encrypted"]}
                    for item in copies
                ],
            }
        )
    return {
        "available": True,
        "fresh": fresh,
        "newest": newest.isoformat() if newest else None,
        "kinds": kinds,
    }
