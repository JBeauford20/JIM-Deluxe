"""
Order review ("In Limbo") and the automatic-email settings (Josh, 2026-12-02).

In Limbo: every order that has been written and is not yet signed off by all of the order
reviewers (the 'reviewers' list: Jason and Mike to start). A reviewer can download each
document or all of them, approve or ask for changes, and paste feedback from their own audit;
the feedback is read by the AI, answered where the order's numbers answer it, and otherwise
carried to the next order as an open item.

Sign-off is a record, not a gate: it does not hold a release or an email. Downloads here never
change the order (Stores and Carts is NOT marked "Sent to Pin Routes").

Who can do what:
  see the screen, download, read feedback   reviewers, order writers, managers, admins
  approve / ask for changes, paste feedback reviewers, managers, admins
  close an open feedback item               order writers, managers, admins
  email lists, weekly write-up controls     managers, admins
  paste or upload a preliminary load plan   the routing list, order writers, managers, admins
  (routing check, Josh 2026-12-04)          (people on the routing list can also see the screen)
"""
import io
import json

from fastapi import APIRouter, BackgroundTasks, Depends, File, HTTPException, Query, UploadFile
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from db import get_db, cursor
from routers.auth import get_current_user, require_role
from routers.concurrency import log_change
from services import emails, feedback_ai, notify, routing_check, run_docs, weekly_digest

router = APIRouter()

CANCELLED = ("cancelled", "canceled", "failed", "rejected", "superseded", "deleted")
RELEASED = ("exported", "released", "shipped")
STAFF = ("order_writer", "manager", "admin")
LIMBO_WEEKS = 8


def _email(user) -> str:
    return (user.get("email") or "").strip().lower() if isinstance(user, dict) else ""


def _reviewers(cur) -> list:
    lst = notify.get_list(cur, "reviewers") or {}
    return [{"email": (x.get("email") or "").strip().lower(), "name": x.get("name") or x.get("email")}
            for x in (lst.get("recipients") or []) if isinstance(x, dict) and x.get("email")]


def _access(cur, user) -> dict:
    role, em = user.get("role"), _email(user)
    is_rev = em in [r["email"] for r in _reviewers(cur)]
    rt = notify.get_list(cur, "routing") or {}
    is_route = bool(em) and em in [(x.get("email") or "").strip().lower()
                                   for x in (rt.get("recipients") or []) if isinstance(x, dict)]
    return {"view": is_rev or is_route or role in STAFF, "sign": is_rev or role in ("manager", "admin"),
            "resolve": role in STAFF, "admin": role in ("manager", "admin"), "is_reviewer": is_rev,
            "route": is_route or role in STAFF}


def _need(cur, user, what: str) -> dict:
    a = _access(cur, user)
    if not a[what]:
        raise HTTPException(403, {"view": "This screen is for order reviewers and the order team.",
                                  "sign": "Only an order reviewer or a manager can do this.",
                                  "resolve": "Only the order team can close a feedback item.",
                                  "admin": "Only a manager can change this.",
                                  "route": "Only the routing team or the order team can check a load plan."}[what])
    return a


