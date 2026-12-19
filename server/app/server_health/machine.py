"""Reading the machine itself: CPU, memory, the host NIC, traffic totals, processes and stuck work."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import ServerSample

log = logging.getLogger("app.server_health")  # one logger name for the whole package, as before the split


SAMPLE_KEEP = timedelta(days=7)
SLEEP_MINUTES = 5
HOT_MINUTES = 15
HOT_SHARE = 0.9


def host_proc() -> Path:
    configured = Path(os.environ.get("HNS_HOST_PROC", "/host/proc"))
    if (configured / "stat").is_file():
        return configured
    return Path("/proc")


def host_root() -> Path:
    """The host's files. In production, the copies the hoststat container leaves (see app.host_snapshot)."""
    configured = Path(os.environ.get("HNS_HOST_ROOT", "/host"))
    if os.path.ismount(configured) or (configured / "etc" / "os-release").is_file():
        return configured
    return Path("/")


def hostinfo_dir() -> Optional[Path]:
    raw = os.environ.get("HNS_HOSTINFO_DIR", "").strip()
    return Path(raw) if raw else None


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def cpu_counters(stat_text: str) -> Optional[tuple[int, int]]:
    """Busy and total jiffies from the aggregate `cpu` line. Idle includes iowait."""
    for line in stat_text.splitlines():
        if not line.startswith("cpu "):
            continue
        parts = [int(part) for part in line.split()[1:] if part.isdigit()]
        if len(parts) < 4:
            return None
        idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
        return sum(parts) - idle, sum(parts)
    return None


def cpu_percent(previous: Optional[tuple[int, int]], current: Optional[tuple[int, int]]) -> Optional[float]:
    if previous is None or current is None:
        return None
    busy = current[0] - previous[0]
    total = current[1] - previous[1]
    if total <= 0:
        return None
    return max(0.0, min(100.0, 100.0 * busy / total))


def memory_mb(meminfo: str) -> tuple[int, int]:
    values: dict[str, int] = {}
    for line in meminfo.splitlines():
        key, _, rest = line.partition(":")
        number = rest.strip().split()
        if number and number[0].isdigit():
            values[key] = int(number[0])
    total_kb = values.get("MemTotal", 0)
    available_kb = values.get("MemAvailable", values.get("MemFree", 0))
    used_kb = max(0, total_kb - available_kb)
    return used_kb // 1024, total_kb // 1024


def skipped_iface(name: str) -> bool:
    lowered = name.lower()
    return lowered == "lo" or lowered.startswith(("docker", "veth", "br-", "wg", "virbr"))


def parse_net(text: str) -> dict[str, tuple[int, int]]:
    found: dict[str, tuple[int, int]] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.strip()
        if not name or name.lower() == "face":
            continue
        numbers = [int(part) for part in rest.split() if part.isdigit()]
        if len(numbers) < 9:
            continue
        found[name] = (numbers[0], numbers[8])
    return found


def choose_iface(counters: dict[str, tuple[int, int]]) -> tuple[str, int, int]:
    usable = {name: pair for name, pair in counters.items() if not skipped_iface(name)}
    if not usable:
        return "", 0, 0
    name = max(usable, key=lambda item: usable[item][0] + usable[item][1])
    rx, tx = usable[name]
    return name, rx, tx


def read_iface(text: str) -> tuple[str, Optional[int], Optional[int]]:
    """The busiest real interface in a /proc/net/dev listing, or nothing when the file is empty."""
    if not text.strip():
        return "", None, None
    name, rx, tx = choose_iface(parse_net(text))
    if not name:
        return "", None, None
    return name, rx, tx


def byte_rates(previous: Optional[tuple[datetime, int, int]], current: tuple[datetime, int, int]) -> tuple[Optional[float], Optional[float]]:
    if previous is None:
        return None, None
    elapsed = (current[0] - previous[0]).total_seconds()
    if elapsed <= 0:
        return None, None
    return max(0.0, (current[1] - previous[1]) / elapsed), max(0.0, (current[2] - previous[2]) / elapsed)


