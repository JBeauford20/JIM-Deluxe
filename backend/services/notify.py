"""
Automatic emails when an order is finalized (Josh, 2026-12-02).

Who gets what is data, not code: the email_lists table (edited under Policies > Emails).
Each list has its own switch and starts OFF.

  routing      Stores and Carts                           on release
  leadership   release summary + leadership document       on release
  production   production document                         on release
  operations   pack plan (bulk base-build tabs included)   on release if routing is already
               + floor sheets                              imported, otherwise the moment the
                                                           routing workbook is imported

A package goes once per release. If a released order is reopened and released again, the
packages go again marked REVISED. Operations is the exception to "once": a routing re-import
after the package went sends a REVISED package, because the routes on the floor sheets changed.

Everything runs after the request has returned (FastAPI background task) and never raises:
a mail problem must not undo or block a release. Every attempt lands in email_outbox.
"""
from __future__ import annotations

import os
from html import escape as E

from db import get_db, cursor
from services import emails, run_docs

RELEASED = ("exported", "released", "shipped")

PACKAGES = {
    "routing":    {"docs": ("stores_carts",), "what": "Stores and Carts"},
    "leadership": {"docs": ("leadership",), "what": "leadership document"},
    "production": {"docs": ("production",), "what": "production document"},
    "operations": {"docs": ("pack_plan", "floor_sheets"), "what": "pack plan and floor sheets"},
}
ON_RELEASE = ("routing", "leadership", "production", "operations")


def app_url() -> str:
    u = os.environ.get("PUBLIC_BASE_URL") or os.environ.get("RAILWAY_PUBLIC_DOMAIN") or ""
    u = u.strip().rstrip("/")
    if u and not u.startswith("http"):
        u = "https://" + u
    return u


def get_list(cur, key: str) -> dict | None:
    cur.execute("SELECT * FROM email_lists WHERE list_key = %s", (key,))
    r = cur.fetchone()
    if not r:
        return None
    r = dict(r)
    r["emails"] = emails.split_addresses([x.get("email") for x in (r.get("recipients") or [])
                                          if isinstance(x, dict)])
    return r


def _run_facts(cur, run_id: str) -> dict | None:
    cur.execute("""SELECT id, shipping_week, status, pipeline_status, routing_status, run_at,
                          finalized_at, stores_served, total_carts, total_units, created_by
                   FROM recommendation_runs WHERE id = %s""", (run_id,))
    r = cur.fetchone()
    return dict(r) if r else None


def _release_count(cur, run_id: str) -> int:
    cur.execute("""SELECT COUNT(*) AS n FROM change_log
                   WHERE run_id = %s AND entity = 'run' AND action = 'released (finalized)'""", (run_id,))
    return int((cur.fetchone() or {}).get("n") or 0)


def _sent_before(cur, run_id: str, pkg: str, release_no: int | None = None) -> int:
    cur.execute("""SELECT COUNT(*) AS n FROM email_outbox
                   WHERE kind = %s AND context->>'run_id' = %s
                     AND (%s::int IS NULL OR (context->>'release_no')::int = %s)""",
                (f"release_{pkg}", str(run_id), release_no, release_no))
    return int((cur.fetchone() or {}).get("n") or 0)


def _fmt_central(ts) -> str:
    if not ts:
        return "not yet"
    try:
        from zoneinfo import ZoneInfo
        t = ts.astimezone(ZoneInfo("America/Chicago"))
        h = t.hour % 12 or 12
        return f"{t.strftime('%a %b')} {t.day}, {t.year} {h}:{t.minute:02d} {'AM' if t.hour < 12 else 'PM'} Central"
    except Exception:
        return str(ts)


def _wk(run) -> str:
    w = run["shipping_week"]
    return f"{w.strftime('%b')} {w.day}, {w.year}" if hasattr(w, "strftime") else str(w)


def _n(v):
    return "n/a" if v is None else f"{float(v):,.0f}"


