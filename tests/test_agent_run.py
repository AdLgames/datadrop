"""Tier 0 acceptance: lifecycle, atomic checkpoint, deadline/resume, drift, storage guard."""

import psycopg
import pytest

from agents import _common, selftest
from agents._common import EXIT_DRIFT, EXIT_OK, AgentRun, DriftPolicy, StorageFull

pytestmark = pytest.mark.db


def runs(conn, job_key):
    return conn.execute(
        "SELECT status, rows_seen, rows_written, detail, finished_at IS NOT NULL "
        "FROM ingestion_runs WHERE job_key = %s ORDER BY run_id",
        (job_key,),
    ).fetchall()


def test_ok_run_is_recorded_and_sources_synced(conn):
    with AgentRun("t:ok", conn=conn) as run:
        run.seen(3)
        run.written(2)
        run.complete()
    assert run.exit_code == EXIT_OK
    status, seen, written, _, finished = runs(conn, "t:ok")[0]
    assert (status, seen, written, finished) == ("ok", 3, 2, True)
    assert conn.execute("SELECT count(*) FROM sources").fetchone()[0] >= 1


def test_exception_marks_error_and_propagates(conn):
    with pytest.raises(ValueError), AgentRun("t:err", conn=conn):
        raise ValueError("nope")
    status, *_, detail, finished = runs(conn, "t:err")[0]
    assert status == "error" and "nope" in detail["error"] and finished


def test_checkpoint_commits_atomically_with_data(conn):
    conn.execute("CREATE TABLE t_data (x INT)")
    with AgentRun("t:atomic", conn=conn) as run:
        with run.tx() as cur:
            cur.execute("INSERT INTO t_data VALUES (1)")
            run.checkpoint.set(cur, "1")
        with pytest.raises(RuntimeError), run.tx() as cur:
            cur.execute("INSERT INTO t_data VALUES (2)")
            run.checkpoint.set(cur, "2")
            raise RuntimeError("crash mid-page")
        assert run.checkpoint.get()["cursor_val"] == "1"
    assert conn.execute("SELECT array_agg(x) FROM t_data").fetchone()[0] == [1]


def test_deadline_gives_partial_and_exit_0(conn, clock):
    with AgentRun("t:deadline", deadline_min=1, conn=conn, clock=clock) as run:
        assert not run.out_of_time()
        clock.advance(61)
        assert run.out_of_time()
    assert run.exit_code == EXIT_OK
    status, *_, detail, _ = runs(conn, "t:deadline")[0]
    assert status == "partial" and detail["reason"] == "deadline"


def test_deadline_from_env(monkeypatch, conn):
    monkeypatch.setenv("DEADLINE_MIN", "0.5")
    assert AgentRun("t:env", conn=conn).deadline_s == 30


def test_selftest_resumes_without_skipping_or_repeating(conn, monkeypatch):
    """Interrupt after some pages via the deadline, re-run until done."""
    ticks = iter(range(10_000))  # every clock read advances 1 s; deadline 0.05 min = 3 s
    original = AgentRun.__init__

    def patched(self, *a, **kw):
        kw["clock"] = lambda: float(next(ticks))
        original(self, *a, **kw)

    monkeypatch.setattr(AgentRun, "__init__", patched)

    def cursor():
        row = conn.execute("SELECT cursor_val FROM sync_state WHERE job_key='selftest'").fetchone()
        return row[0] if row else None

    codes = [selftest.run(["--pages", "10", "--deadline-min", "0.05", "--reset"], conn=conn)]
    while cursor() != "10" and len(codes) < 20:
        codes.append(selftest.run(["--pages", "10", "--deadline-min", "0.05"], conn=conn))

    pages = conn.execute("SELECT page, writes FROM selftest_pages ORDER BY page").fetchall()
    assert [p for p, _ in pages] == list(range(10))
    assert all(w == 1 for _, w in pages)
    assert set(codes) == {EXIT_OK}
    statuses = [r[0] for r in runs(conn, "selftest")]
    assert "partial" in statuses and statuses[-1] == "ok" and len(statuses) > 1


def _seed_history(conn, job_key, counts):
    for n in counts:
        conn.execute(
            "INSERT INTO ingestion_runs (job_key, status, rows_seen, finished_at) "
            "VALUES (%s, 'ok', %s, now())",
            (job_key, n),
        )


@pytest.mark.parametrize(
    ("seen", "expect"), [(100, "ok"), (69, "drift_warn"), (151, "drift_warn"), (71, "ok")]
)
def test_snapshot_drift(conn, seen, expect):
    _seed_history(conn, "t:snap", [100, 100, 90, 110, 100, 5])  # median of last 5 = 100
    conn.execute(
        "UPDATE ingestion_runs SET started_at = started_at - interval '1 day' WHERE rows_seen = 5"
    )  # oldest: outside the window
    with AgentRun("t:snap", drift=DriftPolicy("snapshot"), conn=conn) as run:
        run.seen(seen)
        run.complete()
    assert run.status == expect
    assert run.exit_code == (EXIT_DRIFT if expect == "drift_warn" else EXIT_OK)


