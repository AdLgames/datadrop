"""Refresh the analysis layer (sql/004_views.sql) and record its row counts.

Runs at the end of `03 weekly water`, after ea_water_quality. refresh_analysis_views(),
a SECURITY DEFINER function owned by the migration role, rebuilds site_upstream_sources
(v_upstream_sources for every surface-water site), so the least-privilege ingest role
can run it. The plain views are counted too, so every run's detail shows what the
analysis layer returns.

Drift: snapshot on the rebuilt rows (a collapse to a fraction of the usual size means an
input table was emptied or the river network broke).
"""

from __future__ import annotations

import argparse
import logging

import psycopg

from agents._common import AgentRun, DriftPolicy, entrypoint

log = logging.getLogger("agents.refresh_views")

JOB_KEY = "analysis_views:refresh"
DRIFT = DriftPolicy("snapshot")
# Plain views: counted, not rebuilt.
COUNTED_VIEWS = ("v_sources_in_spz", "v_pfas_site_summary")


def run(*, conn: psycopg.Connection | None = None, deadline_min: float | None = None) -> int:
    with AgentRun(JOB_KEY, deadline_min=deadline_min, drift=DRIFT, conn=conn) as run_:
        counts: dict[str, int] = {}
        with run_.tx() as cur:
            cur.execute("SELECT view_name, n_rows FROM refresh_analysis_views()")
            refreshed = {name: int(n) for name, n in cur.fetchall()}
            counts.update(refreshed)
            for view in COUNTED_VIEWS:
                cur.execute(f"SELECT count(*) FROM {view}")  # names are constants above
                counts[view] = int(cur.fetchone()[0])
            cur.execute("SELECT count(DISTINCT site_code) FROM site_upstream_sources")
            counts["sites_with_upstream_indicators"] = int(cur.fetchone()[0])
        for name, n in counts.items():
            log.info("%s: %d rows", name, n)
        run_.detail["rows"] = counts
        run_.seen(sum(refreshed.values()))
        run_.complete()
    return run_.exit_code


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--deadline-min", type=float, default=None)
    args = ap.parse_args()
    return run(deadline_min=args.deadline_min)


if __name__ == "__main__":
    raise SystemExit(entrypoint(main))