def _simple_body(run: dict, pkg: str, files: list, skipped: list, revised: bool) -> tuple:
    """Subject, text, html for the routing / operations / production packages."""
    what, wk = PACKAGES[pkg]["what"], _wk(run)
    subject = (("REVISED: " if revised else "") + f"Home Depot order released, ship week of {wk}: {what} "
               f"({_n(run['stores_served'])} stores, {_n(run['total_carts'])} carts)")
    lines = [f"The Home Depot order for the ship week of {wk} is released."
             + (" This replaces the earlier files for this week." if revised else ""),
             "",
             f"Stores: {_n(run['stores_served'])}   Carts: {_n(run['total_carts'])}   Units: {_n(run['total_units'])}",
             f"Order written: {_fmt_central(run['run_at'])}",
             f"Released: {_fmt_central(run['finalized_at'])}", "",
             "Attached:"] + [f"  - {f['name']}" for f in files]
    if skipped:
        lines += ["", "Not attached:"] + [f"  - {run_docs.DOCS[k]['label']}: {r}" for k, r in skipped]
    url = app_url()
    if url:
        lines += ["", f"Open the IPR Engine: {url}"]
    lines += ["", "This message was sent automatically by the TPC IPR Engine when the order was released."]
    li = "".join(f"<li>{E(f['name'])}</li>" for f in files)
    sk = ("<p style=\"margin:10px 0 2px\"><b>Not attached</b></p><ul style=\"margin:0\">"
          + "".join(f"<li>{E(run_docs.DOCS[k]['label'])}: {E(r)}</li>" for k, r in skipped) + "</ul>") if skipped else ""
    html = (f'<div style="font-family:Segoe UI,Arial,sans-serif;color:#1c2a24;max-width:680px;font-size:14px">'
            f'<h1 style="font-size:18px;margin:0 0 6px">Home Depot order released: ship week of {E(wk)}</h1>'
            + ('<p style="margin:0 0 8px;color:#7a5600"><b>Revised.</b> This replaces the earlier files for this week.</p>'
               if revised else '')
            + f'<p style="margin:0 0 10px">{_n(run["stores_served"])} stores &middot; {_n(run["total_carts"])} carts '
              f'&middot; {_n(run["total_units"])} units</p>'
            f'<p style="margin:0;color:#52605a;font-size:13px">Order written {E(_fmt_central(run["run_at"]))}<br>'
            f'Released {E(_fmt_central(run["finalized_at"]))}</p>'
            f'<p style="margin:12px 0 2px"><b>Attached</b></p><ul style="margin:0">{li}</ul>{sk}'
            + (f'<p style="margin:14px 0 0"><a href="{E(url)}">Open the IPR Engine</a></p>' if url else '')
            + '<p style="margin:16px 0 0;color:#8b9892;font-size:12px">Sent automatically by the TPC IPR Engine '
              'when the order was released.</p></div>')
    return subject, "\n".join(lines), html


def _leadership_body(cur, run: dict, files: list, revised: bool) -> tuple:
    """The existing release report as the body, plus the review link."""
    from services import release_report as rr
    d = rr.build(cur, str(run["id"]))
    out = rr.render(d, test=False)
    url = app_url()
    note = ("The leadership document is attached. "
            + (f"To review and sign off this order, open the In Limbo screen: {url}/#limbo" if url
               else "To review and sign off this order, open the In Limbo screen in the IPR Engine."))
    link = (f'<p style="font-family:Segoe UI,Arial,sans-serif;font-size:14px;margin:0 0 14px;padding:10px 14px;'
            f'background:#f4f8f5;border:1px solid #dfe8e2;border-radius:8px">The leadership document is attached. '
            + (f'<a href="{E(url)}/#limbo"><b>Review and sign off this order</b></a> on the In Limbo screen.'
               if url else 'Review and sign off this order on the In Limbo screen of the IPR Engine.') + '</p>')
    return (("REVISED: " if revised else "") + out["subject"], note + "\n\n" + out["text"], link + out["html"])


