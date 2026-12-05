"""SKUs tab — the Home Depot SKU list: prices, promo and ad status, sales, ranks, engine status.

  GET  /api/skus/            every SKU with its numbers (cached a few minutes per sales date)
  GET  /api/skus/{id}        one SKU: weekly sales, regions, top stores, ads, change history
  PUT  /api/skus/{id}/edit   change active / UPC (order writer+) or prices / family (manager+)

Reads only what the engine already uses (skus, pricebook_hd, ipr_family_map, sales,
deliveries, promotions, ad_calendar, dts_weekly_snapshot). Optional sources sit behind a
savepoint: a missing table leaves that column blank and is named in `missing`, never a 500.
"""
import json
import threading
import time
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from db import get_db, cursor
from routers.auth import get_current_user, require_role
from routers.concurrency import log_change
from services import sku_catalog as C
from services.post_delivery import DEDUP_DELIVERIES

router = APIRouter()

CANCELLED = ("cancelled", "canceled", "failed", "rejected", "superseded", "deleted")
CACHE_SECONDS = 300
_cache = {"at": 0.0, "data": None}
_lock = threading.Lock()


def _bust():
    _cache["at"], _cache["data"] = 0.0, None


def _opt(cur, name, sql, params=None):
    """Run an optional read. None (and the transaction left usable) when it fails."""
    cur.execute(f"SAVEPOINT {name}")
    try:
        cur.execute(sql, params)
        rows = [dict(r) for r in cur.fetchall()]
        cur.execute(f"RELEASE SAVEPOINT {name}")
        return rows
    except Exception:
        cur.execute(f"ROLLBACK TO SAVEPOINT {name}")
        return None


def _f(v):
    return None if v is None else float(v)


def _settings(cur):
    rows = _opt(cur, "sk_set", "SELECT key, value FROM ipr_settings WHERE key IN ('excluded_skus', 'excluded_families')")
    s = {r["key"]: r["value"] for r in (rows or [])}
    return (s.get("excluded_skus") or []), (s.get("excluded_families") or [])


def _promos(cur):
    promos = _opt(cur, "sk_pr", "SELECT id, name, regions, start_date, end_date, is_active FROM promotions") or []
    links = _opt(cur, "sk_prs", "SELECT promotion_id, sku_id FROM promotion_skus") or []
    by = {}
    for l in links:
        by.setdefault(l["promotion_id"], set()).add(l["sku_id"])
    for p in promos:
        p["sku_ids"] = by.get(p["id"], set())
    return promos


def _ads(cur, today):
    return _opt(cur, "sk_ad", """SELECT * FROM ad_calendar
                                 WHERE COALESCE(end_date, start_date) >= %s ORDER BY start_date, id""", (today,))


def _master(cur, sku_id=None):
    where = "WHERE k.sku_id = %s" if sku_id is not None else ""
    cur.execute(f"""SELECT k.*, fm.ipr_family, COALESCE(fm.approved, false) AS approved,
                           pb.retail_price, pb.upc AS pricebook_upc
                    FROM skus k
                    LEFT JOIN ipr_family_map fm ON fm.sku_id = k.sku_id
                    LEFT JOIN pricebook_hd pb ON pb.sku_id = k.sku_id {where}""",
                ((sku_id,) if sku_id is not None else None))
    return [dict(r) for r in cur.fetchall()]


def _packing(cur):
    rows = _opt(cur, "sk_pk", """
        SELECT spp.sku_id, spp.profile_id, pp.units_per_tray, sc.trays_per_shelf, sc.max_shelves
        FROM sku_packing_profiles spp
        JOIN packing_profiles pp ON pp.id = spp.profile_id
        LEFT JOIN shelf_configurations sc ON sc.profile_id = spp.profile_id
             AND sc.cart_type_id = 'cc' AND sc.approved = true
        ORDER BY spp.is_default DESC NULLS LAST""")
    out = {}
    for r in rows or []:
        out.setdefault(r["sku_id"], r)          # default profile first
    return out, rows is None


