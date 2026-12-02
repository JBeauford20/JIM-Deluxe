"""
Ad calendar table (2026-12-02). One row per ad line on the retailer's ad and promo calendar.
The rows are loaded from the calendar workbook by a separate loader; this file only creates
the table. Stores are not saved on the row: scope (markets, regions, merchants, division) is
resolved against the store master each run (workers/ad_calendar.py).

Idempotent. Dry-run by default:
  python -I backend/migrations/ad_calendar_2026_12_02.py
  python -I backend/migrations/ad_calendar_2026_12_02.py --apply
"""
import argparse
import os

import psycopg2

DDL = """
CREATE TABLE IF NOT EXISTS ad_calendar (
    id                 bigserial PRIMARY KEY,
    ad_year            integer NOT NULL,
    month_label        text,
    division           text,
    merchants          text[],
    region_label       text,
    region_names       text[],
    market_numbers     integer[],
    item               text NOT NULL,
    family             text,
    sku_id             bigint,
    ad_description     text,
    ad_type            text,
    ad_retail          numeric,
    ad_cost            numeric,
    ship_week_text     text,
    ship_weeks         date[],
    start_date         date,
    end_date           date,
    store_count_stated integer,
    qty_per_store      integer,
    unit_need          integer,
    signage_version    text,
    signage            text,
    status             text NOT NULL DEFAULT 'needs_review',
    review_note        text,
    source_file        text,
    source_row         integer,
    loaded_at          timestamptz NOT NULL DEFAULT now(),
    loaded_by          text
);
CREATE INDEX IF NOT EXISTS ad_calendar_dates ON ad_calendar (start_date, end_date);
ALTER TABLE ad_calendar ENABLE ROW LEVEL SECURITY;
"""

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args()
    print(DDL)
    if a.apply:
        c = psycopg2.connect(os.environ["SUPABASE_DB_URL"])
        c.cursor().execute(DDL)
        c.commit()
        print("applied")
    else:
        print("dry run: nothing changed (--apply to create)")