TRAFFIC_PERIODS = (
    ("1h", "Last hour", timedelta(hours=1)),
    ("6h", "Last 6 hours", timedelta(hours=6)),
    ("24h", "Last 24 hours", timedelta(hours=24)),
    ("7d", "Last 7 days", timedelta(days=7)),
)
# A period counts as fully covered when the oldest sample is no more than this far inside it.
TRAFFIC_SLACK = timedelta(minutes=10)
# The monthly pace is the last 24 hours of sending, times this many days.
TRAFFIC_MONTH_DAYS = 30


def counter_increase(previous: int, current: int) -> int:
    """Bytes added between two readings of a counter. A counter that went down was reset by a reboot or restart."""
    return current - previous if current >= previous else current


def traffic_totals(rows: list[tuple[datetime, int, int]], now: datetime) -> Optional[dict[str, Any]]:
    """Bytes received and sent over fixed periods, from counter readings (oldest first).

    The increases between readings are added up, so a reset in the middle does not lose or invent data. A
    reading that straddles the start of a period counts in full, so a period can run up to one sample long.
    """
    if not rows:
        return None
    periods: list[dict[str, Any]] = []
    for key, label, length in TRAFFIC_PERIODS:
        boundary = now - length
        rx: Optional[int] = None
        tx: Optional[int] = None
        if len(rows) > 1:
            rx = tx = 0
            for earlier, later in zip(rows, rows[1:]):
                if later[0] > boundary:
                    rx += counter_increase(earlier[1], later[1])
                    tx += counter_increase(earlier[2], later[2])
        periods.append({"key": key, "label": label, "rx": rx, "tx": tx, "partial": rows[0][0] > boundary + TRAFFIC_SLACK})
    day = next(item for item in periods if item["key"] == "24h")
    month = day["tx"] * TRAFFIC_MONTH_DAYS if day["tx"] is not None and not day["partial"] else None
    return {
        "periods": periods,
        "since_start": {"rx": rows[-1][1], "tx": rows[-1][2]},
        "month_tx": month,
    }


def machine_traffic(db: Session, now: datetime) -> Optional[dict[str, Any]]:
    """Totals for the machine's own interface, plus the app container's counters since it last started."""
    readings = db.execute(
        select(
            ServerSample.recorded_at,
            ServerSample.rx_bytes,
            ServerSample.tx_bytes,
            ServerSample.iface,
            ServerSample.host_iface,
            ServerSample.host_rx_bytes,
            ServerSample.host_tx_bytes,
        )
        .where(ServerSample.recorded_at >= now - SAMPLE_KEEP)
        .order_by(ServerSample.recorded_at)
    ).all()
    if not readings:
        return None
    latest = readings[-1]
    machine = latest.host_rx_bytes is not None and latest.host_tx_bytes is not None
    if machine:
        rows = [
            (row.recorded_at, row.host_rx_bytes, row.host_tx_bytes)
            for row in readings
            if row.host_rx_bytes is not None and row.host_tx_bytes is not None
        ]
        iface = latest.host_iface or ""
    else:
        rows = [(row.recorded_at, row.rx_bytes, row.tx_bytes) for row in readings]
        iface = latest.iface or ""
    totals = traffic_totals(rows, now)
    if totals is None:
        return None
    app = None
    if machine and latest.iface and latest.iface != latest.host_iface:
        app = {"iface": latest.iface, "rx": latest.rx_bytes, "tx": latest.tx_bytes}
    return {"iface": iface, **totals, "app": app}


def parse_stat(text: str) -> Optional[tuple[str, str, int]]:
    end = text.rfind(")")
    start = text.find("(")
    if start < 0 or end < start:
        return None
    rest = text[end + 2 :].split()
    if len(rest) < 13:
        return None
    try:
        ticks = int(rest[11]) + int(rest[12])
    except ValueError:
        return None
    return text[start + 1 : end], rest[0], ticks


def list_processes(proc: Path) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []
    if not proc.is_dir():
        return found
    try:
        page = int(os.sysconf("SC_PAGE_SIZE"))
    except (AttributeError, ValueError, OSError):
        page = 4096
    for entry in proc.iterdir():
        if not entry.name.isdigit():
            continue
        try:
            parsed = parse_stat((entry / "stat").read_text(encoding="utf-8", errors="replace"))
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if parsed is None:
            continue
        name, state, ticks = parsed
        command = cmdline.replace(b"\x00", b" ").decode("utf-8", "replace").strip()
        rss_pages = 0
        try:
            resident = (entry / "statm").read_text(encoding="utf-8", errors="replace").split()
            if len(resident) >= 2 and resident[1].isdigit():
                rss_pages = int(resident[1])
        except OSError:
            rss_pages = 0
        found.append(
            {
                "pid": int(entry.name),
                "name": name[:128],
                "command": (command or name)[:96],
                "state": state,
                "ticks": ticks,
                "rss_bytes": rss_pages * page,
                "userland": bool(command),
            }
        )
    return found