# ── the In Limbo list ────────────────────────────────────────────────────────
@router.get("/limbo")
def limbo(include_signed_off: bool = False, user=Depends(get_current_user)):
    with get_db() as conn:
        cur = cursor(conn)
        acc = _need(cur, user, "view")
        reviewers = _reviewers(cur)
        cur.execute("""
            SELECT rr.id, rr.shipping_week, rr.run_at, rr.finalized_at, rr.status, rr.pipeline_status,
                   rr.routing_status, rr.routing_imported_at, rr.stores_served, rr.total_carts,
                   rr.total_units, rr.created_by,
                   (rr.ipr_summary->'cart_economics'->>'wholesale_value')::numeric AS order_value,
                   (rr.ipr_summary->'objective'->>'expected_weekly_retail')::numeric AS expected_weekly_sales
            FROM recommendation_runs rr
            WHERE rr.engine_version = 'v2' AND COALESCE(rr.status, '') NOT IN %s
              AND rr.run_at >= now() - make_interval(weeks => %s)
            ORDER BY rr.run_at DESC LIMIT 60""", (CANCELLED, LIMBO_WEEKS))
        runs = [dict(r) for r in cur.fetchall()]
        ids = [str(r["id"]) for r in runs]
        latest, fb, items = {}, {}, {}
        if ids:
            cur.execute("""SELECT DISTINCT ON (run_id, lower(reviewer_email))
                                  run_id, lower(reviewer_email) AS reviewer, verdict, note, created_at
                           FROM run_reviews WHERE run_id::text = ANY(%s)
                           ORDER BY run_id, lower(reviewer_email), created_at DESC""", (ids,))
            for r in cur.fetchall():
                latest.setdefault(str(r["run_id"]), {})[r["reviewer"]] = dict(r)
            cur.execute("""SELECT run_id, COUNT(*) AS n, MAX(created_at) AS last_at,
                                  COUNT(*) FILTER (WHERE ai_status = 'pending') AS reading
                           FROM run_feedback WHERE run_id::text = ANY(%s) GROUP BY 1""", (ids,))
            fb = {str(r["run_id"]): dict(r) for r in cur.fetchall()}
            cur.execute("""SELECT run_id, COUNT(*) FILTER (WHERE status = 'open') AS open,
                                  COUNT(*) FILTER (WHERE status = 'answered') AS answered
                           FROM feedback_items WHERE run_id::text = ANY(%s) GROUP BY 1""", (ids,))
            items = {str(r["run_id"]): dict(r) for r in cur.fetchall()}
        rchk = _routing_check_heads(cur, ids)
        out = []
        for r in runs:
            rid = str(r["id"])
            mine = latest.get(rid, {})
            signoffs = [{"email": v["email"], "name": v["name"],
                         "verdict": (mine.get(v["email"]) or {}).get("verdict"),
                         "note": (mine.get(v["email"]) or {}).get("note"),
                         "at": (mine.get(v["email"]) or {}).get("created_at")} for v in reviewers]
            others = [{"email": e, "name": e, "verdict": x["verdict"], "note": x["note"], "at": x["created_at"]}
                      for e, x in mine.items() if e not in [v["email"] for v in reviewers]]
            signed_off = bool(reviewers) and all(s["verdict"] == "approved" for s in signoffs)
            if signed_off and not include_signed_off:
                continue
            released = r["status"] in RELEASED
            routed = r["routing_status"] == "routed"
            out.append({
                "id": rid, "shipping_week": r["shipping_week"], "written_at": r["run_at"],
                "released_at": r["finalized_at"] if released else None, "released": released,
                "stage": r["pipeline_status"] or ("Released" if released else "Draft"),
                "routed": routed, "routed_at": r["routing_imported_at"] if routed else None,
                "written_by": r["created_by"], "stores": r["stores_served"], "carts": r["total_carts"],
                "units": r["total_units"], "order_value": r["order_value"],
                "expected_weekly_sales": r["expected_weekly_sales"],
                "sign_offs": signoffs + others, "signed_off": signed_off,
                "changes_requested": any(s["verdict"] == "changes_requested" for s in signoffs + others),
                "feedback": {"count": (fb.get(rid) or {}).get("n", 0), "last_at": (fb.get(rid) or {}).get("last_at"),
                             "reading": (fb.get(rid) or {}).get("reading", 0),
                             "open_items": (items.get(rid) or {}).get("open", 0),
                             "answered_items": (items.get(rid) or {}).get("answered", 0)},
                "routing_check": rchk.get(rid),
                "documents": [{"key": k, "label": run_docs.DOCS[k]["label"], "ext": run_docs.DOCS[k]["ext"],
                               "available": not (k == "floor_sheets" and not routed),
                               "why_not": "Routing has not been imported yet" if k == "floor_sheets" and not routed else None}
                              for k in run_docs.ORDER],
            })
        return {"orders": out, "reviewers": reviewers, "can": acc, "you": _email(user),
                "in_limbo": sum(1 for o in out if not o["signed_off"]), "weeks_shown": LIMBO_WEEKS,
                "open_items": feedback_ai.open_items(cur)}