def _row(k, pack, ex_skus, ex_fams, ads, promos, today):
    """One SKU as the screen shows it (before sales numbers are attached)."""
    sid = k["sku_id"]
    pk = pack.get(sid)
    whl, ret = _f(k.get("wholesale_price_whl")), _f(k.get("retail_price"))
    return {
        "sku_id": sid, "description": k.get("description"),
        "ipr_family": k.get("ipr_family") or "Unmapped", "approved": bool(k.get("approved")),
        "family": k.get("family"), "group": k.get("legacy_product_group"), "program": k.get("program"),
        "size": k.get("size_category"), "is_holiday": bool(k.get("is_holiday")),
        "active": k.get("active") is not False,
        "upc": k.get("upc") or k.get("pricebook_upc"),
        "wholesale": whl, "retail": ret, "margin_pct": C.margin_pct(whl, ret),
        "units_per_tray": (pk or {}).get("units_per_tray"),
        "trays_per_shelf": (pk or {}).get("trays_per_shelf"),
        "engine": C.engine_status(k, pk, ex_skus, ex_fams),
        "promo": C.promo_state(sid, k.get("family"), ads or [], promos, today),
    }


def _build():
    with get_db() as conn:
        cur = cursor(conn)
        missing = []
        cur.execute("SELECT MAX(sale_date) AS mx FROM sales WHERE sale_date <= CURRENT_DATE")
        asof = cur.fetchone()["mx"]
        today = date.today()
        ex_skus, ex_fams = _settings(cur)
        promos = _promos(cur)
        ads = _ads(cur, today)
        if ads is None:
            missing.append("ad calendar")
        pack, pack_missing = _packing(cur)
        if pack_missing:
            missing.append("packing set-up")
        rows = [_row(k, pack, ex_skus, ex_fams, ads, promos, today) for k in _master(cur)]

        sales, deliv, snap, run_units, run = {}, {}, {}, {}, None
        if asof:
            d28, d91, d182 = (asof - timedelta(days=n) for n in (28, 91, 182))
            ystart = date(asof.year, 1, 1)
            cur.execute("""
                SELECT sku_id,
                       COALESCE(SUM(units_sold) FILTER (WHERE sale_date > %(d28)s), 0)::float AS u4,
                       COALESCE(SUM(units_sold) FILTER (WHERE sale_date > %(d91)s), 0)::float AS u13,
                       COALESCE(SUM(units_sold) FILTER (WHERE sale_date <= %(d91)s AND sale_date > %(d182)s), 0)::float AS u13_prev,
                       COALESCE(SUM(dollars) FILTER (WHERE sale_date > %(d91)s), 0)::float AS d13,
                       COALESCE(SUM(units_sold) FILTER (WHERE sale_date > %(d91)s AND dollars IS NOT NULL
                                                         AND units_sold > 0), 0)::float AS u13_priced,
                       COALESCE(SUM(dollars) FILTER (WHERE sale_date > %(d91)s AND dollars IS NOT NULL
                                                      AND units_sold > 0), 0)::float AS d13_priced,
                       COUNT(DISTINCT store_id) FILTER (WHERE sale_date > %(d91)s AND units_sold > 0) AS stores13,
                       COALESCE(SUM(units_sold) FILTER (WHERE sale_date >= %(ys)s), 0)::float AS ytd_units,
                       COALESCE(SUM(dollars) FILTER (WHERE sale_date >= %(ys)s), 0)::float AS ytd_dollars,
                       MAX(sale_date) FILTER (WHERE units_sold > 0) AS last_sale
                FROM sales WHERE sale_date > %(lo)s AND sale_date <= %(asof)s GROUP BY sku_id
            """, {"d28": d28, "d91": d91, "d182": d182, "ys": ystart, "asof": asof,
                  "lo": min(d182, ystart - timedelta(days=1))})
            sales = {r["sku_id"]: dict(r) for r in cur.fetchall()}
            got = _opt(cur, "sk_dl", f"""
                SELECT sku_id, COALESCE(SUM(units_delivered) FILTER (WHERE delivery_date > %(d91)s), 0)::float AS del13,
                       COUNT(DISTINCT store_id) FILTER (WHERE delivery_date > %(d91)s) AS stores_del13,
                       MAX(delivery_date) AS last_delivery
                FROM {DEDUP_DELIVERIES} d WHERE delivery_date > %(d182)s AND delivery_date <= %(asof)s
                GROUP BY sku_id""", {"d91": d91, "d182": d182, "asof": asof})
            if got is None:
                missing.append("deliveries")
            deliv = {r["sku_id"]: r for r in (got or [])}
            got = _opt(cur, "sk_sn", """
                WITH last AS (SELECT MAX(period_end) AS pe FROM dts_weekly_snapshot)
                SELECT s.sku_id,
                       SUM(s.onhand_qty) FILTER (WHERE s.period_end = last.pe) AS on_hand,
                       COUNT(DISTINCT s.store_id) FILTER (WHERE s.period_end = last.pe AND s.onhand_qty > 0) AS stores_on_hand,
                       SUM(s.dump_qty) AS dumped13, MAX(last.pe) AS snapshot_date
                FROM dts_weekly_snapshot s, last
                WHERE s.period_end > last.pe - 91 GROUP BY s.sku_id""")
            if got is None:
                missing.append("store on-hand and dumps")
            snap = {r["sku_id"]: r for r in (got or [])}
        got = _opt(cur, "sk_run", """SELECT id, shipping_week, run_at, status FROM recommendation_runs
                                     WHERE engine_version = 'v2' AND COALESCE(status, '') NOT IN %s
                                     ORDER BY run_at DESC LIMIT 1""", (CANCELLED,))
        run = got[0] if got else None
        if run:
            got = _opt(cur, "sk_ru", """
                SELECT ol.sku_id, SUM(COALESCE(ol.approved_qty, ol.draft_qty, ol.recommended_qty)) AS units,
                       COUNT(DISTINCT od.store_id) AS stores
                FROM orders od JOIN order_lines ol ON ol.order_id = od.id
                WHERE od.run_id = %s GROUP BY ol.sku_id""", (run["id"],))
            run_units = {r["sku_id"]: r for r in (got or [])}

        for r in rows:
            sid = r["sku_id"]
            s, dl, sn, ru = sales.get(sid, {}), deliv.get(sid, {}), snap.get(sid, {}), run_units.get(sid, {})
            r.update({
                "u4": s.get("u4", 0.0), "u13": s.get("u13", 0.0), "u13_prev": s.get("u13_prev", 0.0),
                "d13": s.get("d13", 0.0), "stores13": int(s.get("stores13") or 0),
                "ytd_units": s.get("ytd_units", 0.0), "ytd_dollars": s.get("ytd_dollars", 0.0),
                "last_sale": s.get("last_sale"),
                "trend_pct": C.trend_pct(s.get("u13"), s.get("u13_prev")),
                "realized_price": C.realized_price(s.get("d13_priced"), s.get("u13_priced")),
                "del13": _f(dl.get("del13")) or 0.0, "stores_del13": int(dl.get("stores_del13") or 0),
                "last_delivery": dl.get("last_delivery"),
                "efficiency": C.shipping_efficiency(s.get("u13"), dl.get("del13")),
                "on_hand": (int(sn["on_hand"]) if sn.get("on_hand") is not None else None),
                "stores_on_hand": (int(sn["stores_on_hand"]) if sn.get("stores_on_hand") is not None else None),
                "dumped13": (int(sn["dumped13"]) if sn.get("dumped13") is not None else None),
                "run_units": (int(ru["units"]) if ru.get("units") is not None else 0),
                "run_stores": int(ru.get("stores") or 0),
            })
            # sold below the Home Depot retail price on average = marked down / promo priced
            rp, ret = r["realized_price"], r["retail"]
            r["below_retail_pct"] = round((ret - rp) / ret * 100.0, 1) if rp and ret and rp < ret else 0.0 if rp and ret else None
        C.add_ranks(rows, "u13")
        rows.sort(key=lambda r: (r["rank"] is None, r["rank"] or 0, str(r["description"] or "")))
        snap_date = next((v.get("snapshot_date") for v in snap.values() if v.get("snapshot_date")), None)
        return {"sales_through": asof, "snapshot_date": snap_date,
                "run": ({"id": str(run["id"]), "shipping_week": run["shipping_week"]} if run else None),
                "families": sorted({r["ipr_family"] for r in rows}),
                "missing": missing, "rows": rows}


