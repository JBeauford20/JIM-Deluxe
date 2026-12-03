"""
The weekly engine write-up: every Friday at 06:00 Central (Josh, 2026-12-02).

gather()  collects what happened in the last 7 days from records the engine already keeps:
          policy changes (with the reason the person gave), scenarios, orders written /
          released / discarded, reviewer sign-offs and feedback, AI review verdicts, code
          versions deployed, data freshness, and mail that failed to send.
compose() hands those facts to Claude Fable 5.2 and asks for the sections Josh named.
          The AI may only use the facts; with no AI available a plain computed version is
          written instead and the email says so.
render()  subject + HTML + text. The header states that the email is AI generated, by which
          model, and that it is scheduled for Fridays 06:00 Central.
run()     claims the week (weekly_digests.week_key is unique, so several servers or a restart
          cannot write it twice), writes, sends to the 'weekly_digest' list, records the result.
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from html import escape as E
from zoneinfo import ZoneInfo

from fastapi import HTTPException

from db import get_db, cursor
from services import emails

CENTRAL = ZoneInfo("America/Chicago")
SEND_WEEKDAY, SEND_HOUR = 4, 6            # Friday, 06:00 Central
CATCH_UP_HOURS = 12                       # a server that was down at 06:00 still sends until 18:00
SCHEDULE_TEXT = "every Friday at 06:00 Central Time"

SECTIONS = (("changes", "Decisions and changes made this week, and why"),
            ("high_points", "5 high points"),
            ("needs_attention", "5 areas that still need attention"),
            ("decisions_to_make", "Decisions still to be made"),
            ("missing_data", "Missing data"),
            ("proposed_gaps", "Proposed gaps"),
            ("improvements", "Ways we can make this better"))


def due_week_key(now: datetime | None = None):
    """The Friday date if `now` is inside this week's send window, else None."""
    now = (now or datetime.now(CENTRAL)).astimezone(CENTRAL)
    if now.weekday() != SEND_WEEKDAY or not (SEND_HOUR <= now.hour < SEND_HOUR + CATCH_UP_HOURS):
        return None
    return now.date()


def next_send(now: datetime | None = None) -> datetime:
    now = (now or datetime.now(CENTRAL)).astimezone(CENTRAL)
    d = now.replace(hour=SEND_HOUR, minute=0, second=0, microsecond=0)
    d += timedelta(days=(SEND_WEEKDAY - now.weekday()) % 7)
    if d <= now:
        d += timedelta(days=7)
    return d


# ── facts ────────────────────────────────────────────────────────────────────
def _try(cur, sql, params=()):
    """Optional query: a table or column that is not there yet must not sink the write-up."""
    cur.execute("SAVEPOINT wd")
    try:
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute("RELEASE SAVEPOINT wd")
        return rows
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT wd")
        return None


