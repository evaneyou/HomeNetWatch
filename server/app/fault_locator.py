"""Where a slow or lossy path to the server really is, and the measurements that show it.

An alert used to name "ISP / Wired" whenever one link's path checks turned amber, and quoted the
latest check, which by the time the alert went out was often normal again. This module decides the
place from evidence and words the alert from the checks that were actually over the limit:

1. One link slow while the other, through the same router and ISP, is normal: the fault is on that
   link (Wi-Fi or Ethernet), never the ISP.
2. Both links slow: the traceroute to the server's public address taken during the slowdown is
   compared hop by hop with earlier traces. The first hop whose delay (or loss) rose and stayed
   risen to the end of the path names the place: the home network, the ISP, a network beyond it,
   or the server's own network.
3. No step in the trace, but the web services on the same links are normal: only the route to the
   server is slow, so the home network and the ISP connection are fine.
4. Otherwise the alert says the place is not known yet, instead of guessing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Callable, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Monitor, ResultStatus, Test, TestKind, TestResult
from app.path_view import build_trace

# A hop counts as slower when its average rose by this much over its own recent median.
STEP_MIN_MS = 15.0
STEP_RATIO = 0.5
# Loss at a hop counts only when it carries on to the end of the path.
LOSS_PCT = 20.0
# A trace must be this recent, relative to the start of the slowdown, to describe it.
TRACE_SLACK = timedelta(minutes=5)
HISTORY_TRACES = 24
MIN_HISTORY = 3
EVIDENCE_ROWS = 12

Enricher = Callable[[list[Any]], tuple[list[Any], Any, Any, Any]]


@dataclass
class LinkFacts:
    kind: str  # "wired" or "wifi"
    tests: list[Test]  # its path checks to the server
    web: list[Test]  # its web service checks
    down: bool
    degraded: bool
    since: Optional[datetime]
    trace: Optional[Test]  # its mtr-path test, if any


@dataclass
class Verdict:
    segment: str  # wifi, wired, home, isp, beyond, server, server_route, unknown
    title: str
    detail: str


def link_label(kind: str) -> str:
    return "Wi-Fi" if kind == "wifi" else "Wired"


def _utc(value: datetime) -> str:
    return value.astimezone(timezone.utc).strftime("%H:%M UTC")


def _ms(value: float) -> str:
    return f"{value:.0f} ms" if value >= 10 else f"{value:.1f} ms"


def _value(row: TestResult) -> Optional[float]:
    metrics = row.metrics or {}
    for key in ("total_ms", "rtt_ms"):
        raw = metrics.get(key)
        if isinstance(raw, (int, float)) and raw > 0:
            return float(raw)
    return None


def evidence(db: Session, tests: list[Test], since: Optional[datetime], now: datetime) -> str:
    """The checks that were over the limit since the slowdown began: how many, and the worst one's own reason."""
    if not tests:
        return ""
    start = (since or now - timedelta(minutes=15)) - timedelta(minutes=1)
    rows = db.scalars(
        select(TestResult)
        .where(TestResult.test_id.in_([test.id for test in tests]), TestResult.started_at >= start)
        .order_by(TestResult.started_at.desc())
        .limit(EVIDENCE_ROWS)
    ).all()
    bad = [row for row in rows if row.status in (ResultStatus.degraded, ResultStatus.fail)]
    if not bad:
        return ""
    worst = max(bad, key=lambda row: (_value(row) or 0.0, row.started_at))
    text = f" {len(bad)} of the last {len(rows)} checks to the server were over the limit."
    if worst.status_reason:
        text += f" Worst, at {_utc(worst.started_at)}: {worst.status_reason.rstrip('.')}."
    return text


def _web_state(web: list[Test]) -> tuple[int, int]:
    """(bad, total) for the web service checks on a link."""
    bad = sum(1 for test in web if test.stable_status in (ResultStatus.degraded, ResultStatus.fail))
    return bad, len(web)


def _hops(row: TestResult) -> list[dict]:
    hops = (row.metrics or {}).get("hops")
    return [hop for hop in hops if isinstance(hop, dict)] if isinstance(hops, list) else []


def _number(value: Any) -> Optional[float]:
    return float(value) if isinstance(value, (int, float)) else None


@dataclass
class Shift:
    ttl: int
    role: str  # home, isp, transit, ixp, destination, unknown
    name: str
    ip: str
    kind: str  # "delay" or "loss"
    before: Optional[float]
    after: Optional[float]
    traced_at: datetime


