"""
Automated emails + leadership order review ("In Limbo") — 2026-12-02 (Josh).

Adds (all additive; nothing existing is changed or dropped):

  email_lists      — who gets which automatic email. One row per audience. Each list has its
                     own on/off switch, OFF until someone turns it on, so applying this
                     migration sends nothing.
  email_outbox     — + html, attachments, cc (attachments are stored as a recipe
                     [{"doc": "...", "run_id": "..."}] and rebuilt at send time, never as bytes).
  run_reviews      — a reviewer's sign-off on an order (approved / changes_requested).
  run_feedback     — feedback a reviewer pasted against an order, with the AI's reading of it.
  feedback_items   — the individual points pulled out of that feedback: answered now, or
                     carried to the next order until someone closes them.
  weekly_digests   — the Friday 06:00 Central write-up; week_key is unique so it is written
                     and sent once per week even with several servers running.
  deploy_log       — which code version each server started on (feeds the weekly write-up).

Reads SUPABASE_DB_URL from env. Safe to re-run.
Run:  python backend/migrations/notifications_review_2026_12_02.py            (dry run: prints the plan)
      python backend/migrations/notifications_review_2026_12_02.py --apply
"""
import json
import os
import sys

import psycopg2

DDL = """
CREATE TABLE IF NOT EXISTS email_lists (
    list_key    text PRIMARY KEY,
    label       text NOT NULL,
    description text,
    recipients  jsonb NOT NULL DEFAULT '[]'::jsonb,     -- [{"email": "...", "name": "..."}]
    enabled     boolean NOT NULL DEFAULT false,
    sort_order  int NOT NULL DEFAULT 0,
    updated_by  text,
    updated_at  timestamptz
);
ALTER TABLE email_lists ENABLE ROW LEVEL SECURITY;

ALTER TABLE email_outbox ADD COLUMN IF NOT EXISTS html        text;
ALTER TABLE email_outbox ADD COLUMN IF NOT EXISTS attachments jsonb;
ALTER TABLE email_outbox ADD COLUMN IF NOT EXISTS cc          text;

CREATE TABLE IF NOT EXISTS run_reviews (
    id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id         uuid NOT NULL REFERENCES recommendation_runs(id) ON DELETE CASCADE,
    reviewer_email text NOT NULL,
    verdict        text NOT NULL CHECK (verdict IN ('approved', 'changes_requested')),
    note           text,
    created_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_reviews_run ON run_reviews(run_id, created_at DESC);
ALTER TABLE run_reviews ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS run_feedback (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_id       uuid NOT NULL REFERENCES recommendation_runs(id) ON DELETE CASCADE,
    author_email text NOT NULL,
    body         text NOT NULL,
    ai_status    text NOT NULL DEFAULT 'pending',     -- pending | done | failed
    ai_model     text,
    ai_reply     text,
    ai_error     text,
    ai_at        timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS run_feedback_run ON run_feedback(run_id, created_at);
ALTER TABLE run_feedback ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS feedback_items (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    feedback_id  uuid NOT NULL REFERENCES run_feedback(id) ON DELETE CASCADE,
    run_id       uuid NOT NULL REFERENCES recommendation_runs(id) ON DELETE CASCADE,
    kind         text NOT NULL,                       -- question | change_request | data_issue | decision_needed | note
    summary      text NOT NULL,
    answer       text,
    next_order   text,                                -- what to do differently on the next order
    status       text NOT NULL DEFAULT 'open',        -- answered | open | done | dismissed
    resolution   text,
    resolved_by  text,
    resolved_at  timestamptz,
    created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS feedback_items_status ON feedback_items(status, created_at);
ALTER TABLE feedback_items ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS weekly_digests (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    week_key    date NOT NULL UNIQUE,                 -- the Friday the write-up is for
    status      text NOT NULL DEFAULT 'writing',      -- writing | written | sent | queued | failed
    trigger     text,                                 -- schedule | manual
    model       text,
    ai_written  boolean,
    subject     text,
    facts       jsonb,
    content     jsonb,
    html        text,
    body_text   text,
    error       text,
    created_at  timestamptz NOT NULL DEFAULT now(),
    sent_at     timestamptz
);
ALTER TABLE weekly_digests ENABLE ROW LEVEL SECURITY;

CREATE TABLE IF NOT EXISTS deploy_log (
    sha         text NOT NULL,
    environment text NOT NULL DEFAULT '',
    message     text,
    branch      text,
    first_seen  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (sha, environment)
);
ALTER TABLE deploy_log ENABLE ROW LEVEL SECURITY;
"""

T = "@theplantcompany.com"
# Seeded from the role roster Josh gave on 2026-11-18. Lists with no known addresses start
# empty. Every list starts switched OFF.
LISTS = [
    ("weekly_digest", "Weekly engine write-up", 10,
     "The AI-written Friday 06:00 Central summary of decisions and changes to the engine.", []),
    ("routing", "Routing and logistics", 20,
     "Stores and Carts, sent when an order is released.", []),
    ("operations", "Operations (pack and floor)", 30,
     "Pack plan (with the bulk base-build tabs) and floor sheets, sent when an order is released and routed.", []),
    ("leadership", "Leadership", 40,
     "The leadership document and release summary, sent when an order is released.",
     [{"email": "jvanwingerden" + T, "name": "Jason VanWingerden"},
      {"email": "fpaul" + T, "name": "Frank Paul"},
      {"email": "dthorne" + T, "name": "Dave Thorne"}]),
    ("production", "Production", 50,
     "The production review, sent when an order is released.", []),
    ("reviewers", "Order reviewers", 60,
     "People who sign off orders on the In Limbo screen. This list controls access to approve; "
     "it is not an email audience.",
     [{"email": "jvanwingerden" + T, "name": "Jason VanWingerden"},
      {"email": "mtreiber" + T, "name": "Mike Treiber"}]),
]


def main(apply: bool):
    dsn = os.environ.get("SUPABASE_DB_URL")
    if not dsn:
        raise SystemExit("SUPABASE_DB_URL is not set")
    if not apply:
        print("DRY RUN. Would create: email_lists, run_reviews, run_feedback, feedback_items, "
              "weekly_digests, deploy_log; add email_outbox.html/attachments/cc; seed "
              f"{len(LISTS)} email lists (all switched off). Re-run with --apply.")
        return
    conn = psycopg2.connect(dsn)
    try:
        cur = conn.cursor()
        cur.execute(DDL)
        for key, label, order, desc, rcpts in LISTS:
            cur.execute("""INSERT INTO email_lists (list_key, label, description, recipients, sort_order)
                           VALUES (%s, %s, %s, %s::jsonb, %s) ON CONFLICT (list_key) DO NOTHING""",
                        (key, label, desc, json.dumps(rcpts), order))
        conn.commit()
        for tbl in ("email_lists", "run_reviews", "run_feedback", "feedback_items",
                    "weekly_digests", "deploy_log"):
            cur.execute("SELECT to_regclass(%s)", (tbl,))
            print(f"  table {tbl}: {'OK' if cur.fetchone()[0] else 'MISSING'}")
        cur.execute("SELECT list_key, enabled, jsonb_array_length(recipients) FROM email_lists ORDER BY sort_order")
        for r in cur.fetchall():
            print(f"  list {r[0]}: enabled={r[1]} recipients={r[2]}")
    finally:
        conn.close()


if __name__ == "__main__":
    main("--apply" in sys.argv)