def gather(cur, end: datetime | None = None, days: int = 7) -> dict:
    end = end or datetime.now(CENTRAL)
    start = end - timedelta(days=days)
    w = (start, end)
    f = {"period": {"from": start.isoformat(timespec="minutes"), "to": end.isoformat(timespec="minutes")},
         "unavailable": []}

    def q(name, sql, params=w):
        rows = _try(cur, sql, params)
        if rows is None:
            f["unavailable"].append(name)
            return []
        return rows

    policy = []
    try:
        from services import settings_catalog as cat
    except Exception:
        cat = None
    for r in q("policy_changes", """SELECT entity_id AS key, action, user_email, created_at FROM change_log
                                    WHERE entity = 'ipr_setting' AND created_at >= %s AND created_at < %s
                                    ORDER BY created_at"""):
        try:
            a = json.loads(r["action"])
        except Exception:
            a = {"note": r["action"]}
        e = (cat.BY_KEY.get(r["key"]) if cat else None) or {}
        policy.append({"setting": e.get("label", r["key"]), "key": r["key"], "by": r["user_email"],
                       "at": r["created_at"], "old": a.get("old"), "new": a.get("new"),
                       "reason": a.get("reason") or a.get("note")})
    f["policy_changes"] = policy

    f["scenarios"] = q("scenarios", """SELECT name, shipping_week, status, interpretation, created_by,
                                              approved_by, approved_at, reject_reason
                                       FROM planning_scenarios
                                       WHERE created_at >= %s AND created_at < %s OR
                                             (approved_at >= %s AND approved_at < %s)
                                       ORDER BY created_at""", w + w)

    runs = q("orders", """SELECT id, shipping_week, run_at, status, pipeline_status, routing_status,
                                 finalized_at, stores_served, total_carts, total_units, created_by,
                                 ipr_summary->'objective' AS objective,
                                 ipr_summary->'cart_economics' AS cart_economics,
                                 ipr_summary->'data_quality' AS data_quality,
                                 ipr_summary->'counts' AS counts
                          FROM recommendation_runs
                          WHERE engine_version = 'v2' AND (run_at >= %s AND run_at < %s
                                OR finalized_at >= %s AND finalized_at < %s)
                          ORDER BY run_at""", w + w)
    for r in runs:
        r["id"] = str(r["id"])
        o, ce = r.pop("objective") or {}, r.pop("cart_economics") or {}
        r["expected_weekly_sales"] = o.get("expected_weekly_retail")
        r["weekly_sales_goal"] = o.get("minimum_weekly_retail")
        r["gap_to_goal"] = o.get("gap_to_minimum")
        r["order_value_wholesale"] = ce.get("wholesale_value")
        r["freight_pct"] = ce.get("freight_pct")
        r["avg_cart_fill"] = ce.get("avg_tray_fill_shipping")
    f["orders"] = runs

    f["order_events"] = q("order_events", """SELECT c.created_at, c.action, c.user_email, r.shipping_week
                                             FROM change_log c LEFT JOIN recommendation_runs r ON r.id = c.run_id
                                             WHERE c.entity = 'run' AND c.created_at >= %s AND c.created_at < %s
                                               AND (c.action ILIKE 'released%%' OR c.action ILIKE 'discarded%%'
                                                    OR c.action ILIKE 'reopened%%' OR c.action ILIKE 'release BLOCKED%%')
                                             ORDER BY c.created_at""")
    f["manual_edits"] = q("manual_edits", """SELECT c.entity, COUNT(*) AS edits, COUNT(DISTINCT c.user_email) AS people
                                             FROM change_log c
                                             WHERE c.created_at >= %s AND c.created_at < %s
                                               AND c.entity NOT IN ('ipr_setting', 'run', 'presence')
                                             GROUP BY 1 ORDER BY 2 DESC LIMIT 12""")
    f["decision_counts"] = q("decision_counts", """SELECT r.shipping_week, d.decision_type, COUNT(*) AS n,
                                                          COUNT(DISTINCT d.store_id) AS stores
                                                   FROM run_decisions d JOIN recommendation_runs r ON r.id = d.run_id
                                                   WHERE r.run_at >= %s AND r.run_at < %s
                                                     AND COALESCE(r.status, '') NOT IN ('cancelled', 'canceled', 'failed')
                                                   GROUP BY 1, 2 ORDER BY 1, 3 DESC""")
    f["ai_reviews"] = q("ai_reviews", """SELECT a.kind, a.verdict, a.created_at, r.shipping_week,
                                                a.report->>'summary' AS summary
                                         FROM ipr_ai_reviews a JOIN recommendation_runs r ON r.id = a.run_id
                                         WHERE a.created_at >= %s AND a.created_at < %s
                                           AND a.kind IN ('review', 'scenario_audit', 'consolidation')
                                         ORDER BY a.created_at""")
    f["sign_offs"] = q("sign_offs", """SELECT v.reviewer_email, v.verdict, v.note, v.created_at, r.shipping_week
                                       FROM run_reviews v JOIN recommendation_runs r ON r.id = v.run_id
                                       WHERE v.created_at >= %s AND v.created_at < %s ORDER BY v.created_at""")
    f["feedback_open"] = q("feedback_open", """SELECT i.kind, i.summary, i.next_order, i.created_at, r.shipping_week,
                                                      fb.author_email
                                               FROM feedback_items i JOIN run_feedback fb ON fb.id = i.feedback_id
                                               JOIN recommendation_runs r ON r.id = i.run_id
                                               WHERE i.status = 'open' ORDER BY i.created_at LIMIT 40""", ())
    f["feedback_closed_this_week"] = q("feedback_closed", """SELECT i.kind, i.summary, i.status, i.resolution, i.resolved_by
                                                            FROM feedback_items i
                                                            WHERE i.resolved_at >= %s AND i.resolved_at < %s
                                                            ORDER BY i.resolved_at LIMIT 40""")
    f["awaiting_sign_off"] = q("awaiting_sign_off", """SELECT r.shipping_week, r.run_at, r.status, r.finalized_at
                                                       FROM recommendation_runs r
                                                       WHERE r.engine_version = 'v2' AND r.run_at >= now() - interval '56 days'
                                                         AND COALESCE(r.status, '') NOT IN
                                                             ('cancelled', 'canceled', 'failed', 'rejected', 'superseded', 'deleted')
                                                         AND NOT EXISTS (SELECT 1 FROM run_reviews v
                                                                         WHERE v.run_id = r.id AND v.verdict = 'approved')
                                                       ORDER BY r.run_at DESC LIMIT 12""", ())
    f["pending_approvals"] = {
        "scenarios": q("pending_scenarios", """SELECT name, shipping_week, created_by FROM planning_scenarios
                                               WHERE status = 'pending' ORDER BY shipping_week LIMIT 20""", ()),
        "reactivations": q("pending_reactivations", """SELECT store_id, ipr_family, status, requested_at
                                                       FROM ipr_reactivations
                                                       WHERE status IN ('pending_dsm', 'pending_director')
                                                       ORDER BY requested_at LIMIT 20""", ()),
    }
    f["code_versions_deployed"] = q("deploys", """SELECT sha, environment, branch, message, first_seen FROM deploy_log
                                                  WHERE first_seen >= %s AND first_seen < %s ORDER BY first_seen""")
    fresh = q("data_freshness", "SELECT MAX(sale_date) AS sales_through FROM sales", ())
    st = (fresh[0] if fresh else {}).get("sales_through")
    f["data"] = {"sales_through": st, "sales_age_days": (end.date() - st).days if st else None,
                 "missing_wholesale_price": q("missing_price", """SELECT COUNT(*) AS skus FROM skus
                                                                  WHERE COALESCE(wholesale_price_whl, 0) = 0
                                                                    AND COALESCE(is_active, true)""", ()),
                 "stores_without_dsm_email": q("stores_no_dsm", """SELECT COUNT(*) AS stores FROM stores
                                                                   WHERE COALESCE(dsm_email, '') = ''""", ())}
    f["email_problems"] = q("email_problems", """SELECT kind, status, COUNT(*) AS n, MAX(error) AS last_error
                                                 FROM email_outbox
                                                 WHERE created_at >= %s AND created_at < %s AND status <> 'sent'
                                                 GROUP BY 1, 2 ORDER BY 3 DESC""")
    f["email_lists_switched_off"] = [r["label"] for r in q(
        "email_lists", "SELECT label FROM email_lists WHERE NOT enabled AND list_key <> 'reviewers' ORDER BY sort_order", ())]
    return json.loads(json.dumps(f, default=str))     # plain JSON types from here on


