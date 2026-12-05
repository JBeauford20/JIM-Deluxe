"""
Routing check on the In Limbo screen — 2026-12-04 (Josh).

Adds one table (additive; nothing existing is changed or dropped):

  routing_checks  — each preliminary load plan routing pasted or uploaded against an order,
                    with the result of the drops-per-truck check at that moment. The newest
                    row per order is the one shown. It never replaces the order's loads: the
                    routing Workbook import stays the only thing that does that.

Without this table the check still runs and shows its result; it just is not kept.

Reads SUPABASE_DB_URL from env. Safe to re-run.
Run:  python backend/migrations/routing_check_2026_12_04.py            (dry run: prints the plan)
      python backend/migrations/routing_check_2026_12_04.py --apply
"""
import os
import sys

import psycopg2

DDL = """
CREATE TABLE IF NOT EXISTS routing_checks (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id      uuid NOT NULL REFERENCES recommendation_runs(id) ON DELETE CASCADE,
    created_by  text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    source      text NOT NULL,                 -- 'paste' | 'workbook'
    filename    text,
    max_drops   int NOT NULL,
    entries     jsonb NOT NULL,                -- [{"store_id", "route", "drop", "carts", "ship", "deliv"}]
    result      jsonb NOT NULL                 -- services/routing_check.analyze() output
);
CREATE INDEX IF NOT EXISTS routing_checks_run_idx ON routing_checks (run_id, created_at DESC);
ALTER TABLE routing_checks ENABLE ROW LEVEL SECURITY;
"""


def main(apply: bool):
    dsn = os.environ.get("SUPABASE_DB_URL")
    if not dsn:
        raise SystemExit("SUPABASE_DB_URL is not set")
    if not apply:
        print("DRY RUN. Would create: routing_checks (+ index, row level security on). Re-run with --apply.")
        return
    conn = psycopg2.connect(dsn)
    try:
        cur = conn.cursor()
        cur.execute(DDL)
        conn.commit()
        cur.execute("SELECT to_regclass('routing_checks')")
        print(f"  table routing_checks: {'OK' if cur.fetchone()[0] else 'MISSING'}")
    finally:
        conn.close()


if __name__ == "__main__":
    main("--apply" in sys.argv)
