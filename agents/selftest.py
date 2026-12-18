"""Synthetic agent for the Tier 0 acceptance checks (CLAUDE.md §10).

Works through N fake pages, one transaction per page (data + checkpoint), stops
at its own deadline and resumes from the checkpoint on the next run. Writes only
to its own table, selftest_pages (created in sql/001_init.sql).

    python -m agents.selftest [--pages N] [--page-seconds S] [--fail] [--drift] [--reset]

--fail   raise after the first page (tests the error path and the failure issue)
--drift  report a snapshot far below history (tests the drift path: exit 2)
--reset  clear the checkpoint and the table first
"""

from __future__ import annotations

import argparse
import logging
import time

from agents._common import AgentRun, DriftPolicy, entrypoint

log = logging.getLogger("agents.selftest")
JOB_KEY = "selftest"


def run(argv: list[str] | None = None, conn=None, sleep=time.sleep) -> int:
    ap = argparse.ArgumentParser(prog="agents.selftest")
    ap.add_argument("--pages", type=int, default=10)
    ap.add_argument("--page-seconds", type=float, default=0.0)
    ap.add_argument("--fail", action="store_true")
    ap.add_argument("--drift", action="store_true")
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args(argv)

    policy = DriftPolicy("incremental") if args.drift else DriftPolicy("none")
    with AgentRun(JOB_KEY, deadline_min=args.deadline_min, drift=policy, conn=conn) as run:
        if args.reset:
            with run.tx() as cur:
                cur.execute("DELETE FROM selftest_pages")
                run.checkpoint.clear(cur)
        state = run.checkpoint.get()
        start = int(state["cursor_val"] or 0)
        log.info("resuming at page %d of %d", start, args.pages)
        for page in range(start, args.pages):
            if run.out_of_time():
                break
            sleep(args.page_seconds)
            with run.tx() as cur:
                cur.execute(
                    "INSERT INTO selftest_pages (page) VALUES (%s) "
                    "ON CONFLICT (page) DO UPDATE SET writes = selftest_pages.writes + 1",
                    (page,),
                )
                run.checkpoint.set(cur, str(page + 1))
            run.seen(1)
            run.written(1)
            if args.fail:
                raise RuntimeError("selftest --fail: deliberate failure after first page")
        else:
            run.complete()
        if args.drift:
            run.report_totals(source_total=args.pages * 100, db_total=args.pages)
    return run.exit_code


def main() -> int:
    return run()


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