# ── the AI write-up ──────────────────────────────────────────────────────────
PROMPT = """You are writing the weekly status email for the TPC IPR Engine, the system The Plant
Company uses to write its weekly Home Depot replenishment orders. The readers are the company's
leadership and the people who run the engine: senior, busy, and mostly not technical. They read
this once on Friday morning to learn what changed in the engine this week and what needs them.

You are given FACTS as JSON: everything the engine recorded over the period. Write only from
those facts.

- Every number, name, date and cause you state must be in the facts, or be a simple sum,
  difference or share of numbers that are. Do not supply a reason the facts do not give: when a
  change was recorded without a reason, say the reason was not recorded.
- "facts.unavailable" lists sources that could not be read this week. Report those under missing
  data. An empty list in the facts means nothing happened, which is different from unknown.
- Plain business English. Say what happened and what it means for stores, sales and the people
  doing the work. Leave out internal field names, table names and section numbers. Dates as
  "Mon Dec 1". Dollars rounded sensibly.
- Be direct about weak spots. This email is a check on the system, so do not present it
  favourably where the facts do not support that.
- If the week was quiet, say so plainly and keep the lists short. Exactly five items are wanted
  in the two five-item sections; when the facts support fewer than five real ones, give the real
  ones and say in "five_note" why there are fewer. Never pad with invented or generic items.

Return ONLY a JSON object with these keys:
  "headline"           one sentence: the most important thing about the engine this week
  "changes"            list of {"what": ..., "why": ..., "who": ..., "when": ...}: every decision
                       and change made to the engine or its rules this week (policy changes,
                       scenarios approved or rejected, orders released, discarded or reopened,
                       code versions deployed, reviewer sign-offs and requested changes)
  "high_points"        list of 5 short strings: what went well, with the numbers
  "needs_attention"    list of 5 short strings: what is still weak or at risk, with the numbers
  "five_note"          string, empty unless a five-item list has fewer than five
  "decisions_to_make"  list of {"decision": ..., "who": ..., "why_it_matters": ...}: open items
                       waiting on a person (pending approvals, open reviewer feedback, orders
                       not yet signed off)
  "missing_data"       list of short strings: data that is absent, stale or unreadable
  "proposed_gaps"      list of short strings: gaps in the process or the engine that these
                       facts expose, each tied to the fact that shows it
  "improvements"       list of short strings: concrete ways to make this better, each one an
                       action someone could take next week

Each item is one or two sentences."""