def test_snapshot_drift_needs_history(conn):
    _seed_history(conn, "t:snap2", [100, 100])
    with AgentRun("t:snap2", drift=DriftPolicy("snapshot"), conn=conn) as run:
        run.seen(1)
        run.complete()
    assert run.status == "ok"


def test_incremental_zero_new_rows_is_not_drift(conn):
    with AgentRun("t:inc", drift=DriftPolicy("incremental"), conn=conn) as run:
        run.seen(0)
        run.report_totals(source_total=500, db_total=500)
        run.complete()
    assert run.status == "ok" and run.exit_code == EXIT_OK


def test_incremental_count_mismatch_is_drift(conn):
    with AgentRun("t:inc2", drift=DriftPolicy("incremental"), conn=conn) as run:
        run.report_totals(source_total=500, db_total=100)
        run.complete()
    assert run.status == "drift_warn" and run.exit_code == EXIT_DRIFT
    detail = runs(conn, "t:inc2")[0][3]
    assert detail["drift"] == "incremental" and detail["ratio"] == 0.2


def test_partial_deadline_run_skips_drift(conn, clock):
    _seed_history(conn, "t:snap3", [100] * 5)
    with AgentRun(
        "t:snap3", drift=DriftPolicy("snapshot"), deadline_min=1, conn=conn, clock=clock
    ) as run:
        run.seen(10)
        clock.advance(120)
        run.out_of_time()
    assert run.status == "partial"


def test_storage_warn_marks_partial_and_opens_issue(conn, monkeypatch):
    monkeypatch.setattr(_common, "STORAGE_WARN_BYTES", 1)
    issues = []
    monkeypatch.setattr(_common, "open_or_update_issue", lambda **kw: issues.append(kw))
    with AgentRun("t:storage", conn=conn) as run:
        with run.tx() as cur:
            cur.execute("SELECT 1")
        run.complete()
    assert run.status == "partial" and run.exit_code == EXIT_OK
    assert len(issues) == 1 and "800 MB" in issues[0]["title"]


def test_storage_refuse_blocks_run(conn, monkeypatch):
    monkeypatch.setattr(_common, "STORAGE_REFUSE_BYTES", 1)
    with pytest.raises(StorageFull), AgentRun("t:full", conn=conn):
        pass
    assert runs(conn, "t:full")[0][0] == "error"


def test_selftest_fail_and_drift_exit_codes(conn):
    with pytest.raises(RuntimeError):
        selftest.run(["--reset", "--fail"], conn=conn)
    assert selftest.run(["--reset", "--drift"], conn=conn) == EXIT_DRIFT


def test_one_connection_per_run(db_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_url)
    with AgentRun("t:conn") as run:
        c = run.conn
    assert c.closed
    with psycopg.connect(db_url) as check:
        assert (
            check.execute("SELECT status FROM ingestion_runs WHERE job_key='t:conn'").fetchone()[0]
            == "ok"
        )


def test_jsonb_adapt_in_checkpoint_extra(conn):
    with AgentRun("t:extra", conn=conn) as run, run.tx() as cur:
        run.checkpoint.set(cur, "c", extra={"a": [1, 2]})
    extra = conn.execute("SELECT extra FROM sync_state WHERE job_key='t:extra'").fetchone()[0]
    assert extra == {"a": [1, 2]}


def _kill(db_url, pid):
    with psycopg.connect(db_url, autocommit=True) as admin:
        admin.execute("SELECT pg_terminate_backend(%s)", (pid,))


def test_reconnects_after_server_closed_idle_connection(db_url, monkeypatch):
    # Neon suspends an idle compute and terminates its connections (seen in A5's first
    # run, during a long rate-limited HTTP phase)
    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setattr(_common, "IDLE_RECHECK_S", 0.0)
    with AgentRun("t:revive") as run:
        _kill(db_url, run.conn.info.backend_pid)
        with run.tx() as cur:
            run.checkpoint.set(cur, "after-reconnect")
        run.complete()
    with psycopg.connect(db_url) as check:
        status, detail = check.execute(
            "SELECT status, detail FROM ingestion_runs WHERE job_key='t:revive'"
        ).fetchone()
        cursor = check.execute(
            "SELECT cursor_val FROM sync_state WHERE job_key='t:revive'"
        ).fetchone()[0]
    assert status == "ok" and detail["reconnects"] == 1 and cursor == "after-reconnect"


def test_run_row_written_after_connection_lost_mid_run(db_url, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", db_url)
    with pytest.raises(psycopg.OperationalError), AgentRun("t:lost") as run:
        _kill(db_url, run.conn.info.backend_pid)
        run.conn.execute("SELECT 1")  # not idle long: the error reaches the agent
    with psycopg.connect(db_url) as check:
        status, detail = check.execute(
            "SELECT status, detail FROM ingestion_runs WHERE job_key='t:lost'"
        ).fetchone()
    assert status == "error" and detail["reconnects"] == 1


def test_borrowed_connection_is_never_replaced(conn, monkeypatch):
    monkeypatch.setattr(_common, "IDLE_RECHECK_S", 0.0)
    with AgentRun("t:borrowed", conn=conn) as run:
        assert run.conn is conn
