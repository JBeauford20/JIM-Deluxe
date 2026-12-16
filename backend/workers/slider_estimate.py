"""Fast estimate of the order the lift sliders would write (leadership design 2026-12-15, section 6).

This is NOT the engine. It answers in under a second so a slider can be moved and read; the full
engine run decides the order. Demand and stock are by product group; the order is then split
over the products the store has sold that are in this week's availability, in whole trays, against
each product's own supply. It leaves out what only the engine knows: which trays can share a shelf,
store master rules, SKU restrictions, released orders on the road and approved store requests.
Expect the full run to ship less.

build_base(cur)    slow part, once per availability batch and sales day: pace, stock, supply, prices
estimate(base, sliders, ...)   fast part, per slider move

Read-only: this module only SELECTs.
"""
from collections import defaultdict
import datetime
import math
import statistics

import demand_ledger as DL

CART_IN, CART_FULL_IN = 95.0, 78.0
REGION_SHORT = {"Northern": "North", "Southern": "South", "Western": "West"}
FILL_WEEKS, NEAR_OUT_WEEKS = 8, 3
CEILING = {"9cm": 13, "Terrarium": 12}           # weeks a group may be raised to when finishing a cart
CEILING_DEFAULT = 10
UNIT_CAP = {"H2O": 36, "Terrarium": 12}          # about 2 trays per family per store (fixed limit)
LANE = {"Northern": 176.0, "Southern": 182.0, "Western": 267.0}
LEDGER_DAYS = 90             # on-hand = deliveries less sales over this many days, capped by the DTS balance
TRAY_MIN_SHARE = 0.5         # soil product: nearest whole tray (engine rule); H2O and Terrarium round down
MIX_WEEKS = 13               # the store's own product mix is read from this many weeks of sales
SUB_TRAYS = 2                # a product the store has never sold ships at most this many trays
SLIDER_GROUPS = ["9cm", "12cm Standard", "12cm Canopy", "12cm Collector", "17cm", "H2O", "Terrarium"]
SLIDER_LABEL = {"9cm": "Littles (9cm)", "12cm Standard": "12cm Standard (incl. Climb-itt)", "12cm Canopy": "12cm Canopy",
                "12cm Collector": "12cm Collector + Rare Collector", "17cm": "17cm (all groups)", "H2O": "H2O",
                "Terrarium": "Terrarium"}