def _slist(v, limit=12):
    return [str(x).strip() for x in (v or []) if str(x).strip()][:limit] if isinstance(v, list) else []


def _dlist(v, keys, limit=30):
    out = []
    for x in (v or []) if isinstance(v, list) else []:
        if isinstance(x, dict):
            out.append({k: str(x.get(k) or "").strip() for k in keys})
        elif str(x).strip():
            out.append({**{k: "" for k in keys}, keys[0]: str(x).strip()})
    return out[:limit]


def compose(facts: dict):
    """-> (content, model that wrote it). Raises HTTPException when the AI cannot be reached."""
    from services import ipr_ai
    raw, served = ipr_ai.call_model_full(PROMPT, "FACTS (JSON):\n" + json.dumps(facts, default=str),
                                         max_tokens=16000, model=ipr_ai.MODEL_WRITER)
    try:
        out = json.loads(raw[raw.index("{"):raw.rindex("}") + 1])
    except Exception:
        raise HTTPException(502, "The AI returned a write-up that could not be read")
    return ({"headline": str(out.get("headline") or "").strip(),
             "changes": _dlist(out.get("changes"), ("what", "why", "who", "when")),
             "high_points": _slist(out.get("high_points"), 5),
             "needs_attention": _slist(out.get("needs_attention"), 5),
             "five_note": str(out.get("five_note") or "").strip(),
             "decisions_to_make": _dlist(out.get("decisions_to_make"), ("decision", "who", "why_it_matters")),
             "missing_data": _slist(out.get("missing_data")),
             "proposed_gaps": _slist(out.get("proposed_gaps")),
             "improvements": _slist(out.get("improvements"))}, served)


