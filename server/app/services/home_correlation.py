"""Tell a remote agent that is off apart from a home network that is down.

Several agents can watch the same home, such as a Raspberry Pi and an NVIDIA Shield. The server only hears
from a home through that home's internet connection, so one agent that checks in proves the connection is
up, and another that has gone quiet is a problem with that device. Only when the agents of a home go quiet
together is the home network (or its power) the likely cause.

Shared by the alerts, the dashboard summary and the log, so all three say the same thing.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt
from typing import Literal, Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Monitor, Network, NetworkKind, ResultStatus, SyntheticRun, SyntheticSample, SystemLog, Test, TestResult

# reporting: checking in. device: only this device is off, the home network is up. network: every agent went
# quiet together. unknown: nothing else at the home can tell. checking: another agent is late too, so wait.
AgentState = Literal["reporting", "device", "network", "unknown", "checking"]
HomeStatus = Literal["up", "down", "unknown"]

# Agents check in every minute, so when a home drops off, their last check-ins are up to a minute apart. One
# heard from this long after another went quiet was still online without it.
PROOF_LAG = timedelta(seconds=90)
# Last check-ins this close together, with nobody heard since, are one event.
TOGETHER = timedelta(minutes=3)
# How recent a passing check must be to show that an agent's connection works.
WORKING_WINDOW = timedelta(minutes=10)
SAME_PLACE_KM = 1.0

LOG_SUBSYSTEM = "availability"
OFFLINE_STATES = ("device", "network", "unknown", "checking")


@dataclass
class Home:
    members: list[Monitor]
    states: dict[UUID, AgentState] = field(default_factory=dict)

    @property
    def status(self) -> HomeStatus:
        states = set(self.states.values())
        if "reporting" in states:
            return "up"
        return "down" if "network" in states else "unknown"

    def reporting(self) -> list[Monitor]:
        return [m for m in self.members if self.states[m.id] == "reporting"]

    def went_down_at(self) -> Optional[datetime]:
        seen = [_seen(m) for m in self.members if self.states[m.id] == "network"]
        return max(seen) if seen else None

    @property
    def key(self) -> str:
        """Names the home in an alert key. The same whichever of its agents is quiet."""
        return str(min(m.id for m in self.members))


def _seen(monitor: Monitor) -> datetime:
    seen = monitor.last_seen_at
    return seen if seen.tzinfo else seen.replace(tzinfo=timezone.utc)


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%H:%M UTC")


def names(monitors: Iterable[Monitor]) -> str:
    found = [m.name for m in monitors]
    if len(found) <= 2:
        return " and ".join(found)
    return f"{', '.join(found[:-1])} and {found[-1]}"


def _km(a: Monitor, b: Monitor) -> float:
    lat_a, lon_a, lat_b, lon_b = (radians(v) for v in (a.latitude, a.longitude, b.latitude, b.longitude))
    h = sin((lat_b - lat_a) / 2) ** 2 + cos(lat_a) * cos(lat_b) * sin((lon_b - lon_a) / 2) ** 2
    return 2 * 6371 * asin(sqrt(h))


def same_home(a: Monitor, b: Monitor) -> bool:
    """Whether two agents share a home network. Agents of one group do, unless something says otherwise.

    Different public addresses prove nothing alone: an agent that is off keeps the address it had, and the
    ISP may have changed it since. An Android agent does not report one at all.
    """
    if a.group_id != b.group_id:
        return False
    if a.public_ip and a.public_ip == b.public_ip:
        return True
    if None not in (a.latitude, a.longitude, b.latitude, b.longitude):
        return _km(a, b) <= SAME_PLACE_KM
    if a.region and b.region and a.region != b.region:
        return False
    return not (a.country and b.country and a.country != b.country)


def homes(monitors: Iterable[Monitor], offline_ids: set) -> list[Home]:
    """Group the agents that have ever checked in by home, and say what each silence means.

    `offline_ids` are the agents the caller counts as offline: the dashboard and the alerts wait differently.
    """
    groups: list[list[Monitor]] = []
    for monitor in monitors:
        if monitor.last_seen_at is None:
            continue
        near = [group for group in groups if any(same_home(monitor, other) for other in group)]
        merged = [monitor, *(m for group in near for m in group)]
        groups = [group for group in groups if not any(group is item for item in near)] + [merged]
    return [_judge(Home(members=sorted(group, key=lambda m: m.name)), offline_ids) for group in groups]


def _judge(home: Home, offline_ids: set) -> Home:
    online = [m for m in home.members if m.id not in offline_ids]
    quiet = [m for m in home.members if m.id in offline_ids]
    for monitor in online:
        home.states[monitor.id] = "reporting"
    newest = max((_seen(m) for m in quiet), default=None)
    together = [m for m in quiet if newest - _seen(m) <= TOGETHER]
    for monitor in quiet:
        if any(_seen(other) - _seen(monitor) >= PROOF_LAG for other in online):
            home.states[monitor.id] = "device"
        elif online:
            home.states[monitor.id] = "checking"
        elif monitor not in together:
            home.states[monitor.id] = "device"  # another agent was still heard from after this one went quiet
        else:
            home.states[monitor.id] = "network" if len(together) > 1 else "unknown"
    return home


def offline_detail(home: Home, monitor: Monitor) -> str:
    """What an offline agent means for the home network, in one or two sentences."""
    state = home.states[monitor.id]
    others = [m for m in home.members if m.id != monitor.id]
    if state == "device":
        up = home.reporting()
        if not up:
            return "This device went offline on its own: the home network was still up after its last report."
        return (
            f"Only this device is affected: the home network is up, because {names(up)} "
            f"{'is' if len(up) == 1 else 'are'} still reporting. Check its power and its own connection."
        )
    if state == "network":
        return "Every device at this home stopped reporting at the same time, so the internet connection or the power is probably out."
    if state == "checking":
        return f"Waiting for the next report from {names(m for m in others if home.states[m.id] == 'reporting')} to tell whether the home network is affected."
    if others:
        return f"{names(others)} {'was' if len(others) == 1 else 'were'} already offline, so nothing here can tell whether the home network is up."
    return "It is the only device reporting from this home, so this can be the device or the home network."


def works_now(db: Session, monitor: Monitor, now: datetime, link: Optional[str] = None) -> bool:
    """True if this agent's own checks passed lately, on `link` ("wired" or "wireless") or on any link."""
    since = now - WORKING_WINDOW
    checks = (
        select(TestResult.id)
        .join(Test, TestResult.test_id == Test.id)
        .join(Network, Test.network_id == Network.id)
        .where(
            Test.monitor_id == monitor.id,
            Test.slug.startswith("http-") | (Test.slug == "icmp-path"),
            TestResult.status == ResultStatus.ok,
            TestResult.started_at >= since,
        )
    )
    streams = (
        select(SyntheticSample.id)
        .join(SyntheticRun, SyntheticSample.run_id == SyntheticRun.id)
        .where(
            SyntheticRun.monitor_id == monitor.id,
            SyntheticSample.verdict == "pass",
            SyntheticSample.recorded_at >= since,
        )
    )
    if link is not None:
        checks = checks.where(Network.kind == (NetworkKind.wifi if link == "wireless" else NetworkKind.wired))
        streams = streams.where(SyntheticSample.link == link)
    return db.scalar(checks.limit(1)) is not None or db.scalar(streams.limit(1)) is not None