@router.get("/")
def list_skus(refresh: bool = False, user=Depends(get_current_user)):
    """Every SKU with prices, promo status, sales, ranks and engine status."""
    with _lock:
        if refresh or not _cache["data"] or time.time() - _cache["at"] > CACHE_SECONDS:
            _cache["data"], _cache["at"] = _build(), time.time()
        return _cache["data"]


@router.get("/{sku_id}")
def sku_detail(sku_id: int, user=Depends(get_current_user)):
    with get_db() as conn:
        cur = cursor(conn)
        m = _master(cur, sku_id)
        if not m:
            raise HTTPException(404, "SKU not found")
        k = m[0]
        cur.execute("SELECT MAX(sale_date) AS mx FROM sales WHERE sale_date <= CURRENT_DATE")
        asof = cur.fetchone()["mx"]
        today = date.today()
        out = {"sku_id": sku_id, "sales_through": asof, "weekly": [], "regions": [], "top_stores": [],
               "history": [], "ads": [], "stores_total": None}
        if asof:
            d91, d182 = asof - timedelta(days=91), asof - timedelta(days=182)
            cur.execute("""SELECT date_trunc('week', sale_date)::date AS week,
                                  COALESCE(SUM(units_sold), 0)::float AS units,
                                  COALESCE(SUM(dollars), 0)::float AS dollars,
                                  COUNT(DISTINCT store_id) FILTER (WHERE units_sold > 0) AS stores
                           FROM sales WHERE sku_id = %s AND sale_date > %s AND sale_date <= %s
                           GROUP BY 1 ORDER BY 1""", (sku_id, d182, asof))
            out["weekly"] = cur.fetchall()
            cur.execute("""SELECT COALESCE(NULLIF(st.region, ''), 'No region') AS region,
                                  COALESCE(SUM(s.units_sold), 0)::float AS units,
                                  COALESCE(SUM(s.dollars), 0)::float AS dollars,
                                  COUNT(DISTINCT s.store_id) FILTER (WHERE s.units_sold > 0) AS stores
                           FROM sales s JOIN stores st ON st.store_id = s.store_id
                           WHERE s.sku_id = %s AND s.sale_date > %s AND s.sale_date <= %s
                           GROUP BY 1 ORDER BY units DESC""", (sku_id, d91, asof))
            out["regions"] = cur.fetchall()
            cur.execute("""SELECT s.store_id, st.store_name, st.city, st.state, st.region,
                                  COALESCE(SUM(s.units_sold), 0)::float AS units,
                                  COALESCE(SUM(s.dollars), 0)::float AS dollars
                           FROM sales s JOIN stores st ON st.store_id = s.store_id
                           WHERE s.sku_id = %s AND s.sale_date > %s AND s.sale_date <= %s
                           GROUP BY s.store_id, st.store_name, st.city, st.state, st.region
                           HAVING SUM(s.units_sold) > 0 ORDER BY units DESC LIMIT 15""", (sku_id, d91, asof))
            out["top_stores"] = cur.fetchall()
            got = _opt(cur, "skd_st", "SELECT COUNT(*) AS n FROM stores WHERE active = true")
            out["stores_total"] = got[0]["n"] if got else None
        ads = _opt(cur, "skd_ad", """SELECT * FROM ad_calendar
                                     WHERE sku_id = %s OR (sku_id IS NULL AND family = %s)
                                     ORDER BY start_date DESC NULLS LAST LIMIT 40""", (sku_id, k.get("family"))) or []
        out["ads"] = [dict(C._ad_brief(a), live=bool(a.get("start_date") and a["start_date"] <= today
                                                    <= (a.get("end_date") or a["start_date"]))) for a in ads]
        out["promotions"] = [{"id": p["id"], "name": p["name"], "is_active": p["is_active"],
                              "start": p["start_date"], "end": p["end_date"], "regions": p["regions"]}
                             for p in _promos(cur) if sku_id in p["sku_ids"]]
        got = _opt(cur, "skd_h", """SELECT action, user_email, created_at FROM change_log
                                    WHERE entity = 'sku' AND entity_id = %s ORDER BY created_at DESC LIMIT 30""",
                   (str(sku_id),)) or []
        for h in got:
            try:
                h["action"] = json.loads(h["action"])
            except (TypeError, ValueError):
                h["action"] = {"note": h["action"]}
        out["history"] = got
        return out


