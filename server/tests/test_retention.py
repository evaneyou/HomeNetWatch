import os
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import sessionmaker

from app.models import (
    Group,
    Network,
    NetworkKind,
    ResultStatus,
    Monitor,
    MonitorStatus,
    Test,
    TestKind,
    TestResult,
    WifiObservation,
)
from app.services.retention import apply_retention


def test_retention_averages_old_samples_and_drops_anything_past_two_years():
    engine = create_engine(
        os.environ.get(
            "DATABASE_URL",
            "postgresql+psycopg://hns:hns-dev-password@127.0.0.1:55432/hns",
        ),
        pool_pre_ping=True,
    )
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    suffix = uuid.uuid4().hex[:8]
    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)
    group = Group(slug=f"retain-{suffix}", name="Retain")
    session.add(group)
    session.flush()
    monitor = Monitor(
        group_id=group.id,
        slug=f"pi-retain-{suffix}",
        name="Pi Retain",
        token_hash="test",
        status=MonitorStatus.online,
    )
    network = Network(group_id=group.id, slug="wan", name="WAN", kind=NetworkKind.wired)
    session.add_all([monitor, network])
    session.flush()
    test = Test(
        monitor_id=monitor.id,
        network_id=network.id,
        slug="ping-gateway",
        name="Ping",
        kind=TestKind.ping,
        target="1.1.1.1",
    )
    session.add(test)
    session.flush()

    def result(when: datetime, rtt: float, status: ResultStatus, external_id: str) -> TestResult:
        return TestResult(
            external_id=external_id,
            test_id=test.id,
            started_at=when,
            finished_at=when + timedelta(seconds=1),
            status=status,
            stages=[{"name": "icmp", "duration_ms": rtt, "status": status.value}],
            metrics={"rtt_ms": rtt, "loss_pct": 0.0},
        )

    session.add_all(
        [
            result(now - timedelta(days=1), 11, ResultStatus.ok, f"recent-{suffix}"),
            result(now - timedelta(days=30), 12, ResultStatus.ok, f"within-{suffix}"),
            result(now - timedelta(days=70), 13, ResultStatus.ok, f"past-a-{suffix}"),
            result(now - timedelta(days=70) + timedelta(minutes=10), 15, ResultStatus.ok, f"past-b-{suffix}"),
            result(datetime(2025, 10, 15, 8, 10, tzinfo=timezone.utc), 10, ResultStatus.ok, f"h1-{suffix}"),
            result(datetime(2025, 10, 15, 8, 20, tzinfo=timezone.utc), 20, ResultStatus.ok, f"h2-{suffix}"),
            result(datetime(2025, 10, 15, 8, 40, tzinfo=timezone.utc), 30, ResultStatus.fail, f"h3-{suffix}"),
            result(datetime(2025, 4, 15, 1, 0, tzinfo=timezone.utc), 40, ResultStatus.ok, f"d1-{suffix}"),
            result(datetime(2025, 4, 15, 5, 0, tzinfo=timezone.utc), 50, ResultStatus.degraded, f"d2-{suffix}"),
            result(datetime(2025, 4, 15, 9, 0, tzinfo=timezone.utc), 60, ResultStatus.ok, f"d3-{suffix}"),
            result(datetime(2023, 12, 15, 12, 0, tzinfo=timezone.utc), 99, ResultStatus.ok, f"old-{suffix}"),
        ]
    )
    session.add_all(
        [
            WifiObservation(
                monitor_id=monitor.id,
                scanned_at=datetime(2025, 10, 15, 8, 10, tzinfo=timezone.utc),
                ssid="Home",
                bssid="aa:bb:cc:dd:ee:01",
                vendor="Test",
                band="5",
                channel=36,
                channel_width=80,
                rssi_dbm=-40,
                noise_dbm=-95,
                security="WPA2",
                phy="ac",
                max_link_rate_mbps=400,
            ),
            WifiObservation(
                monitor_id=monitor.id,
                scanned_at=datetime(2025, 10, 15, 8, 40, tzinfo=timezone.utc),
                ssid="Home",
                bssid="aa:bb:cc:dd:ee:01",
                vendor="Test",
                band="5",
                channel=36,
                channel_width=80,
                rssi_dbm=-60,
                noise_dbm=-91,
                security="WPA2",
                phy="ac",
                max_link_rate_mbps=200,
            ),
            WifiObservation(
                monitor_id=monitor.id,
                scanned_at=datetime(2023, 12, 15, 12, 0, tzinfo=timezone.utc),
                ssid="Home",
                bssid="aa:bb:cc:dd:ee:01",
                vendor="Test",
                band="5",
                channel=36,
                channel_width=80,
                rssi_dbm=-70,
                noise_dbm=-90,
                security="WPA2",
                phy="ac",
                max_link_rate_mbps=100,
            ),
        ]
    )
    session.commit()

    try:
        summary = apply_retention(session, now)
        session.commit()
        assert summary["hourly_results"] >= 1
        assert summary["daily_results"] >= 1
        assert summary["deleted_results"] >= 1
        assert summary["hourly_wifi"] >= 1
        assert summary["deleted_wifi"] >= 1

        rows = session.scalars(select(TestResult).where(TestResult.test_id == test.id)).all()
        assert len(rows) == 5
        raw = [row for row in rows if row.message is None]
        assert {row.external_id for row in raw} == {f"recent-{suffix}", f"within-{suffix}"}
        assert next(row for row in raw if row.external_id == f"recent-{suffix}").metrics["rtt_ms"] == 11

        hourlies = [row for row in rows if row.message == "Hourly average"]
        assert len(hourlies) == 2
        hourly = next(row for row in hourlies if row.started_at == datetime(2025, 10, 15, 8, 0, tzinfo=timezone.utc))
        aged = next(row for row in hourlies if row.started_at == datetime(2026, 4, 6, 12, 0, tzinfo=timezone.utc))
        assert aged.metrics["rtt_ms"] == 14
        assert hourly.started_at == datetime(2025, 10, 15, 8, 0, tzinfo=timezone.utc)
        assert hourly.status == ResultStatus.fail
        assert hourly.metrics["rtt_ms"] == 20
        assert hourly.stages[0]["duration_ms"] == 20
        assert hourly.stages[0]["status"] == "fail"

        daily = next(row for row in rows if row.message == "Daily average")
        assert daily.started_at == datetime(2025, 4, 15, 0, 0, tzinfo=timezone.utc)
        assert daily.status == ResultStatus.degraded
        assert daily.metrics["rtt_ms"] == 50

        scans = session.scalars(
            select(WifiObservation).where(WifiObservation.monitor_id == monitor.id)
        ).all()
        assert len(scans) == 1
        assert scans[0].rssi_dbm == -50
        assert scans[0].noise_dbm == -93
        assert scans[0].max_link_rate_mbps == 300
        assert scans[0].scanned_at == datetime(2025, 10, 15, 8, 0, tzinfo=timezone.utc)

        again = apply_retention(session, now)
        session.commit()
        assert again["hourly_results"] == 0
        assert again["daily_results"] == 0
        assert again["hourly_wifi"] == 0
        kept = session.scalars(select(TestResult).where(TestResult.test_id == test.id)).all()
        assert len(kept) == 5
    finally:
        session.execute(
            text("DELETE FROM test_results WHERE test_id = :tid"),
            {"tid": test.id},
        )
        session.execute(text("DELETE FROM tests WHERE id = :tid"), {"tid": test.id})
        session.execute(
            text("DELETE FROM wifi_observations WHERE monitor_id = :sid"),
            {"sid": monitor.id},
        )
        session.execute(text("DELETE FROM monitors WHERE id = :sid"), {"sid": monitor.id})
        session.execute(text("DELETE FROM networks WHERE group_id = :gid"), {"gid": group.id})
        session.execute(text("DELETE FROM groups WHERE id = :gid"), {"gid": group.id})
        session.commit()
        session.close()