def working_neighbours(
    db: Session, home: Optional[Home], monitor: Monitor, now: datetime, link: Optional[str] = None
) -> list[Monitor]:
    """The other agents at this home that are reporting and whose own checks pass."""
    if home is None:
        return []
    return [m for m in home.reporting() if m.id != monitor.id and works_now(db, m, now, link)]


# ---- the log

_LOG_SEVERITY = {"reporting": "info", "device": "warning", "network": "critical", "unknown": "critical"}


def log_changes(db: Session, found: list[Home], now: datetime) -> int:
    """Write one log line for an agent when it goes offline, when the reason becomes clear and when it is back."""
    written = 0
    for home in found:
        for monitor in home.members:
            state = home.states[monitor.id]
            if state == "checking":
                continue
            last = db.scalar(
                select(SystemLog)
                .where(SystemLog.monitor_id == monitor.id, SystemLog.subsystem == LOG_SUBSYSTEM)
                .order_by(SystemLog.recorded_at.desc())
                .limit(1)
            )
            before = last.detail.get("state") if last is not None else "reporting"
            if state == before:
                continue
            if state == "reporting":
                message = (
                    "The home network is back: this device is reporting again."
                    if before == "network"
                    else "This device is back online and reporting."
                )
            else:
                title = "Home network down" if state == "network" else "Device offline"
                message = f"{title}. No report since {_utc(_seen(monitor))}. {offline_detail(home, monitor)}"
            db.add(
                SystemLog(
                    recorded_at=now,
                    source="server",
                    monitor_id=monitor.id,
                    subsystem=LOG_SUBSYSTEM,
                    severity=_LOG_SEVERITY[state],
                    message=message,
                    detail={"state": state},
                )
            )
            written += 1
    return written
