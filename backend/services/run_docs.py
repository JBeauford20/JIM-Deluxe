"""
One place that builds every document an order produces, for three callers: the In Limbo review
screen (download one / download all), the release emails (attachments), and the outbox retry.

Building a document here never changes the order's state. In particular Stores and Carts is
built WITHOUT marking the run "Sent to Pin Routes" (the export endpoint does that; a reviewer
or an email must not lock the week).

build(run_id, key) -> {"name", "data", "mime"}; raises DocUnavailable with a plain reason when
the document cannot exist yet (for example floor sheets before routing is imported).
"""
from __future__ import annotations

import io
import json
import zipfile
from datetime import date

from fastapi import HTTPException

from db import get_db, cursor

XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

DOCS = {
    "leadership":   {"label": "Leadership document", "ext": "html"},
    "production":   {"label": "Production document", "ext": "html"},
    "stores_carts": {"label": "Stores and Carts", "ext": "xlsx"},
    "pack_plan":    {"label": "Pack plan (with bulk base builds)", "ext": "xlsx"},
    "floor_sheets": {"label": "Floor sheets", "ext": "zip"},
}
ORDER = ("leadership", "production", "stores_carts", "pack_plan", "floor_sheets")


class DocUnavailable(Exception):
    pass


def _model(cur, run_id):
    from services import v2_exports as v2x
    model = v2x.load_run(cur, run_id)
    if not model:
        raise DocUnavailable("order not found")
    if not model["carts"]:
        raise DocUnavailable("this order has no carts")
    ref = v2x.load_reference(cur, model["run"]["batch_id"])
    v2x.ensure_config_names(cur, model)
    return v2x, model, ref


def ai_document(run_id: str, kind: str, refresh: bool = False, user_email: str | None = None,
                allow_ai: bool = True):
    """The leadership ('leadership') or production ('production') HTML document.
    Figures are computed from the saved order; the AI writes only the overview, which is kept
    per order and reused until the order's figures change. Returns (html, filename, used_ai)
    or None when the run does not exist. No DB connection is held during the model call."""
    from services import ipr_ai
    if kind == "leadership":
        from services import leadership_report as mod
        ai_kind, fname = "leadership_overview", "TPC_Home_Depot_Orders_Week_{}.html"
    else:
        from services import production_review as mod
        ai_kind, fname = "production_overview", "TPC_Production_Review_Week_{}.html"
    with get_db() as conn:
        cur = cursor(conn)
        f = mod.facts(cur, run_id)
        if not f:
            return None
        fp = mod.fingerprint(f)
        cur.execute("""SELECT report FROM ipr_ai_reviews WHERE run_id = %s AND kind = %s
                       ORDER BY created_at DESC LIMIT 1""", (run_id, ai_kind))
        row = cur.fetchone()
    ai = None
    if not f.get("missing"):
        if row and not refresh and (row["report"] or {}).get("fingerprint") == fp:
            ai = row["report"].get("overview")
        if ai is None and allow_ai:
            try:
                ai = mod.overview(f)
            except HTTPException:
                ai = None                    # the document still generates, with computed text
            if ai:
                with get_db() as conn:
                    cursor(conn).execute(
                        """INSERT INTO ipr_ai_reviews (run_id, kind, model, verdict, report, created_by)
                           VALUES (%s, %s, %s, NULL, %s::jsonb, %s)""",
                        (run_id, ai_kind, ipr_ai.MODEL_MAIN,
                         json.dumps({"fingerprint": fp, "overview": ai}, default=str), user_email))
    html = mod.render(f, ai, generated_at=date.today())
    return html, fname.format(f["week"]), bool(ai)


def build(run_id: str, key: str, user_email: str | None = None) -> dict:
    if key not in DOCS:
        raise DocUnavailable("unknown document")
    if key in ("leadership", "production"):
        out = ai_document(run_id, key, user_email=user_email)
        if not out:
            raise DocUnavailable("order not found")
        return {"name": out[1], "data": out[0].encode("utf-8"), "mime": "text/html"}
    with get_db() as conn:
        v2x, model, ref = _model(cursor(conn), run_id)
    wk = v2x.week_number(model["run"]["shipping_week"])
    if key == "stores_carts":
        wb, _ = v2x.build_stores_and_carts(model, ref)
        return {"name": f"Week {wk} Stores and Carts.xlsx", "data": v2x.workbook_bytes(wb), "mime": XLSX}
    if key == "pack_plan":
        from services import pack_package
        wb, _rep, _layout = pack_package.ops_pack_plan(model, ref)
        return {"name": f"Week {wk} Pack Plan File.xlsx", "data": v2x.workbook_bytes(wb), "mime": XLSX}
    from services import pack_package
    data, rep, _layout = pack_package.ops_floor_sheets(model, ref, wk)
    if not rep["files"]:
        raise DocUnavailable("routing has not been imported yet, so there are no routes to print")
    return {"name": f"Week {wk} Floor Sheets.zip", "data": data, "mime": "application/zip"}


def build_many(run_id: str, keys, user_email: str | None = None):
    """-> (files, skipped) where files = [doc dict + 'key'] and skipped = [(key, reason)]."""
    files, skipped = [], []
    for k in keys:
        try:
            files.append({**build(run_id, k, user_email), "key": k})
        except DocUnavailable as e:
            skipped.append((k, str(e)))
        except HTTPException as e:
            skipped.append((k, str(e.detail)))
        except Exception as e:                       # one bad file must not sink the rest
            skipped.append((k, f"could not be built ({type(e).__name__})"))
    return files, skipped


def build_zip(run_id: str, user_email: str | None = None):
    """Everything for one order in a single zip, with a note listing anything left out."""
    files, skipped = build_many(run_id, ORDER, user_email)
    if not files:
        raise DocUnavailable("; ".join(f"{DOCS[k]['label']}: {r}" for k, r in skipped) or "nothing to download")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in files:
            z.writestr(f["name"], f["data"])
        if skipped:
            z.writestr("NOT INCLUDED.txt", "These documents were not available when this was downloaded:\r\n\r\n"
                       + "\r\n".join(f"- {DOCS[k]['label']}: {r}" for k, r in skipped) + "\r\n")
    return buf.getvalue(), [f["key"] for f in files], skipped


def attachments_from_spec(spec) -> list:
    """Outbox recipe -> [(name, bytes, mime)]. Raises if a file in the recipe cannot be built."""
    out = []
    for s in spec or []:
        d = build(s["run_id"], s["doc"])
        out.append((d["name"], d["data"], d["mime"]))
    return out