def test_retention_commits_between_its_steps_when_given_a_checkpoint():
    # 2026-12-14: as one transaction it held row locks on the health rows it deleted for 16 minutes after a
    # restart, and every agent health report failed until it finished.
    engine = create_engine(
        os.environ.get("DATABASE_URL", "postgresql+psycopg://hns:hns-dev-password@127.0.0.1:55432/hns"),
        pool_pre_ping=True,
    )
    session = sessionmaker(bind=engine, expire_on_commit=False)()
    calls: list[int] = []
    try:
        apply_retention(session, datetime(2020, 1, 1, tzinfo=timezone.utc), checkpoint=lambda: calls.append(1))
    finally:
        session.rollback()
        session.close()
        engine.dispose()
    # The first checkpoint comes straight after the health rows are deleted, before the long roll-ups.
    assert len(calls) >= 6


def test_old_application_samples_become_one_row_per_hour(db):
    from app.models import Monitor, SyntheticRun, SyntheticSample
    from app.synthetic import rollup_samples

    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    windows = {
        "hourly_before": now - timedelta(days=60),
        "daily_before": now - timedelta(days=365),
        "delete_before": now - timedelta(days=730),
    }
    monitor_id = db.scalar(select(Monitor.id).where(Monitor.slug == db.info["monitor_slug"]))
    run = SyntheticRun(monitor_id=monitor_id, profile_slug="voip-g711", mode="continuous", links=["wired"], options={})
    db.add(run)
    db.flush()
    old_hour = datetime(2026, 3, 1, 9, 0, tzinfo=timezone.utc)
    recent = now - timedelta(days=3)
    for index, (at, rtt) in enumerate(
        [
            (old_hour + timedelta(minutes=5), 10.0),
            (old_hour + timedelta(minutes=25), 20.0),
            (old_hour + timedelta(minutes=45), 30.0),
            (old_hour + timedelta(hours=1, minutes=5), 40.0),
            (recent, 50.0),
        ]
    ):
        db.add(
            SyntheticSample(
                run_id=run.id,
                link="wired",
                sample_key=f"{index}:{int(at.timestamp())}",
                interval_index=index,
                recorded_at=at,
                rtt_ms=rtt,
                jitter_ms=1.0,
                loss_pct=0.0,
                verdict="pass",
                metrics={},
            )
        )
    db.commit()

    def stored() -> list[tuple[str, datetime, float]]:
        db.expire_all()
        rows = db.scalars(
            select(SyntheticSample).where(SyntheticSample.run_id == run.id).order_by(SyntheticSample.recorded_at)
        ).all()
        return [(row.sample_key.split(":")[0], row.recorded_at, row.rtt_ms) for row in rows]

    rollup_samples(db, **windows)
    db.commit()
    expected = [
        ("hour", old_hour, 20.0),
        ("hour", old_hour + timedelta(hours=1), 40.0),
        ("4", recent, 50.0),
    ]
    assert stored() == expected
    # A second run finds nothing left to average.
    rollup_samples(db, **windows)
    db.commit()
    assert stored() == expected


