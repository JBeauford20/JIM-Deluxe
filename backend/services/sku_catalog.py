"""SKU catalog (SKUs tab): the pure rules behind the Home Depot SKU list.

No database here, so every rule is unit-tested (tests/test_sku_catalog.py). The router
(routers/skus.py) reads the rows and hands them to these functions.

  engine_status  why the engine will or will not order a SKU on a routine run. It mirrors the
                 plannable gate in workers/ipr_engine.py (same order of checks) so this screen
                 and the run's validation decisions tell the same story.
  promo_state    is the SKU on a Home Depot ad or in a promotion today, or is one coming.
  add_ranks      overall and in-family rank on 13-week units sold.
  plan_edit      which requested changes are allowed for this role, and what actually changes.
"""
from datetime import date, timedelta

LOOKAHEAD_DAYS = 56          # "coming" = starts within 8 weeks, same horizon as the ad calendar
PRICE_ROLES = ("manager", "admin")
EDIT_ROLES = ("order_writer", "manager", "admin")
MAX_PRICE = 2000.0


def _f(v):
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def _d(v):
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None


# ── engine status ────────────────────────────────────────────────────────────
def engine_status(sku, pack, excluded_skus=(), excluded_families=()):
    """sku: {sku_id, ipr_family, approved}; pack: {units_per_tray, trays_per_shelf} or None."""
    fam = (sku.get("ipr_family") or "Unmapped")
    if str(sku.get("sku_id")) in {str(x) for x in (excluded_skus or ())}:
        return {"code": "excluded_sku", "label": "Excluded", "tone": "bad",
                "why": "Left out of routine orders by the excluded SKUs policy."}
    if fam in set(excluded_families or ()):
        return {"code": "excluded_family", "label": "Program only", "tone": "warn",
                "why": f"{fam} is not routine replenishment. It ships through promotions and programs."}
    if not pack or not pack.get("units_per_tray") or not pack.get("trays_per_shelf"):
        return {"code": "no_packing", "label": "No packing set-up", "tone": "bad",
                "why": "No approved tray and shelf configuration, so the engine cannot load it on a cart."}
    if fam == "Unmapped":
        return {"code": "unmapped", "label": "No family", "tone": "bad",
                "why": "No product family, so the engine leaves it out."}
    if not sku.get("approved"):
        return {"code": "routine_unapproved", "label": "Routine (family not approved)", "tone": "warn",
                "why": "Ordered on routine runs. Its family mapping has not been business-approved yet."}
    return {"code": "routine", "label": "Routine", "tone": "ok",
            "why": "Ordered on routine runs when there is availability and store demand."}


# ── promo / ad state ─────────────────────────────────────────────────────────
def _ad_matches(ad, sku_id, family):
    if ad.get("sku_id"):
        return str(ad["sku_id"]) == str(sku_id)
    return bool(ad.get("family")) and (family or "") == ad["family"]


def _ad_brief(ad):
    return {"id": ad.get("id"), "ad": ad.get("ad_description") or ad.get("item"), "type": ad.get("ad_type"),
            "ad_retail": _f(ad.get("ad_retail")), "start": str(ad.get("start_date") or ""),
            "end": str(ad.get("end_date") or ad.get("start_date") or ""),
            "region": ad.get("region_label") or ad.get("division") or "All",
            "confirmed": ad.get("status") == "confirmed",
            "by": "sku" if ad.get("sku_id") else "family"}


def promo_state(sku_id, family, ads, promos, today):
    """ads: ad_calendar rows. promos: {id, name, is_active, start_date, end_date, regions, sku_ids}.
    state: on_ad | promotion | coming | none."""
    now, coming, live_promos = [], [], []
    horizon = today + timedelta(days=LOOKAHEAD_DAYS)
    for ad in ads or ():
        if not _ad_matches(ad, sku_id, family):
            continue
        start = _d(ad.get("start_date"))
        end = _d(ad.get("end_date")) or start
        if not start:
            continue
        if start <= today <= end:
            now.append(_ad_brief(ad))
        elif today < start <= horizon:
            coming.append(_ad_brief(ad))
    for p in promos or ():
        if sku_id not in (p.get("sku_ids") or ()) or not p.get("is_active"):
            continue
        start, end = _d(p.get("start_date")), _d(p.get("end_date"))
        if (start and start > today) or (end and end < today):
            if start and today < start <= horizon:
                coming.append({"id": p.get("id"), "ad": p.get("name"), "type": "Promotion", "ad_retail": None,
                               "start": str(start), "end": str(end or ""), "confirmed": True, "by": "sku",
                               "region": ", ".join(p.get("regions") or []) or "All"})
            continue
        live_promos.append({"id": p.get("id"), "name": p.get("name"),
                            "start": str(start or ""), "end": str(end or ""),
                            "regions": list(p.get("regions") or [])})
    coming.sort(key=lambda a: a["start"])
    if now:
        state, label = "on_ad", "On ad"
    elif live_promos:
        state, label = "promotion", "In promotion"
    elif coming:
        state, label = "coming", "Ad coming"
    else:
        state, label = "none", "Not on promo"
    return {"state": state, "label": label, "ads_now": now, "ads_coming": coming, "promotions": live_promos}