def cpu_cores(stat_text: str) -> int:
    count = sum(1 for line in stat_text.splitlines() if line.startswith("cpu") and not line.startswith("cpu "))
    return max(count, 1)


def busiest_processes(
    previous: dict[int, dict[str, Any]],
    processes: list[dict[str, Any]],
    now: datetime,
    *,
    clk_tck: int = 100,
    cores: int = 1,
    limit: int = 8,
) -> list[dict[str, Any]]:
    """Userland processes using the CPU since the last sample, as a share of the whole machine."""
    cores = max(cores, 1)
    clock = max(clk_tck, 1)
    ranked: list[dict[str, Any]] = []
    for proc in processes:
        if not proc.get("userland"):
            continue
        prior = previous.get(proc["pid"])
        if prior is None or prior.get("name") != proc["name"]:
            continue
        seen = prior.get("seen_at")
        if seen is None:
            continue
        elapsed = (now - seen).total_seconds()
        delta = proc["ticks"] - int(prior.get("cpu_ticks") or 0)
        if elapsed <= 0 or delta < 0:
            continue
        share = 100.0 * delta / (clock * elapsed * cores)
        if share < 0.5:
            continue
        ranked.append(
            {
                "pid": proc["pid"],
                "name": str(proc.get("command") or proc["name"])[:96],
                "cpu": round(min(share, 100.0), 1),
            }
        )
    ranked.sort(key=lambda row: (-row["cpu"], row["pid"]))
    return ranked[:limit]


def largest_processes(processes: list[dict[str, Any]], total_bytes: int, *, limit: int = 8) -> list[dict[str, Any]]:
    """The userland processes holding the most memory, as a share of the machine."""
    ranked: list[dict[str, Any]] = []
    for proc in processes:
        if not proc.get("userland"):
            continue
        rss = int(proc.get("rss_bytes") or 0)
        if rss < 1024 * 1024:
            continue
        ranked.append(
            {
                "pid": proc["pid"],
                "name": str(proc.get("command") or proc["name"])[:96],
                "bytes": rss,
                "share": round(min(100.0 * rss / total_bytes, 100.0), 1) if total_bytes > 0 else None,
            }
        )
    ranked.sort(key=lambda row: (-row["bytes"], row["pid"]))
    return ranked[:limit]


def judge_stuck(
    previous: dict[int, dict[str, Any]],
    processes: list[dict[str, Any]],
    now: datetime,
    *,
    clk_tck: int = 100,
) -> list[dict[str, Any]]:
    """Carry the sleep and hot counters forward. A row is reportable once `reason` is set."""
    hot_ticks = int(HOT_SHARE * clk_tck * 60)
    rows: list[dict[str, Any]] = []
    for proc in processes:
        if not proc.get("userland"):
            continue
        prior = previous.get(proc["pid"])
        state = proc["state"]
        d_minutes = (prior["d_minutes"] + 1) if prior and state == "D" and prior["state"] == "D" else (1 if state == "D" else 0)
        hot_minutes = 0
        if prior is not None and proc["ticks"] >= prior["cpu_ticks"]:
            if proc["ticks"] - prior["cpu_ticks"] >= hot_ticks:
                hot_minutes = prior["hot_minutes"] + 1
        reason = None
        if state == "Z":
            reason = "zombie"
        elif d_minutes >= SLEEP_MINUTES:
            reason = "sleep"
        elif hot_minutes >= HOT_MINUTES:
            reason = "cpu"
        same = prior is not None and prior.get("reason") == reason and reason is not None
        rows.append(
            {
                "pid": proc["pid"],
                "name": proc["name"],
                "state": state,
                "reason": reason,
                "first_seen": prior["first_seen"] if same else now,
                "seen_at": now,
                "d_minutes": d_minutes,
                "hot_minutes": hot_minutes,
                "cpu_ticks": proc["ticks"],
            }
        )
    return rows