def send_package(run_id: str, pkg: str, revised: bool = False, release_no: int | None = None,
                 to_override: str | None = None, test: bool = False) -> dict:
    """Build and send one package. `to_override` + test=True is the "send a test to me" path:
    it ignores the list and its switch and marks the subject [TEST]."""
    with get_db() as conn:
        cur = cursor(conn)
        run = _run_facts(cur, run_id)
        lst = get_list(cur, pkg)
    if not run:
        return {"package": pkg, "status": "skipped", "reason": "order not found"}
    if to_override:
        to = emails.split_addresses(to_override)
    else:
        if not lst or not lst["enabled"]:
            return {"package": pkg, "status": "off", "reason": "this email is switched off"}
        to = lst["emails"]
        if not to:
            return {"package": pkg, "status": "skipped", "reason": "no one is on this list"}
    files, skipped = run_docs.build_many(run_id, PACKAGES[pkg]["docs"])
    if not files:
        return {"package": pkg, "status": "skipped",
                "reason": "; ".join(r for _, r in skipped) or "nothing to attach"}
    spec = [{"doc": f["key"], "run_id": str(run_id)} for f in files]
    with get_db() as conn:
        cur = cursor(conn)
        if pkg == "leadership":
            subject, text, html = _leadership_body(cur, run, files, revised)
        else:
            subject, text, html = _simple_body(run, pkg, files, skipped, revised)
        # sent from a person's mailbox, so the first thing in the body says a system wrote it
        text, html = emails.AUTO_NOTICE + "\n\n" + text, emails.auto_notice_html() + html
        if test:
            subject = "[TEST] " + subject
        status = emails.send_or_queue(
            cur, to, subject, text, f"release_{pkg}" + ("_test" if test else ""),
            {"run_id": str(run_id), "release_no": release_no, "revised": revised,
             "skipped": [k for k, _ in skipped]},
            html=html, attachments=[(f["name"], f["data"], f["mime"]) for f in files],
            attachment_spec=spec)
    return {"package": pkg, "status": status, "to": to, "attached": [f["name"] for f in files],
            "not_attached": [{"doc": k, "reason": r} for k, r in skipped]}


def on_release(run_id: str) -> list:
    """Called after a release commits. Sends every switched-on package once for this release."""
    results = []
    try:
        with get_db() as conn:
            cur = cursor(conn)
            run = _run_facts(cur, run_id)
            if not run or run["status"] not in RELEASED:
                return results
            n = _release_count(cur, run_id) or 1
            routed = run.get("routing_status") == "routed"
            already = {p: _sent_before(cur, run_id, p, n) for p in ON_RELEASE}
        for pkg in ON_RELEASE:
            if already[pkg]:
                continue
            if pkg == "operations" and not routed:
                results.append({"package": pkg, "status": "waiting",
                                "reason": "goes when the routing workbook is imported"})
                continue
            results.append(send_package(run_id, pkg, revised=n > 1, release_no=n))
    except Exception as e:                           # never let mail trouble surface as a failed release
        print(f"[notify] on_release {run_id}: {type(e).__name__}: {e}", flush=True)
    return results


def on_routed(run_id: str) -> list:
    """Called after a routing workbook import commits. Operations gets its package now if the
    order is already released; a re-import after it went sends a REVISED one."""
    try:
        with get_db() as conn:
            cur = cursor(conn)
            run = _run_facts(cur, run_id)
            if not run or run["status"] not in RELEASED:
                return []
            n = _release_count(cur, run_id) or 1
            before = _sent_before(cur, run_id, "operations")
        return [send_package(run_id, "operations", revised=before > 0 or n > 1, release_no=n)]
    except Exception as e:
        print(f"[notify] on_routed {run_id}: {type(e).__name__}: {e}", flush=True)
        return []


def preview(run_id: str) -> dict:
    """What a release of this order would send, to whom. Builds nothing and sends nothing."""
    with get_db() as conn:
        cur = cursor(conn)
        run = _run_facts(cur, run_id)
        out = []
        for pkg in ON_RELEASE:
            lst = get_list(cur, pkg) or {}
            out.append({"package": pkg, "label": lst.get("label", pkg), "enabled": bool(lst.get("enabled")),
                        "to": lst.get("emails", []),
                        "documents": [run_docs.DOCS[k]["label"] for k in PACKAGES[pkg]["docs"]]})
    return {"run": run, "packages": out, "smtp_configured": emails.smtp_configured()}