@router.get("/limbo/count")
def limbo_count(user=Depends(get_current_user)):
    """The tab badge. Zero (never an error) for someone who cannot see the screen."""
    try:
        with get_db() as conn:
            cur = cursor(conn)
            if not _access(cur, user)["view"]:
                return {"in_limbo": 0, "can_view": False}
            n_rev = len(_reviewers(cur))
            cur.execute("""
                SELECT COUNT(*) AS n FROM recommendation_runs rr
                WHERE rr.engine_version = 'v2' AND COALESCE(rr.status, '') NOT IN %s
                  AND rr.run_at >= now() - make_interval(weeks => %s)
                  AND (SELECT COUNT(*) FROM (
                         SELECT DISTINCT ON (lower(v.reviewer_email)) lower(v.reviewer_email) AS e, v.verdict
                         FROM run_reviews v WHERE v.run_id = rr.id
                         ORDER BY lower(v.reviewer_email), v.created_at DESC) x
                       WHERE x.verdict = 'approved'
                         AND x.e IN (SELECT lower(j->>'email') FROM email_lists l,
                                     jsonb_array_elements(l.recipients) j WHERE l.list_key = 'reviewers')
                      ) < GREATEST(%s, 1)""", (CANCELLED, LIMBO_WEEKS, n_rev))
            return {"in_limbo": cur.fetchone()["n"], "can_view": True}
    except HTTPException:
        raise
    except Exception:
        return {"in_limbo": 0, "can_view": False}


# ── documents ────────────────────────────────────────────────────────────────
def _file(name: str, data: bytes, mime: str, extra: dict | None = None):
    headers = {"Content-Disposition": f'attachment; filename="{name}"',
               "Access-Control-Expose-Headers": "Content-Disposition, X-Not-Included"}
    headers.update(extra or {})
    return StreamingResponse(io.BytesIO(data), media_type=mime, headers=headers)


@router.get("/runs/{run_id}/docs/{key}")
def download_doc(run_id: str, key: str, user=Depends(get_current_user)):
    with get_db() as conn:
        _need(cursor(conn), user, "view")
    try:
        d = run_docs.build(run_id, key, _email(user) or None)
    except run_docs.DocUnavailable as e:
        raise HTTPException(409, str(e))
    return _file(d["name"], d["data"], d["mime"])


@router.get("/runs/{run_id}/docs-all.zip")
def download_all(run_id: str, user=Depends(get_current_user)):
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "view")
        cur.execute("SELECT shipping_week FROM recommendation_runs WHERE id = %s", (run_id,))
        r = cur.fetchone()
    if not r:
        raise HTTPException(404, "Order not found")
    try:
        data, _got, skipped = run_docs.build_zip(run_id, _email(user) or None)
    except run_docs.DocUnavailable as e:
        raise HTTPException(409, str(e))
    return _file(f"Home Depot order ship week {r['shipping_week']} - all documents.zip", data, "application/zip",
                 {"X-Not-Included": "; ".join(run_docs.DOCS[k]["label"] for k, _ in skipped)})


# ── sign-off ─────────────────────────────────────────────────────────────────
class Verdict(BaseModel):
    verdict: str = Field(pattern="^(approved|changes_requested)$")
    note: str | None = Field(default=None, max_length=4000)