# ── numbers ──────────────────────────────────────────────────────────────────
def trend_pct(u13, u13_prev):
    """Change in 13-week units against the 13 weeks before. None when there is no base."""
    a, b = _f(u13) or 0.0, _f(u13_prev) or 0.0
    if b <= 0:
        return None
    return round((a - b) / b * 100.0, 1)


def shipping_efficiency(units_sold, units_delivered):
    """Units sold / units delivered in the same period (TPC KPI). None when nothing delivered."""
    s, d = _f(units_sold) or 0.0, _f(units_delivered) or 0.0
    return round(s / d, 3) if d > 0 else None


def margin_pct(wholesale, retail):
    """Home Depot's margin at full retail: (retail - wholesale) / retail."""
    w, r = _f(wholesale), _f(retail)
    if not w or not r or r <= 0:
        return None
    return round((r - w) / r * 100.0, 1)


def realized_price(dollars, priced_units):
    d, u = _f(dollars), _f(priced_units)
    return round(d / u, 2) if d and u and u > 0 else None


def add_ranks(rows, key="u13"):
    """Rank on `key` (highest = 1) overall and inside each family. Rows with nothing sold
    are not ranked. Ties share the better rank."""
    sold = [r for r in rows if (_f(r.get(key)) or 0) > 0]

    def assign(group, field, of_field):
        group = sorted(group, key=lambda r: (-(_f(r.get(key)) or 0), str(r.get("sku_id"))))
        last, rank = None, 0
        for i, r in enumerate(group, 1):
            v = _f(r.get(key)) or 0
            if v != last:
                rank, last = i, v
            r[field], r[of_field] = rank, len(group)

    for r in rows:
        r["rank"] = r["rank_of"] = r["family_rank"] = r["family_rank_of"] = None
    assign(sold, "rank", "rank_of")
    fams = {}
    for r in sold:
        fams.setdefault(r.get("ipr_family") or "Unmapped", []).append(r)
    for g in fams.values():
        assign(g, "family_rank", "family_rank_of")
    return rows


# ── editing ──────────────────────────────────────────────────────────────────
def _price(v, name):
    p = _f(v)
    if p is None or p <= 0 or p > MAX_PRICE:
        raise ValueError(f"{name} must be a dollar amount above 0 and no more than {MAX_PRICE:,.0f}.")
    return round(p, 2)


def plan_edit(body, role, current, families):
    """body: requested fields (None = not sent). current: the SKU as stored.
    Returns {field: (old, new)} of real changes. Raises PermissionError / ValueError."""
    if role not in EDIT_ROLES:
        raise PermissionError("Only an order writer, manager or admin can change a SKU.")
    ch = {}
    if body.get("active") is not None:
        new = bool(body["active"])
        if new != bool(current.get("active")):
            ch["active"] = (bool(current.get("active")), new)
    if body.get("upc") is not None:
        new = "".join(str(body["upc"]).split())
        if new and (not new.isdigit() or not 8 <= len(new) <= 14):
            raise ValueError("UPC must be 8 to 14 digits.")
        if (new or None) != (str(current.get("upc") or "").strip() or None):
            ch["upc"] = (current.get("upc"), new or None)
    priced = {}
    if body.get("wholesale_price_whl") is not None:
        new = _price(body["wholesale_price_whl"], "Wholesale price")
        if new != _f(current.get("wholesale_price_whl")):
            priced["wholesale_price_whl"] = (_f(current.get("wholesale_price_whl")), new)
    if body.get("retail_price") is not None:
        new = _price(body["retail_price"], "Home Depot retail price")
        if new != _f(current.get("retail_price")):
            priced["retail_price"] = (_f(current.get("retail_price")), new)
    if body.get("ipr_family") is not None:
        new = str(body["ipr_family"]).strip()
        if new not in set(families or ()):
            raise ValueError("Pick one of the existing product families.")
        if new != (current.get("ipr_family") or ""):
            priced["ipr_family"] = (current.get("ipr_family"), new)
    if priced and role not in PRICE_ROLES:
        raise PermissionError("Only a manager or admin can change prices or the product family.")
    ch.update(priced)
    w = ch["wholesale_price_whl"][1] if "wholesale_price_whl" in ch else _f(current.get("wholesale_price_whl"))
    r = ch["retail_price"][1] if "retail_price" in ch else _f(current.get("retail_price"))
    if ("wholesale_price_whl" in ch or "retail_price" in ch) and w and r and w >= r:
        raise ValueError("Wholesale price must be below the Home Depot retail price.")
    return ch