def trace_shift(
    db: Session,
    test: Test,
    since: Optional[datetime],
    now: datetime,
    *,
    isp_name: Optional[str],
    enrich: Optional[Enricher] = None,
) -> tuple[str, Optional[Shift], Optional[datetime]]:
    """Compare the trace taken during the slowdown with earlier traces.

    Returns (state, shift, traced_at): state is "none" (no trace during the slowdown), "clean"
    (the end of the path is not slower), "found" or "unclear" (slower, but no hop explains it).
    """
    rows = db.scalars(
        select(TestResult)
        .where(TestResult.test_id == test.id)
        .order_by(TestResult.started_at.desc())
        .limit(HISTORY_TRACES + 1)
    ).all()
    rows = [row for row in rows if _hops(row)]
    start = (since or now - timedelta(minutes=15)) - TRACE_SLACK
    if not rows or rows[0].started_at < start:
        return "none", None, None
    latest, older = rows[0], rows[1:]
    if len(older) < MIN_HISTORY:
        return "unclear", None, latest.started_at

    usual: dict[tuple[int, str], list[float]] = {}
    for row in older:
        for hop in _hops(row):
            avg = _number(hop.get("avg_ms"))
            ttl = hop.get("hop")
            if avg is None or avg <= 0 or not isinstance(ttl, int):
                continue
            usual.setdefault((ttl, str(hop.get("host") or "")), []).append(avg)

    current = [hop for hop in _hops(latest) if isinstance(hop.get("hop"), int)]
    replying = [hop for hop in current if (_number(hop.get("avg_ms")) or 0) > 0]
    if not replying:
        return "unclear", None, latest.started_at

    def rise(hop: dict) -> Optional[tuple[float, float]]:
        seen = usual.get((hop["hop"], str(hop.get("host") or "")))
        avg = _number(hop.get("avg_ms"))
        if not seen or len(seen) < MIN_HISTORY or avg is None:
            return None
        base = median(seen)
        return (base, avg) if avg - base >= max(STEP_MIN_MS, base * STEP_RATIO) else None

    end = replying[-1]
    end_loss = _number(end.get("loss_pct")) or 0.0
    end_rise = rise(end)
    if end_rise is None and end_loss < LOSS_PCT:
        return "clean", None, latest.started_at

    found: Optional[tuple[dict, str, Optional[float], Optional[float]]] = None
    if end_rise is not None:
        for index, hop in enumerate(replying):
            got = rise(hop)
            # The rise must carry on: every later replying hop is slower too (a lone slow hop is a router
            # that answers traceroute slowly, not a slow path).
            if got and all(rise(later) for later in replying[index + 1 :]):
                found = (hop, "delay", got[0], got[1])
                break
    if found is None and end_loss >= LOSS_PCT:
        for index, hop in enumerate(replying):
            if (_number(hop.get("loss_pct")) or 0) >= LOSS_PCT and all(
                (_number(later.get("loss_pct")) or 0) >= LOSS_PCT for later in replying[index + 1 :]
            ):
                found = (hop, "loss", None, _number(hop.get("loss_pct")))
                break
    if found is None:
        return "unclear", None, latest.started_at

    raw = _hops(latest)
    try:
        enriched = enrich(raw)[0] if enrich else raw
    except Exception:  # noqa: BLE001 - a failed lookup only loses network names
        enriched = raw
    body = build_trace(enriched, isp_name=isp_name, target_name="HomeNetWatch server")
    hop_info = next((item for item in body["hops"] if item["ttl"] == found[0]["hop"]), None)
    role = hop_info["role"] if hop_info else "unknown"
    name = (hop_info or {}).get("name") or str(found[0].get("host") or "")
    return (
        "found",
        Shift(
            ttl=int(found[0]["hop"]),
            role=role,
            name=str(name),
            ip=str(found[0].get("host") or ""),
            kind=found[1],
            before=found[2],
            after=found[3],
            traced_at=latest.started_at,
        ),
        latest.started_at,
    )


def _healthy(link: Optional[LinkFacts]) -> bool:
    return bool(link and link.tests and not link.down and not link.degraded)


def _shift_sentence(shift: Shift) -> str:
    where = f"hop {shift.ttl}" + (f" ({shift.name})" if shift.name and shift.name != shift.ip else "")
    if shift.kind == "loss":
        return f"The trace at {_utc(shift.traced_at)} loses {shift.after:.0f}% of packets from {where} to the end of the path."
    return (
        f"The trace at {_utc(shift.traced_at)} slows down from {where}: {_ms(shift.after or 0)} "
        f"against its usual {_ms(shift.before or 0)}, and every hop after it is slower too."
    )