@router.post("/runs/{run_id}/verdict", status_code=201)
def sign_off(run_id: str, body: Verdict, user=Depends(get_current_user)):
    note = (body.note or "").strip() or None
    if body.verdict == "changes_requested" and not note:
        raise HTTPException(400, "Say what needs to change")
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "sign")
        cur.execute("SELECT status FROM recommendation_runs WHERE id = %s", (run_id,))
        r = cur.fetchone()
        if not r:
            raise HTTPException(404, "Order not found")
        if (r["status"] or "") in CANCELLED:
            raise HTTPException(409, "This order was discarded")
        cur.execute("""INSERT INTO run_reviews (run_id, reviewer_email, verdict, note)
                       VALUES (%s, %s, %s, %s) RETURNING id, created_at""",
                    (run_id, _email(user), body.verdict, note))
        row = cur.fetchone()
        log_change(cur, run_id, "run", run_id,
                   ("review: approved" if body.verdict == "approved" else "review: changes requested")
                   + (f" ({note[:200]})" if note else ""), _email(user))
        return {"id": str(row["id"]), "verdict": body.verdict, "at": row["created_at"]}


# ── feedback ─────────────────────────────────────────────────────────────────
class FeedbackIn(BaseModel):
    body: str = Field(min_length=10, max_length=60000)


def _thread(cur, run_id: str) -> list:
    cur.execute("""SELECT id, author_email, body, ai_status, ai_model, ai_reply, ai_error, ai_at, created_at
                   FROM run_feedback WHERE run_id = %s ORDER BY created_at DESC""", (run_id,))
    fbs = [dict(r) for r in cur.fetchall()]
    cur.execute("""SELECT id, feedback_id, kind, summary, answer, next_order, status, resolution,
                          resolved_by, resolved_at
                   FROM feedback_items WHERE run_id = %s ORDER BY created_at""", (run_id,))
    by = {}
    for r in cur.fetchall():
        by.setdefault(str(r["feedback_id"]), []).append(dict(r))
    from services import ipr_ai
    for f in fbs:
        f["items"] = by.get(str(f["id"]), [])
        f["ai_model_label"] = ipr_ai.MODEL_LABELS.get(f["ai_model"], f["ai_model"])
    return fbs


@router.get("/runs/{run_id}/feedback")
def list_feedback(run_id: str, user=Depends(get_current_user)):
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "view")
        return {"feedback": _thread(cur, run_id)}


@router.post("/runs/{run_id}/feedback", status_code=201)
def post_feedback(run_id: str, body: FeedbackIn, bg: BackgroundTasks, user=Depends(get_current_user)):
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "sign")
        cur.execute("SELECT 1 AS ok FROM recommendation_runs WHERE id = %s", (run_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Order not found")
        cur.execute("""INSERT INTO run_feedback (run_id, author_email, body) VALUES (%s, %s, %s)
                       RETURNING id""", (run_id, _email(user), body.body.strip()))
        fid = str(cur.fetchone()["id"])
        log_change(cur, run_id, "run", run_id, "review: feedback added", _email(user))
    bg.add_task(feedback_ai.process, fid)          # after commit; the AI read never holds the request
    return {"id": fid, "ai_status": "pending"}


@router.post("/feedback/{feedback_id}/reread")
def reread_feedback(feedback_id: str, bg: BackgroundTasks, user=Depends(get_current_user)):
    """Read it again (after an AI outage). Replaces the items from the earlier read."""
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "view")
        cur.execute("""UPDATE run_feedback SET ai_status = 'pending', ai_error = NULL
                       WHERE id = %s AND ai_status = 'failed' RETURNING id""", (feedback_id,))
        if not cur.fetchone():
            raise HTTPException(409, "Only feedback the AI could not read can be read again")
    bg.add_task(feedback_ai.process, feedback_id)
    return {"ai_status": "pending"}


class Resolve(BaseModel):
    status: str = Field(pattern="^(done|dismissed|open)$")
    resolution: str | None = Field(default=None, max_length=2000)


@router.post("/feedback-items/{item_id}/resolve")
def resolve_item(item_id: str, body: Resolve, user=Depends(get_current_user)):
    res = (body.resolution or "").strip() or None
    if body.status != "open" and not res:
        raise HTTPException(400, "Say what was done, or why it is being set aside")
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "resolve")
        closing = body.status != "open"
        cur.execute("""UPDATE feedback_items
                       SET status = %s, resolution = %s, resolved_by = %s,
                           resolved_at = CASE WHEN %s THEN now() END
                       WHERE id = %s RETURNING run_id, summary""",
                    (body.status, res, _email(user) if closing else None, closing, item_id))
        r = cur.fetchone()
        if not r:
            raise HTTPException(404, "Feedback item not found")
        log_change(cur, r["run_id"], "run", r["run_id"],
                   f"review item {body.status}: {r['summary'][:120]}" + (f" ({res[:160]})" if res else ""),
                   _email(user))
        return {"id": item_id, "status": body.status}