def build_base(cur, selldown_ramp=None):
    """Everything the estimate needs that does not depend on the sliders."""
    cur.execute("SELECT MAX(sale_date) AS mx FROM sales WHERE sale_date <= CURRENT_DATE")
    anchor = cur.fetchone()["mx"]
    cur.execute("""SELECT id::text AS id, shipping_week_start FROM availability_batches
                   ORDER BY shipping_week_start DESC NULLS LAST, created_at DESC LIMIT 1""")
    b = cur.fetchone()
    if not b or anchor is None:
        raise ValueError("No availability batch or no sales loaded yet.")
    ship = b["shipping_week_start"]
    landing = ship + datetime.timedelta(days=7)
    grp = DL.sku_groups(cur)
    led = DL.instock_pace(cur, anchor)
    cur.execute("SELECT store_id, city, state, region, volume_code, master_status, sku_rule FROM stores")
    stores = {r["store_id"]: dict(r) for r in cur.fetchall()}

    # stock now, by product: deliveries in the last 90 days less sales in them, capped by the DTS
    # balance (the engine's onhand_method "ledger"; checked against the July West and Sept North
    # physical counts 12/15). raw pace = last 3 full weeks.
    end = anchor - datetime.timedelta(days=(anchor.weekday() + 1) % 7)
    back = anchor - datetime.timedelta(days=LEDGER_DAYS)
    raw_from = end - datetime.timedelta(days=20)
    stock, raw, last_del = defaultdict(float), defaultdict(float), {}
    mix = defaultdict(lambda: defaultdict(float))            # (store, group) -> sku -> units, last MIX_WEEKS
    mix_from = end - datetime.timedelta(days=7 * MIX_WEEKS - 1)
    led_sku = defaultdict(float)
    cur.execute("""SELECT store_id, sku_id, SUM(units_delivered) AS u, MAX(delivery_date) AS d
                   FROM deliveries WHERE delivery_date > %s GROUP BY 1, 2""", (back,))
    for r in cur.fetchall():
        g = grp.get(r["sku_id"])
        if g:
            led_sku[(r["store_id"], r["sku_id"])] += float(r["u"] or 0)
            k = (r["store_id"], DL.family_root(g))
            if k not in last_del or r["d"] > last_del[k]:
                last_del[k] = r["d"]
    cur.execute("""SELECT store_id, sku_id, SUM(units_sold) AS um,
                          SUM(CASE WHEN sale_date > %s THEN units_sold ELSE 0 END) AS u,
                          SUM(CASE WHEN sale_date BETWEEN %s AND %s THEN units_sold ELSE 0 END) AS u3
                   FROM sales WHERE sale_date >= %s GROUP BY 1, 2""", (back, raw_from, end, min(mix_from, back)))
    for r in cur.fetchall():
        g = grp.get(r["sku_id"])
        if g:
            if (r["store_id"], r["sku_id"]) in led_sku:
                led_sku[(r["store_id"], r["sku_id"])] -= float(r["u"] or 0)
            raw[(r["store_id"], g)] += float(r["u3"] or 0) / 3.0
            if float(r["um"] or 0) > 0:
                mix[(r["store_id"], g)][r["sku_id"]] += float(r["um"])
    cur.execute("""SELECT store_id, sku_id, onhand_qty FROM dts_weekly_snapshot
                   WHERE period_end = (SELECT MAX(period_end) FROM dts_weekly_snapshot)""")
    dts = {(r["store_id"], r["sku_id"]): float(r["onhand_qty"] or 0) for r in cur.fetchall()}
    for (st, sku), u in led_sku.items():
        u = max(0.0, u)
        if (st, sku) in dts:
            u = min(u, max(0.0, dts[(st, sku)]))
        stock[(st, grp[sku])] += u

    # sell-down to landing at today's pace x the weekly ramp
    ramp = [float(x) for x in (selldown_ramp or [])]
    days, mult, w = max(0, (landing - anchor).days), 0.0, 0
    while days > 0:
        d = min(7, days)
        mult += d / 7.0 * (ramp[w] if w < len(ramp) else 1.0)
        days -= d
        w += 1

    # supply, price and shelf size by group from this week's availability
    cur.execute("""SELECT al.sku_id, SUM(al.units_available) AS u, MAX(k.wholesale_price_whl) AS p
                   FROM availability_lines al JOIN skus k ON k.sku_id = al.sku_id
                   WHERE al.batch_id::text = %s GROUP BY 1""", (b["id"],))
    av = {r["sku_id"]: (float(r["u"] or 0), float(r["p"] or 0)) for r in cur.fetchall()}
    cur.execute("""SELECT spp.sku_id, pp.units_per_tray, pp.clear_height_in, sc.trays_per_shelf
                   FROM sku_packing_profiles spp JOIN packing_profiles pp ON pp.id = spp.profile_id
                   LEFT JOIN shelf_configurations sc ON sc.profile_id = spp.profile_id
                        AND sc.cart_type_id = 'cc' AND sc.approved = true
                   ORDER BY spp.sku_id, spp.is_default DESC, spp.profile_id""")
    pk = {}
    for r in cur.fetchall():
        if r["sku_id"] not in pk and r["units_per_tray"] and r["trays_per_shelf"]:
            pk[r["sku_id"]] = (int(r["units_per_tray"]), int(r["trays_per_shelf"]), float(r["clear_height_in"] or 15))
    skus, by_group = {}, defaultdict(list)                   # shippable products this week
    for sku, (u, p) in av.items():
        g = grp.get(sku)
        if g and u > 0 and p > 0 and sku in pk:
            upt, tps, h = pk[sku]
            skus[sku] = {"group": g, "upt": upt, "tps": tps, "in": h, "price": p, "trays": int(u // upt)}
            by_group[g].append(sku)
    groups = {}
    for g, lst in by_group.items():
        lst.sort(key=lambda x: (-skus[x]["trays"], x))
        tot = sum(skus[x]["trays"] * skus[x]["upt"] for x in lst)
        groups[g] = {"supply": tot, "price": sum(skus[x]["trays"] * skus[x]["upt"] * skus[x]["price"] for x in lst) / max(1, tot),
                     "best": lst[0]}

    rows = defaultdict(dict)
    for (st, g), v in led["pace"].items():
        if st not in stores or g not in DL.SLIDER_OF:
            continue
        s = stores[st]
        rule = (s.get("sku_rule") or "").lower()
        if (s.get("master_status") or "").upper().startswith("DO NOT SHIP") or rule in ("do_not_ship", "holiday_only_directed"):
            continue                                   # store master: no routine order
        if rule == "littles_collectors_only" and not (g == "9cm" or "Collector" in g):
            continue
        rp = raw.get((st, g), 0.0)
        ld = last_del.get((st, DL.family_root(g)))
        m = {k: x for k, x in mix.get((st, g), {}).items() if k in skus}
        mt = sum(m.values())
        items = ([(k, x / mt, None) for k, x in sorted(m.items(), key=lambda kv: (-kv[1], kv[0]))] if mt > 0
                 else ([(groups[g]["best"], 1.0, SUB_TRAYS)] if g in groups else []))
        rows[st][g] = {"pace": v["pace"], "raw": rp, "trial": v["weeks_in_stock"] == 0 and not v.get("own_history"),
                       "items": items,
                       "stock": max(0.0, max(0.0, stock.get((st, g), 0.0)) - rp * mult),
                       "recent": bool(ld and (anchor - ld).days <= 14)}
    return {"batch_id": b["id"], "ship_week": ship, "landing": landing, "anchor": anchor, "window": led["window"],
            "sources": led["stats"], "stores": stores, "rows": dict(rows), "groups": groups, "skus": skus, "selldown_mult": round(mult, 3),
            "built_at": datetime.datetime.utcnow()}


def _trays(p, units, base):
    """{sku: trays} for {group: units}: split by the store's own mix, whole trays."""
    out = {}
    for g, u in units.items():
        if u <= 0:
            continue
        for sku, share, cap in p["items"].get(g, ()):
            k = base["skus"][sku]
            t = int(u * share // k["upt"]) if g in UNIT_CAP else int(math.floor(u * share / k["upt"] + (1 - TRAY_MIN_SHARE)))
            if cap is not None:
                t = min(t, cap)
            if t > 0:
                out[sku] = out.get(sku, 0) + t
    return out


def _shape(trays, base):
    """Cart inches, $ and units for {sku: trays}. Shelves may be shared, so part shelves count by share."""
    inches = usd = tot = 0.0
    for sku, t in trays.items():
        k = base["skus"][sku]
        inches += t / k["tps"] * k["in"]
        usd += t * k["upt"] * k["price"]
        tot += t * k["upt"]
    return inches, usd, tot


def estimate(base, sliders=None, one_cart_share=None, freight_pct=0.15, extra_cart=150.0, max_carts=3,
             fourth_cart_units=100.0, hold_weeks=5.0):
    """What the sliders would ship, by region. `sliders` {"Region|group": multiple}; blank = defaults."""
    share = {"Western": 0.15, "Northern": 0.20, "Southern": 0.20} if one_cart_share is None else one_cart_share
    G = base["groups"]
    plans = []
    not_due = no_supply_groups = 0
    for st, rows in base["rows"].items():
        reg = base["stores"][st]["region"]
        if reg not in LANE:
            continue
        dem, stock, cap = {}, {}, {}
        for g, r in rows.items():
            d = r["pace"] * DL.slider(sliders, reg, g)
            dem[g], stock[g] = d, r["stock"]
            one_shelf = 1e9
            if r["trial"] and r["items"]:
                k0 = base["skus"][r["items"][0][0]]
                one_shelf = k0["tps"] * k0["upt"]
            cap[g] = min(UNIT_CAP.get(g, 1e9), one_shelf)
        wk = {g: (stock[g] / dem[g] if dem[g] > 0 else 99.0) for g in dem}
        held = {g for g, r in rows.items() if r["recent"] and wk[g] >= hold_weeks}
        short = [g for g in dem if dem[g] > 0 and wk[g] < NEAR_OUT_WEEKS and g not in held]
        due = [g for g in short if g in G]
        no_supply_groups += len(short) - len(due)
        if not due:
            not_due += 1
            continue
        lost = sum(dem[g] * G[g]["price"] * (NEAR_OUT_WEEKS - wk[g]) for g in due)
        raw_wk = sum(r["raw"] for r in rows.values())
        plans.append({"st": st, "reg": reg, "dem": dem, "stock": stock, "cap": cap, "held": held, "due": set(due),
                      "items": {g: r["items"] for g, r in rows.items()},
                      "lost": lost, "cmax": 4 if raw_wk >= fourth_cart_units else max_carts})
    plans.sort(key=lambda p: (-p["lost"], p["st"]))

    def want(p, weeks_extra, carts_goal):
        """Units by group: due groups to 8 weeks, the rest raised toward their ceiling as needed."""
        u = {}
        for g, d in p["dem"].items():
            if g not in G or d <= 0 or g in p["held"]:
                continue
            top = CEILING.get(DL.family_root(g), CEILING.get(g, CEILING_DEFAULT))
            w = min(top, FILL_WEEKS + weeks_extra) if (g in p["due"] or weeks_extra > 0) else 0
            if w > 0:
                u[g] = min(p["cap"][g], max(0.0, w * d - p["stock"][g]))
        return u

    def freight(p, n):
        return LANE[p["reg"]] + extra_cart * max(0, n - 1)

    def size(p, min_carts=1):
        """Smallest order that fills `min_carts` carts and clears its freight minimum; None if it cannot."""
        for extra in range(0, 6):
            t = _trays(p, want(p, extra, min_carts), base)
            inches, usd, _tot = _shape(t, base)
            n = min(p["cmax"], int(inches // CART_FULL_IN))
            if n >= min_carts and usd >= freight(p, n) / freight_pct:
                return t, n
        return None

    left = {k: v["trays"] for k, v in base["skus"].items()}

    def take(p, t, min_carts):
        """Allocate {sku: trays} against what the DC has left; the order must still fill its carts."""
        got = {k: min(x, left[k]) for k, x in t.items() if left[k] > 0}
        inches, usd, tot = _shape(got, base)
        n = min(p["cmax"], int(inches // CART_FULL_IN))
        if n < min_carts or usd < freight(p, n) / freight_pct:
            return None
        if inches > n * CART_IN:                       # full carts only: drop the lowest-value trays that do not fit
            for k in sorted(got, key=lambda x: base["skus"][x]["price"] * base["skus"][x]["upt"] / base["skus"][x]["in"]):
                kk = base["skus"][k]
                while got[k] > 0 and inches > n * CART_IN:
                    got[k] -= 1
                    inches -= kk["in"] / kk["tps"]
            got = {k: x for k, x in got.items() if x > 0}
            inches, usd, tot = _shape(got, base)
            if usd < freight(p, n) / freight_pct:
                return None
        for k, x in got.items():
            left[k] -= x
        return {"p": p, "t": got, "n": n, "usd": usd, "units": tot}

    def give_back(o):
        for k, x in o["t"].items():
            left[k] += x

    held_why = defaultdict(int)
    orders = []
    for p in plans:
        r = size(p)
        if r is None:
            inches, usd, _t = _shape(_trays(p, want(p, 5, 1), base), base)
            held_why["cannot fill one full cart" if inches < CART_FULL_IN else "under the freight minimum"] += 1
            continue
        o = take(p, r[0], 1)
        if o is None:
            held_why["DC ran out of what it needs"] += 1
            continue
        orders.append(o)

    # one-cart limit by region: singles beyond the share try two full carts, else wait
    two_cart = 0
    if share:
        for reg in LANE:
            sh = float(share.get(reg, 0) or 0)
            if sh <= 0:
                continue
            for _pass in range(2):
                mine = [o for o in orders if o["p"]["reg"] == reg]
                multi = sum(o["n"] for o in mine if o["n"] > 1)
                singles = [o for o in mine if o["n"] == 1]
                allow = int(sh * multi / (1 - sh)) if sh < 1 else len(singles)
                for o in singles[allow:]:
                    r = size(o["p"], 2)
                    o2 = None
                    if r:
                        give_back(o)
                        o2 = take(o["p"], r[0], 2)
                        if o2 is None:
                            for k, x in o["t"].items():
                                left[k] -= x
                    if o2:
                        o.update(o2)
                        two_cart += 1
                    elif _pass == 1:
                        give_back(o)
                        o["drop"] = True
                        held_why["over the one-cart limit"] += 1
                orders = [o for o in orders if not o.get("drop")]

    def roll(sel):
        carts = sum(o["n"] for o in sel)
        usd = sum(o["usd"] for o in sel)
        frt = sum(freight(o["p"], o["n"]) for o in sel)
        wks = []
        for o in sel:
            gu = defaultdict(float)
            for k, x in o["t"].items():
                gu[base["skus"][k]["group"]] += x * base["skus"][k]["upt"]
            wks += [(o["p"]["stock"].get(g, 0.0) + u) / o["p"]["dem"][g] for g, u in gu.items() if o["p"]["dem"].get(g, 0) > 0]
        return {"stores": len(sel), "carts": carts, "units": round(sum(o["units"] for o in sel)), "wholesale": round(usd),
                "one_cart_stops": sum(1 for o in sel if o["n"] == 1),
                "one_cart_share": round(sum(1 for o in sel if o["n"] == 1) / carts, 3) if carts else None,
                "freight_pct": round(frt / usd, 3) if usd else None,
                "median_weeks_at_landing": round(statistics.median(wks), 1) if wks else None}

    by_region = {REGION_SHORT[r]: roll([o for o in orders if o["p"]["reg"] == r]) for r in LANE}
    implied = {}
    agg = defaultdict(lambda: [0.0, 0.0])
    for st, rows in base["rows"].items():
        reg = base["stores"][st]["region"]
        for g, r in rows.items():
            a = agg[(reg, DL.SLIDER_OF[g])]
            a[0] += r["pace"] * DL.slider(sliders, reg, g)
            a[1] += r["raw"]
    for (reg, sg), (d, rw) in agg.items():
        implied[f"{reg}|{sg}"] = {"demand": round(d), "raw": round(rw), "vs_raw": round(d / rw, 2) if rw > 0 else None}
    dc = defaultdict(lambda: [0.0, 0.0])
    for k, kk in base["skus"].items():
        x = dc[DL.SLIDER_OF.get(kk["group"], kk["group"])]
        x[0] += kk["trays"] * kk["upt"]
        x[1] += max(0, left[k]) * kk["upt"]
    return {"total": roll(orders), "by_region": by_region, "two_cart_stores": two_cart,
            "held": dict(held_why, **{"not due": not_due}), "near_out_groups_dc_cannot_supply": no_supply_groups,
            "dc": {k: {"available": round(v[0]), "left": round(v[1])} for k, v in dc.items()}, "implied": implied}
