"""Ad calendar (Josh 2026-12-02): the retailer's ad and promo calendar, so a run knows which
ads it has to supply, which ads are live when its trucks land, and which are coming.

READ-ONLY. Nothing here changes an order. The engine calls report() at the end of a run and
stores the result in the run summary; quantities for an ad still enter a run through an
approved scenario.

An ad's stores are resolved against the current store master every run (never a saved list):
market numbers when the ad names them, else region names, else merchants, else the division.
"""
from datetime import date, timedelta

LOOKAHEAD_WEEKS = 8


def _norm(s):
    return " ".join(str(s or "").lower().replace("-", " ").replace("/pr", "").split())


_ALIAS = {"midsouth": "mid south", "midwest": "mid west", "pac mountain desert": "pac mtn desert"}


def _region(s):
    n = _norm(s)
    return _ALIAS.get(n, n)


def table_exists(cur):
    cur.execute("SELECT 1 AS ok FROM information_schema.tables WHERE table_name = 'ad_calendar'")
    return bool(cur.fetchone())


def scope_stores(ad, store_rows):
    """store_rows: dicts with store_id, division, merchant, region_name, market_number, active."""
    mk = set(ad.get("market_numbers") or [])
    rg = {_region(x) for x in (ad.get("region_names") or [])}
    mr = {_norm(x) for x in (ad.get("merchants") or []) if _norm(x) != "all"}
    dv = _norm(ad.get("division"))
    out = set()
    for s in store_rows:
        if not s.get("active"):
            continue
        if mk:
            ok = s.get("market_number") in mk
        elif rg:
            ok = _region(s.get("region_name")) in rg
        elif mr:
            ok = _norm(s.get("merchant")) in mr
        elif dv and dv != "all":
            ok = _norm(s.get("division")) == dv
        else:
            ok = True
        if ok:
            out.add(s["store_id"])
    return out


def _is_item(ad, sku_id, family):
    if ad.get("sku_id"):
        return sku_id == ad["sku_id"]
    return bool(ad.get("family")) and (family or "") == ad["family"]


def report(cur, shipping_week, ship_units, sku_family, store_arrival=None, default_arrival=None):
    """ship_units: {(store_id, sku_id): units on this order}. sku_family: {sku_id: family}.
    store_arrival: {store_id: date the order lands}. Returns the summary block."""
    out = {"loaded": False, "shipping_this_week": [], "live_at_arrival": [], "coming": [], "needs_review": 0}
    if not table_exists(cur):
        return out
    cur.execute("""SELECT * FROM ad_calendar
                   WHERE COALESCE(end_date, start_date) >= %s ORDER BY start_date, id""", (shipping_week,))
    ads = [dict(r) for r in cur.fetchall()]
    out["loaded"] = True
    if not ads:
        return out
    cur.execute("SELECT store_id, division, merchant, region_name, market_number, active FROM stores")
    store_rows = [dict(r) for r in cur.fetchall()]
    by_store = {}
    for (st, sk), u in ship_units.items():
        if u:
            by_store.setdefault(st, []).append((sk, u))
    horizon = shipping_week + timedelta(weeks=LOOKAHEAD_WEEKS)
    for ad in ads:
        weeks = list(ad.get("ship_weeks") or [])
        scope = scope_stores(ad, store_rows)
        row = {"id": ad["id"], "item": ad.get("item"), "ad": ad.get("ad_description"), "type": ad.get("ad_type"),
               "division": ad.get("division"),
               "region": (None if _norm(ad.get("region_label")) in ("", "all") else ad.get("region_label")),
               "start": str(ad.get("start_date") or ""), "end": str(ad.get("end_date") or ""),
               "ship_weeks": [str(w) for w in weeks], "stores_in_scope": len(scope),
               "stores_stated": ad.get("store_count_stated"), "qty_per_store": ad.get("qty_per_store"),
               "unit_need": ad.get("unit_need"), "status": ad.get("status"), "review_note": ad.get("review_note")}
        if ad.get("status") != "confirmed":
            out["needs_review"] += 1
        got = {st: sum(u for sk, u in by_store.get(st, []) if _is_item(ad, sk, sku_family.get(sk))) for st in scope}
        row["stores_shipped_item"] = sum(1 for v in got.values() if v > 0)
        row["units_shipped_item"] = int(sum(got.values()))
        if store_arrival is not None and ad.get("start_date"):
            row["stores_landing_after_ad_starts"] = sum(
                1 for st in scope if got.get(st) and (store_arrival.get(st) or default_arrival) and
                (store_arrival.get(st) or default_arrival) > ad["start_date"])
        if shipping_week in weeks:
            if ad.get("qty_per_store"):
                row["stores_under_qty"] = sum(1 for v in got.values() if v < ad["qty_per_store"])
            out["shipping_this_week"].append(row)
        elif ad.get("start_date") and ad["start_date"] <= (default_arrival or shipping_week) + timedelta(days=6) \
                and (ad.get("end_date") or ad["start_date"]) >= shipping_week:
            out["live_at_arrival"].append(row)
        elif (min(weeks) if weeks else ad.get("start_date") or date.max) <= horizon:
            out["coming"].append(row)
    return out


def log_lines(rep):
    if not rep.get("loaded"):
        return []
    ls = []
    for r in rep["shipping_this_week"]:
        s = (f"Ad shipping this week: {r['item']} ({r['ad']}), {r['region'] or r['division']}, ad runs {r['start']} to "
             f"{r['end']}: {r['stores_shipped_item']} of {r['stores_in_scope']} stores get the item, "
             f"{r['units_shipped_item']:,} units" + (f" against a need of {r['unit_need']:,}" if r.get("unit_need") else ""))
        if r.get("stores_landing_after_ad_starts"):
            s += f"; {r['stores_landing_after_ad_starts']} stores land after the ad starts"
        ls.append(s)
    for r in rep["live_at_arrival"]:
        ls.append(f"Ad live when this order lands: {r['item']} ({r['ad']}), {r['region'] or r['division']}, "
                  f"{r['start']} to {r['end']}: {r['stores_shipped_item']} of {r['stores_in_scope']} stores get the item")
    for r in rep["coming"]:
        ls.append(f"Ad coming: {r['item']} ({r['ad']}), {r['region'] or r['division']}, starts {r['start']}, "
                  f"ship week(s) {', '.join(r['ship_weeks']) or 'not set'}, {r['stores_in_scope']} stores")
    return ls