# ── routing check (Josh 2026-12-04) ──────────────────────────────────────────
# Routing pastes (or uploads) how they plan to load the trucks BEFORE the order is final. The
# plan is tested against the order: drops per truck against the limit, carts per truck, stores
# missing from either side. It is a check: the order's loads are not touched (the routing
# Workbook import on Carts & Loads stays the only thing that replaces them).
ROUTING_PASTE_MAX = 400_000
ROUTING_WORKBOOK_MAX = 15 * 1024 * 1024


def _opt(cur, sql, params=()):
    """A read or write on routing_checks; None when the table is not there yet."""
    cur.execute("SAVEPOINT rchk")
    try:
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()] if cur.description else []
        cur.execute("RELEASE SAVEPOINT rchk")
        return rows
    except Exception:
        cur.execute("ROLLBACK TO SAVEPOINT rchk")
        return None


def _routing_check_heads(cur, run_ids: list) -> dict:
    if not run_ids:
        return {}
    rows = _opt(cur, """SELECT DISTINCT ON (run_id) run_id, created_by, created_at, source, max_drops,
                               result->'summary' AS summary
                        FROM routing_checks WHERE run_id::text = ANY(%s)
                        ORDER BY run_id, created_at DESC""", (run_ids,))
    return {str(r["run_id"]): {"by": r["created_by"], "at": r["created_at"], "source": r["source"],
                               "max_drops": r["max_drops"], "summary": r["summary"]} for r in rows or []}


def _max_drops(cur) -> int:
    cur.execute("SELECT value FROM ipr_settings WHERE key = 'routing_check_max_drops'")
    row = cur.fetchone()
    try:
        v = int(float(row["value"])) if row and row["value"] is not None else routing_check.MAX_DROPS
        return v if 1 <= v <= 60 else routing_check.MAX_DROPS
    except (TypeError, ValueError):
        return routing_check.MAX_DROPS


def _order_stores(cur, run_id: str) -> dict:
    cur.execute("SELECT status FROM recommendation_runs WHERE id = %s", (run_id,))
    if not cur.fetchone():
        raise HTTPException(404, "Order not found")
    cur.execute("""
        SELECT o.store_id, COALESCE(o.cart_count, 0) AS carts, s.store_name, s.city, s.state, s.volume_code,
               (SELECT COALESCE(SUM(COALESCE(ol.approved_qty, ol.draft_qty, ol.recommended_qty, 0)
                                    * COALESCE(k.wholesale_price_whl, 0)), 0)
                FROM order_lines ol LEFT JOIN skus k ON k.sku_id = ol.sku_id WHERE ol.order_id = o.id) AS value
        FROM orders o LEFT JOIN stores s ON s.store_id = o.store_id
        WHERE o.run_id = %s AND COALESCE(o.cart_count, 0) > 0""", (run_id,))
    return {int(x["store_id"]): {"carts": int(x["carts"]), "grade": x["volume_code"], "value": float(x["value"] or 0),
                                 "name": x["store_name"], "city": x["city"], "state": x["state"]}
            for x in cur.fetchall()}