def locate(
    db: Session,
    monitor: Monitor,
    links: dict[str, LinkFacts],
    affected: list[str],
    now: datetime,
    *,
    enrich: Optional[Enricher] = None,
) -> Verdict:
    """Name where a degraded path is, for the links in `affected` ("wired", "wifi")."""
    name = monitor.name
    isp = monitor.isp or "your ISP"
    since = min((links[kind].since for kind in affected if links[kind].since), default=None)
    proof = "".join(evidence(db, links[kind].tests, links[kind].since, now) for kind in affected)
    started = f" Since {_utc(since)}." if since else ""

    if len(affected) == 1:
        kind = affected[0]
        other = links.get("wired" if kind == "wifi" else "wifi")
        if _healthy(other):
            if kind == "wifi":
                return Verdict(
                    "wifi",
                    f"Wi-Fi problem on {name}: the wired link is normal",
                    f"{name}'s Wi-Fi path to the server is slow or losing packets, while its wired path, through the "
                    f"same router and ISP, is normal. The cause is the Wi-Fi connection (signal, interference or the "
                    f"access point), not {isp}.{proof}{started}",
                )
            return Verdict(
                "wired",
                f"Wired connection problem on {name}: Wi-Fi is normal",
                f"{name}'s wired path to the server is slow or losing packets, while its Wi-Fi path, through the same "
                f"router and ISP, is normal. The cause is the Ethernet connection (cable, switch port or the Pi's "
                f"adapter), not {isp}.{proof}{started}",
            )

    # Both links, or the only link a device has: read the trace.
    candidates = [links[kind] for kind in sorted(affected, key=lambda k: k != "wired")]
    state, shift, traced_at = "none", None, None
    for link in candidates:
        if link.trace is None:
            continue
        state, shift, traced_at = trace_shift(db, link.trace, link.since, now, isp_name=monitor.isp, enrich=enrich)
        if state in ("found", "clean"):
            break
    scope = "both links" if len(affected) > 1 else f"the {link_label(affected[0])} link"

    if shift is not None:
        line = _shift_sentence(shift)
        if shift.role == "home":
            return Verdict(
                "home",
                f"Home network problem on {name}: delay starts at the router",
                f"{name} is slow to the server on {scope}. {line} That hop is inside your home, so the cause is the "
                f"router or the home network, not {isp}.{proof}{started}",
            )
        if shift.role == "isp":
            return Verdict(
                "isp",
                f"{isp} problem: {name} is slow on {scope}",
                f"{line} That hop is inside {isp}'s network; the hops in your home are normal.{proof}{started}",
            )
        if shift.role in ("transit", "ixp"):
            return Verdict(
                "beyond",
                f"Slow route beyond {isp}: {name} on {scope}",
                f"{line} That hop is past {isp}, so your home network and ISP connection are normal; the delay is on "
                f"the wider internet route to the server.{proof}{started}",
            )
        if shift.role == "destination":
            return Verdict(
                "server",
                f"Slow at the server's network: {name} on {scope}",
                f"{line} Only the last hops, in the server's own network, are slower; your home network and "
                f"{isp} are normal.{proof}{started}",
            )

    bad, total = 0, 0
    for kind in affected:
        got = _web_state(links[kind].web)
        bad, total = bad + got[0], total + got[1]
    if total >= 3 and bad == 0:
        trace_note = f" The trace at {_utc(traced_at)} found no slower hop." if traced_at and state == "clean" else ""
        return Verdict(
            "server_route",
            f"Only the route to the HomeNetWatch server is slow ({name}, {scope})",
            f"Every web service check on the same link{'s' if len(affected) > 1 else ''} ({total}) is normal, so your "
            f"home network and {isp} connection are fine. The slowdown is on the route to the server, or at the "
            f"server itself.{trace_note}{proof}{started}",
        )

    if state == "none":
        why = "No trace has run since it began, so where it starts is not known yet."
    elif state == "clean":
        why = f"The trace at {_utc(traced_at)} found no slower hop, so where it starts is not known yet."
    else:
        why = "The traces do not show where it starts."
    web_note = f" {bad} of {total} web service checks are also slow or failing." if total else ""
    return Verdict(
        "unknown",
        f"{name} is slow to the server on {scope}: location not pinned down",
        f"{why}{web_note}{proof}{started}",
    )


def trace_test(tests: dict[str, Test]) -> Optional[Test]:
    test = tests.get("mtr-path")
    return test if test is not None and test.kind == TestKind.mtr else None