class SkuEdit(BaseModel):
    active:              Optional[bool] = None
    upc:                 Optional[str] = Field(None, max_length=20)
    wholesale_price_whl: Optional[float] = None
    retail_price:        Optional[float] = None
    ipr_family:          Optional[str] = Field(None, max_length=80)
    reason:              str = Field(min_length=3, max_length=300)


@router.put("/{sku_id}/edit")
def edit_sku(sku_id: int, body: SkuEdit, user=Depends(require_role(*C.EDIT_ROLES))):
    """Change a SKU. Active and UPC: order writer and above. Prices and product family:
    manager or admin. Every change is logged with who, when, why and before/after, and
    applies from the next engine run."""
    email = user.get("email") if isinstance(user, dict) else None
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("SELECT sku_id FROM skus WHERE sku_id = %s FOR UPDATE", (sku_id,))
        if not cur.fetchone():
            raise HTTPException(404, "SKU not found")
        k = _master(cur, sku_id)[0]
        cur.execute("SELECT DISTINCT ipr_family FROM ipr_family_map ORDER BY 1")
        fams = [r["ipr_family"] for r in cur.fetchall()]
        try:
            ch = C.plan_edit(body.model_dump(exclude={"reason"}), user["role"], k, fams)
        except PermissionError as e:
            raise HTTPException(403, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        if not ch:
            raise HTTPException(409, "Nothing changed. Those are already the saved values.")
        sets, params = [], []
        for col in ("active", "upc", "wholesale_price_whl"):
            if col in ch:
                sets.append(f"{col} = %s")
                params.append(ch[col][1])
        if sets:
            cur.execute(f"UPDATE skus SET {', '.join(sets)} WHERE sku_id = %s", params + [sku_id])
        if "retail_price" in ch:
            cur.execute("UPDATE pricebook_hd SET retail_price = %s WHERE sku_id = %s", (ch["retail_price"][1], sku_id))
            if cur.rowcount == 0:
                raise HTTPException(422, "This SKU is not in the Home Depot pricebook yet, so there is no retail "
                                         "price to change. Load the pricebook row first.")
        if "ipr_family" in ch:
            cur.execute("""INSERT INTO ipr_family_map (sku_id, ipr_family, approved, source)
                           VALUES (%s, %s, true, %s)
                           ON CONFLICT (sku_id) DO UPDATE SET ipr_family = EXCLUDED.ipr_family, approved = true,
                               source = EXCLUDED.source, updated_at = now()""",
                        (sku_id, ch["ipr_family"][1], f"SKUs tab: {email or 'manager'} {date.today().isoformat()}"))
        log_change(cur, None, "sku", sku_id,
                   json.dumps({"reason": body.reason.strip(),
                               "changes": {f: {"old": o, "new": n} for f, (o, n) in ch.items()}}, default=str), email)
    _bust()
    return {"sku_id": sku_id, "changed": {f: {"old": o, "new": n} for f, (o, n) in ch.items()},
            "applies": "next engine run"}