def _run_check(run_id: str, entries: list, source: str, filename, user, extra: dict) -> dict:
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "route")
        stores = _order_stores(cur, run_id)
        if not stores:
            raise HTTPException(409, "This order has no stores with carts")
        limit = _max_drops(cur)
        result = routing_check.analyze(entries, stores, max_drops=limit)
        if not result["trucks"]:
            raise HTTPException(400, "None of the stores in this plan are on this order. "
                                     "Check that it is the right ship week.")
        saved = _opt(cur, """INSERT INTO routing_checks (run_id, created_by, source, filename, max_drops, entries, result)
                             VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::jsonb) RETURNING id, created_at""",
                     (run_id, _email(user), source, (filename or "")[:200] or None, limit,
                      json.dumps(entries, default=str), json.dumps(result, default=str)))
        s = result["summary"]
        log_change(cur, run_id, "run", run_id,
                   f"routing check ({source}): {s['trucks']} trucks, {s['over_drops']} over {limit} drops, "
                   f"{len(result['not_routed'])} stores not routed", _email(user))
        return {**result, **extra, "source": source, "by": _email(user), "saved": bool(saved),
                "at": saved[0]["created_at"] if saved else None}


class RoutingPaste(BaseModel):
    text: str = Field(min_length=3, max_length=ROUTING_PASTE_MAX)


@router.post("/runs/{run_id}/routing-check")
def routing_check_paste(run_id: str, body: RoutingPaste, user=Depends(get_current_user)):
    """Check rows pasted from routing's sheet (Store, Load, Drop; Carts and dates if present)."""
    p = routing_check.parse_paste(body.text)
    if not p["entries"]:
        raise HTTPException(400, "No store rows found. Paste the rows with Store and Load columns "
                                 "(Drop if you have it), including the header row.")
    return _run_check(run_id, p["entries"], "paste", None, user,
                      {"rows_read": p["rows_read"], "rows_skipped": p["rows_bad"],
                       "skipped_examples": p["bad_examples"], "had_header": p["header"]})


@router.post("/runs/{run_id}/routing-check/workbook")
async def routing_check_workbook(run_id: str, file: UploadFile = File(...), user=Depends(get_current_user)):
    """Check routing's Week NN-YYYY Workbook.xlsx without importing it."""
    raw = await file.read(ROUTING_WORKBOOK_MAX + 1)
    if len(raw) > ROUTING_WORKBOOK_MAX:
        raise HTTPException(400, "File too large (15MB max)")
    if not raw.startswith(b"PK"):
        raise HTTPException(400, "Not an .xlsx workbook (save the routing Workbook as .xlsx)")
    from services.v2_exports import parse_routing_workbook
    try:
        parsed = parse_routing_workbook(raw)
    except Exception as ex:
        raise HTTPException(400, f"Could not read workbook: {type(ex).__name__}")
    entries = [{"store_id": e["store_id"], "route": e["route"], "drop": e.get("drop"), "carts": e.get("carts"),
                "ship": str(e["ship"]) if e.get("ship") else None, "deliv": str(e["deliv"]) if e.get("deliv") else None}
               for e in parsed["entries"]]
    if not entries:
        raise HTTPException(400, "No Store/Load rows found (expected a 'Compiled' sheet or per-load sheets)")
    return _run_check(run_id, entries, "workbook", file.filename, user,
                      {"rows_read": len(entries), "rows_skipped": parsed["rows_bad"], "skipped_examples": [],
                       "warnings": parsed["warnings"][:20]})