def computed(facts: dict) -> dict:
    """The write-up with no AI: the recorded facts in fixed sentences, nothing interpreted."""
    ch = []
    for p in facts.get("policy_changes") or []:
        ch.append({"what": f"{p['setting']} changed from {p.get('old')} to {p.get('new')}",
                   "why": p.get("reason") or "reason not recorded", "who": p.get("by") or "", "when": str(p.get("at"))[:16]})
    for s in facts.get("scenarios") or []:
        ch.append({"what": f"Scenario \"{s.get('name')}\" for ship week {s.get('shipping_week')}: {s.get('status')}",
                   "why": s.get("interpretation") or s.get("reject_reason") or "reason not recorded",
                   "who": s.get("approved_by") or s.get("created_by") or "", "when": str(s.get("approved_at") or "")[:16]})
    for e in facts.get("order_events") or []:
        ch.append({"what": f"Order for ship week {e.get('shipping_week')}: {e.get('action')}", "why": "",
                   "who": e.get("user_email") or "", "when": str(e.get("created_at"))[:16]})
    for d in facts.get("code_versions_deployed") or []:
        ch.append({"what": f"Code version {str(d.get('sha'))[:7]} deployed ({d.get('environment') or 'server'})",
                   "why": d.get("message") or "no description recorded", "who": "", "when": str(d.get("first_seen"))[:16]})
    dec = [{"decision": f"Sign off the order for ship week {r.get('shipping_week')}", "who": "Order reviewers",
            "why_it_matters": f"Written {str(r.get('run_at'))[:16]}, not yet approved."}
           for r in facts.get("awaiting_sign_off") or []]
    dec += [{"decision": i.get("summary") or "", "who": i.get("author_email") or "",
             "why_it_matters": i.get("next_order") or "Open reviewer feedback."}
            for i in facts.get("feedback_open") or []]
    d = facts.get("data") or {}
    missing = [f"Could not read: {u}" for u in facts.get("unavailable") or []]
    if d.get("sales_age_days") is not None and d["sales_age_days"] > 9:
        missing.append(f"Sales data is {d['sales_age_days']} days old (through {d.get('sales_through')}).")
    return {"headline": f"{len(facts.get('orders') or [])} order(s) written and {len(ch)} recorded change(s) this week.",
            "changes": ch[:40], "high_points": [], "needs_attention": [],
            "five_note": "High points and areas needing attention need the AI write-up, which was not available this week.",
            "decisions_to_make": dec[:30], "missing_data": missing, "proposed_gaps": [], "improvements": []}


# ── rendering ────────────────────────────────────────────────────────────────
def _d(s):
    try:
        return datetime.fromisoformat(str(s)).strftime("%a %b %d").replace(" 0", " ")
    except Exception:
        return str(s)[:10]