def test_a_full_day_of_application_samples_is_averaged(db):
    """A statement takes at most 65,535 values, and one day of samples is more rows than that."""
    from app.models import Monitor, SyntheticRun, SyntheticSample
    from app.synthetic import rollup_samples

    now = datetime(2026, 6, 1, 12, 0, tzinfo=timezone.utc)
    monitor_id = db.scalar(select(Monitor.id).where(Monitor.slug == db.info["monitor_slug"]))
    run = SyntheticRun(monitor_id=monitor_id, profile_slug="voip-g711", mode="continuous", links=["wired"], options={})
    db.add(run)
    db.flush()
    # The clean-up reads a week at a time, counted from a year before now: these all fall in the same week.
    first = datetime(2026, 3, 2, 0, 0, tzinfo=timezone.utc)
    samples = 66_000  # one a second: 18 whole hours and the first 20 minutes of the next
    db.execute(
        text(
            "INSERT INTO synthetic_samples"
            " (id, run_id, link, sample_key, interval_index, recorded_at, rtt_ms, jitter_ms, loss_pct, verdict, metrics)"
            " SELECT gen_random_uuid(), :run, 'wired', 'raw-' || n, n, :first + n * interval '1 second',"
            " 10, 1, 0, 'pass', '{}'::jsonb FROM generate_series(0, :samples - 1) AS n"
        ),
        {"run": run.id, "first": first, "samples": samples},
    )
    db.commit()

    rollup_samples(
        db,
        hourly_before=now - timedelta(days=60),
        daily_before=now - timedelta(days=365),
        delete_before=now - timedelta(days=730),
    )
    db.commit()

    db.expire_all()
    rows = db.scalars(
        select(SyntheticSample).where(SyntheticSample.run_id == run.id).order_by(SyntheticSample.recorded_at)
    ).all()
    assert [row.recorded_at for row in rows] == [first + timedelta(hours=hour) for hour in range(19)]
    assert all(row.sample_key.startswith("hour:") and row.rtt_ms == 10.0 for row in rows)


def test_a_slow_clean_up_leaves_a_warning_in_the_log(monkeypatch, caplog):
    from app.services import retention

    clock = iter([0.0, 75.0])
    monkeypatch.setattr(retention, "apply_retention", lambda *args, **kwargs: {})
    monkeypatch.setattr(retention, "monotonic", lambda: next(clock))
    with caplog.at_level("WARNING", logger=retention.log.name):
        retention.run_retention()
    assert "measurement retention took 75 seconds" in caplog.text