@router.get("/runs/{run_id}/routing-check")
def routing_check_latest(run_id: str, user=Depends(get_current_user)):
    """The newest check on this order. With none saved, an order whose routing is already
    imported is checked from its imported loads."""
    with get_db() as conn:
        cur = cursor(conn)
        _need(cur, user, "view")
        rows = _opt(cur, """SELECT created_by, created_at, source, filename, result FROM routing_checks
                            WHERE run_id = %s ORDER BY created_at DESC LIMIT 1""", (run_id,))
        if rows:
            r = rows[0]
            return {**(r["result"] or {}), "source": r["source"], "by": r["created_by"], "at": r["created_at"],
                    "filename": r["filename"], "saved": True}
        stores = _order_stores(cur, run_id)
        cur.execute("""SELECT la.store_id, l.load_name, la.stop_sequence, l.ship_date, l.delivery_date,
                              COUNT(*) AS carts
                       FROM loads l JOIN load_assignments la ON la.load_id = l.id
                       WHERE l.run_id = %s AND l.source = 'external_routing'
                       GROUP BY 1, 2, 3, 4, 5""", (run_id,))
        entries = [{"store_id": int(x["store_id"]), "route": x["load_name"], "drop": x["stop_sequence"],
                    "carts": int(x["carts"]), "ship": str(x["ship_date"]) if x["ship_date"] else None,
                    "deliv": str(x["delivery_date"]) if x["delivery_date"] else None} for x in cur.fetchall()]
        if not entries or not stores:
            return {"none": True, "max_drops": _max_drops(cur)}
        return {**routing_check.analyze(entries, stores, max_drops=_max_drops(cur)), "source": "imported",
                "by": None, "at": None, "saved": False}


# ── automatic emails: lists, previews, tests ─────────────────────────────────
class Recipient(BaseModel):
    email: str = Field(min_length=5, max_length=200, pattern=r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
    name: str | None = Field(default=None, max_length=120)


class ListUpdate(BaseModel):
    recipients: list[Recipient] | None = Field(default=None, max_length=60)
    enabled: bool | None = None


@router.get("/emails")
def email_settings(user=Depends(require_role("manager", "admin"))):
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""SELECT list_key, label, description, recipients, enabled, updated_by, updated_at
                       FROM email_lists ORDER BY sort_order""")
        lists = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT week_key, status, trigger, model, ai_written, subject, error, created_at, sent_at
                       FROM weekly_digests ORDER BY week_key DESC LIMIT 8""")
        digests = [dict(r) for r in cur.fetchall()]
        cur.execute("""SELECT id, to_email, subject, kind, status, error, created_at, sent_at,
                              jsonb_array_length(COALESCE(attachments, '[]'::jsonb)) AS files
                       FROM email_outbox ORDER BY created_at DESC LIMIT 40""")
        outbox = [dict(r) for r in cur.fetchall()]
    from services import scheduler
    return {"lists": lists, "weekly": {"schedule": weekly_digest.SCHEDULE_TEXT,
                                       "next_send": weekly_digest.next_send(), "model": "Claude Fable 5.2",
                                       "scheduler_on": scheduler.enabled(), "recent": digests},
            "outbox": outbox, "smtp_configured": emails.smtp_configured(), "your_email": _email(user)}


@router.put("/emails/{list_key}")
def update_email_list(list_key: str, body: ListUpdate, user=Depends(require_role("manager", "admin"))):
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("SELECT recipients, enabled FROM email_lists WHERE list_key = %s FOR UPDATE", (list_key,))
        old = cur.fetchone()
        if not old:
            raise HTTPException(404, "No such email list")
        import json
        rcpts = old["recipients"] or []
        if body.recipients is not None:
            seen, rcpts = set(), []
            for r in body.recipients:
                e = r.email.strip().lower()
                if e not in seen:
                    seen.add(e)
                    rcpts.append({"email": e, "name": (r.name or "").strip() or None})
        enabled = old["enabled"] if body.enabled is None else body.enabled
        if enabled and not rcpts:
            raise HTTPException(400, "Add at least one person before switching this on")
        if list_key == "reviewers" and not rcpts:
            raise HTTPException(400, "Keep at least one order reviewer")
        cur.execute("""UPDATE email_lists SET recipients = %s::jsonb, enabled = %s, updated_by = %s,
                              updated_at = now() WHERE list_key = %s""",
                    (json.dumps(rcpts), enabled, _email(user), list_key))
        log_change(cur, None, "email_list", list_key, json.dumps({
            "old": {"enabled": old["enabled"], "recipients": [x.get("email") for x in old["recipients"] or []]},
            "new": {"enabled": enabled, "recipients": [x["email"] for x in rcpts]}}), _email(user))
        return {"list_key": list_key, "enabled": enabled, "recipients": rcpts}