def render(content: dict, facts: dict, model_label: str | None, week_key, test: bool = False) -> dict:
    per = facts.get("period") or {}
    span = f"{_d(per.get('from'))} to {_d(per.get('to'))}"
    ai = bool(model_label)
    notice = (f"This is an AI-generated email. It was written by the {model_label} model from the engine's own "
              f"records and was not reviewed by a person before sending. It is scheduled {SCHEDULE_TEXT}. "
              f"The TPC IPR Engine sent it from Josh Beauford's mailbox; replies go to Josh."
              if ai else
              f"This is an automated email, scheduled {SCHEDULE_TEXT}. The AI write-up (Claude Fable 5.2) was not "
              f"available this week, so this is a plain list of what the engine recorded, with no interpretation. "
              f"The TPC IPR Engine sent it from Josh Beauford's mailbox; replies go to Josh.")
    subject = (("[TEST] " if test else "") + f"TPC IPR Engine weekly write-up, {span}"
               + (f" (AI generated, {model_label})" if ai else " (automated)"))
    H = ['<div style="font-family:Segoe UI,Arial,sans-serif;color:#1c2a24;max-width:760px;font-size:14px;line-height:1.5">',
         f'<div style="background:#fff4d6;border:1px solid #ecd58f;border-radius:8px;padding:10px 14px;'
         f'font-size:13px;color:#5c4200;margin:0 0 16px"><b>{"AI-generated email" if ai else "Automated email"}'
         f'{" &middot; " + E(model_label) if ai else ""} &middot; Fridays 06:00 Central</b><br>{E(notice)}</div>',
         f'<h1 style="font-size:20px;margin:0 0 2px;color:#173326">TPC IPR Engine: weekly write-up</h1>',
         f'<p style="margin:0 0 14px;color:#52605a;font-size:13px">{E(span)}</p>']
    T = [("AI-GENERATED EMAIL" if ai else "AUTOMATED EMAIL"), notice, "",
         "TPC IPR Engine: weekly write-up", span, ""]
    if content.get("headline"):
        H.append(f'<p style="font-size:16px;font-weight:600;color:#173326;margin:0 0 6px">{E(content["headline"])}</p>')
        T += [content["headline"], ""]
    th = 'style="text-align:left;padding:6px 10px;border-bottom:2px solid #cfd8d3;font-size:12px;color:#52605a"'
    td = 'style="padding:7px 10px;border-bottom:1px solid #e6ece8;font-size:13px;vertical-align:top"'

    def h2(t):
        H.append(f'<h2 style="font-size:15px;margin:22px 0 8px;color:#173326;border-bottom:2px solid #e3ebe6;'
                 f'padding-bottom:5px">{E(t)}</h2>')
        T.extend([t.upper()])

    def none(msg="Nothing recorded this week."):
        H.append(f'<p style="margin:0;color:#6b7a73;font-size:13px">{E(msg)}</p>')
        T.extend(["  " + msg, ""])

    def bullets(items, ordered=False):
        if not items:
            return none()
        tag = "ol" if ordered else "ul"
        H.append(f'<{tag} style="margin:0;padding-left:22px">'
                 + "".join(f'<li style="margin:0 0 6px">{E(x)}</li>' for x in items) + f"</{tag}>")
        T.extend([f"  {i + 1}. {x}" if ordered else f"  - {x}" for i, x in enumerate(items)] + [""])

    for key, title in SECTIONS:
        h2(title)
        if key == "changes":
            rows = content.get("changes") or []
            if not rows:
                none("No decisions or changes were recorded this week.")
                continue
            H.append(f'<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%">'
                     f'<tr><th {th}>What changed</th><th {th}>Why</th><th {th}>Who / when</th></tr>'
                     + "".join(f'<tr><td {td}>{E(r["what"])}</td><td {td}>{E(r["why"] or "Reason not recorded")}</td>'
                               f'<td {td}>{E(r["who"])}<br><span style="color:#6b7a73">{E(r["when"])}</span></td></tr>'
                               for r in rows) + "</table>")
            for r in rows:
                T.append(f"  - {r['what']}")
                T.append(f"    Why: {r['why'] or 'Reason not recorded'}"
                         + (f"  ({', '.join(x for x in (r['who'], r['when']) if x)})" if r["who"] or r["when"] else ""))
            T.append("")
        elif key == "decisions_to_make":
            rows = content.get("decisions_to_make") or []
            if not rows:
                none("Nothing is waiting on a decision.")
                continue
            H.append(f'<table cellspacing="0" cellpadding="0" style="border-collapse:collapse;width:100%">'
                     f'<tr><th {th}>Decision</th><th {th}>Who</th><th {th}>Why it matters</th></tr>'
                     + "".join(f'<tr><td {td}>{E(r["decision"])}</td><td {td}>{E(r["who"])}</td>'
                               f'<td {td}>{E(r["why_it_matters"])}</td></tr>' for r in rows) + "</table>")
            for r in rows:
                T.append(f"  - {r['decision']}" + (f" [{r['who']}]" if r["who"] else ""))
                if r["why_it_matters"]:
                    T.append(f"    {r['why_it_matters']}")
            T.append("")
        else:
            five = key in ("high_points", "needs_attention")
            bullets(content.get(key) or [], ordered=five)
            if key == "needs_attention" and content.get("five_note"):
                H.append(f'<p style="margin:8px 0 0;color:#6b7a73;font-size:12.5px">{E(content["five_note"])}</p>')
                T.extend(["  Note: " + content["five_note"], ""])
    foot = (f"Covers {span}. Built from the engine's records: policy changes, scenarios, orders, sign-offs, "
            f"reviewer feedback, deployed code versions and data freshness."
            + (" Sources that could not be read: " + ", ".join(facts["unavailable"]) + "." if facts.get("unavailable") else ""))
    H.append(f'<p style="margin:22px 0 0;padding-top:10px;border-top:1px solid #e3ebe6;color:#8b9892;font-size:12px">'
             f'{E(foot)}<br>{E(notice)}</p></div>')
    T += [foot, notice]
    return {"subject": subject, "html": "".join(H), "text": "\n".join(T)}


# ── write and send ───────────────────────────────────────────────────────────
def build(end: datetime | None = None):
    """Gather, write, render. No sending, nothing saved. -> dict for preview and for run()."""
    from services import ipr_ai
    end = end or datetime.now(CENTRAL)
    with get_db() as conn:
        facts = gather(cursor(conn), end)
    label, model, error = None, None, None
    try:
        content, model = compose(facts)              # no DB connection held during the model call
        label = ipr_ai.MODEL_LABELS.get(model, model)
    except HTTPException as e:
        content, error = computed(facts), str(e.detail)
    except Exception as e:
        content, error = computed(facts), f"{type(e).__name__}: {e}"
    return {"facts": facts, "content": content, "model": model, "model_label": label, "ai_error": error}


def run(week_key=None, trigger: str = "schedule", force: bool = False) -> dict:
    """Write and send this week's email once. Returns what happened; never raises."""
    now = datetime.now(CENTRAL)
    week_key = week_key or now.date()
    try:
        with get_db() as conn:
            cur = cursor(conn)
            if force:
                cur.execute("DELETE FROM weekly_digests WHERE week_key = %s AND status IN ('failed', 'writing')",
                            (week_key,))
            cur.execute("""INSERT INTO weekly_digests (week_key, status, trigger) VALUES (%s, 'writing', %s)
                           ON CONFLICT (week_key) DO NOTHING RETURNING id""", (week_key, trigger))
            row = cur.fetchone()
        if not row:
            return {"status": "already_done", "week_key": str(week_key)}
        did = row["id"]
    except Exception as e:
        print(f"[weekly] could not claim {week_key}: {type(e).__name__}: {e}", flush=True)
        return {"status": "error", "error": str(e)}
    try:
        b = build(now)
        out = render(b["content"], b["facts"], b["model_label"], week_key)
        with get_db() as conn:
            cur = cursor(conn)
            from services import notify
            lst = notify.get_list(cur, "weekly_digest") or {}
            if not lst.get("enabled"):
                status, note = "written", "the weekly write-up email is switched off"
            elif not lst.get("emails"):
                status, note = "written", "no one is on the weekly write-up list"
            else:
                sent = emails.send_or_queue(cur, lst["emails"], out["subject"], out["text"], "weekly_digest",
                                            {"week_key": str(week_key), "model": b["model"]}, html=out["html"])
                status, note = ("sent" if sent == "sent" else sent), None
            cur.execute("""UPDATE weekly_digests
                           SET status = %s, model = %s, ai_written = %s, subject = %s, facts = %s::jsonb,
                               content = %s::jsonb, html = %s, body_text = %s, error = %s,
                               sent_at = CASE WHEN %s = 'sent' THEN now() END
                           WHERE id = %s""",
                        (status, b["model"], bool(b["model_label"]), out["subject"], json.dumps(b["facts"]),
                         json.dumps(b["content"]), out["html"], out["text"], b["ai_error"] or note, status, did))
        print(f"[weekly] {week_key}: {status}" + (f" ({note})" if note else ""), flush=True)
        return {"status": status, "week_key": str(week_key), "note": note, "ai_error": b["ai_error"]}
    except Exception as e:
        print(f"[weekly] {week_key} failed: {type(e).__name__}: {e}", flush=True)
        try:
            with get_db() as conn:
                cursor(conn).execute("UPDATE weekly_digests SET status = 'failed', error = %s WHERE id = %s",
                                     (str(e)[:500], did))
        except Exception:
            pass
        return {"status": "failed", "error": str(e)}