@router.get("/runs/{run_id}/release-emails")
def release_email_preview(run_id: str, user=Depends(require_role(*STAFF))):
    """What releasing this order would send, and to whom. Sends nothing."""
    return notify.preview(run_id)


class TestSend(BaseModel):
    package: str = Field(pattern="^(routing|operations|leadership|production)$")


@router.post("/runs/{run_id}/release-emails/test")
def release_email_test(run_id: str, body: TestSend, user=Depends(require_role("manager", "admin"))):
    """Send one package for this order to yourself only, marked [TEST]. Ignores the lists."""
    to = _email(user)
    if not to:
        raise HTTPException(400, "Your login has no email address")
    r = notify.send_package(run_id, body.package, to_override=to, test=True)
    r["smtp_configured"] = emails.smtp_configured()
    return r


@router.post("/runs/{run_id}/release-emails/send")
def release_email_send(run_id: str, body: TestSend, user=Depends(require_role("manager", "admin"))):
    """Send one package to its list now (a resend, or after switching a list on late)."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("SELECT status FROM recommendation_runs WHERE id = %s", (run_id,))
        r = cur.fetchone()
        if not r:
            raise HTTPException(404, "Order not found")
        if r["status"] not in RELEASED:
            raise HTTPException(409, "Only a released order is sent to the team")
        before = notify._sent_before(cur, run_id, body.package)
        n = notify._release_count(cur, run_id) or 1
        log_change(cur, run_id, "run", run_id, f"release email sent by hand: {body.package}", _email(user))
    return notify.send_package(run_id, body.package, revised=before > 0, release_no=n)


@router.get("/weekly/preview")
def weekly_preview(user=Depends(require_role("manager", "admin"))):
    """Write this week's email now and show it. Nothing is sent or saved. Takes a minute or two."""
    b = weekly_digest.build()
    out = weekly_digest.render(b["content"], b["facts"], b["model_label"], None, test=True)
    return {**out, "ai_written": bool(b["model_label"]), "model": b["model_label"], "ai_error": b["ai_error"],
            "content": b["content"], "your_email": _email(user), "smtp_configured": emails.smtp_configured()}


@router.post("/weekly/send-test")
def weekly_send_test(user=Depends(require_role("manager", "admin"))):
    """Write this week's email now and send it to yourself only, marked [TEST]."""
    to = _email(user)
    if not to:
        raise HTTPException(400, "Your login has no email address")
    b = weekly_digest.build()
    out = weekly_digest.render(b["content"], b["facts"], b["model_label"], None, test=True)
    with get_db() as conn:
        status = emails.send_or_queue(cursor(conn), to, out["subject"], out["text"], "weekly_digest_test",
                                      {"model": b["model"]}, html=out["html"])
    return {"to": to, "status": status, "ai_written": bool(b["model_label"]), "model": b["model_label"],
            "ai_error": b["ai_error"], "smtp_configured": emails.smtp_configured()}


@router.post("/outbox/flush")
def outbox_flush(user=Depends(require_role("manager", "admin"))):
    """Retry everything waiting or failed, rebuilding attachments from the orders as they stand."""
    with get_db() as conn:
        return emails.flush_outbox(cursor(conn), build_attachments=run_docs.attachments_from_spec)
