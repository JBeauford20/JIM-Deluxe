"""In-stock pace by store x product group, and the lift sliders that turn it into demand.

Design (leadership proposal 2026-12-15, "one number drives the order"):
    demand per week = the store's in-stock pace for the group x the lift slider (region x group)

In-stock pace: units per week in the weeks the group's FAMILY was in stock at that store, over the
last `weeks` full Monday-Sunday weeks. A family is in stock in a week when the store holds fresh
stock: everyday units received in the `fresh_weeks` weeks ending that week, minus units sold in
those weeks before it, is at least `min_fresh_units`. Holiday product is left out of both sides.
A store x group with no in-stock week gets its region x grade median pace, marked as a trial.

Read-only: this module only SELECTs.
"""
from collections import defaultdict
import datetime
import statistics

# special SKUs that sit in a group other than their mapped family's
SKU_GROUP = {1011854263: "12cm Canopy", 1012756226: "12cm Collector", 1015555690: "12cm Collector",
             1012994247: "12cm Rare Collector", 1014394410: "17cm Climb-itt", 1012756225: "17cm Collector",
             1013310818: "17cm Rare Collector"}
FAMILY_GROUP = {"9cm Standard": "9cm", "9cm Canopy/Hanging Basket": "9cm", "12cm Standard": "12cm Standard",
                "12cm Canopy/Hanging Basket": "12cm Canopy", "12cm Collector": "12cm Collector",
                "12cm Rare Collector": "12cm Rare Collector", "12cm Other": "12cm Rare Collector",
                "17cm Standard": "17cm Standard", "17cm Collector": "17cm Collector",
                "17cm Rare Collector": "17cm Rare Collector", "17cm Other": "17cm Standard", "H2O": "H2O",
                "Terrarium": "Terrarium"}
# which slider a group reads
SLIDER_OF = {"9cm": "9cm", "12cm Standard": "12cm Standard", "12cm Climb-itt": "12cm Standard",
             "12cm Canopy": "12cm Canopy", "12cm Collector": "12cm Collector", "12cm Rare Collector": "12cm Collector",
             "17cm Standard": "17cm", "17cm Collector": "17cm", "17cm Rare Collector": "17cm", "17cm Climb-itt": "17cm",
             "H2O": "H2O", "Terrarium": "Terrarium"}
SLIDER_MIN, SLIDER_MAX, SLIDER_MAX_BY = 0.5, 3.0, {"H2O": 2.0}
# defaults = last January in-stock weeks vs in-stock weeks now (review 12/15); keys "Region|slider group"
DEFAULT_SLIDERS = {
    "Northern|9cm": 1.08, "Southern|9cm": 1.49, "Western|9cm": 1.57,
    "Northern|12cm Standard": 1.91, "Southern|12cm Standard": 0.99, "Western|12cm Standard": 1.94,
    "Northern|12cm Canopy": 0.63, "Southern|12cm Canopy": 1.04, "Western|12cm Canopy": 1.32,
    "Northern|12cm Collector": 1.27, "Southern|12cm Collector": 2.75, "Western|12cm Collector": 4.19,
}


def family_root(group):
    r = str(group).split(" ")[0]
    return r if r in ("9cm", "12cm", "17cm") else str(group)


def sku_groups(cur):
    """{sku_id: group} for everyday product."""
    cur.execute("""SELECT s.sku_id, s.description AS d, s.family AS fam, s.is_holiday, m.ipr_family AS f
                   FROM skus s JOIN ipr_family_map m ON m.sku_id = s.sku_id""")
    out = {}
    for r in cur.fetchall():
        r = dict(r)
        if r.get("is_holiday") or (r.get("fam") or "") == "Holiday":
            continue
        g = SKU_GROUP.get(r["sku_id"]) or FAMILY_GROUP.get(r["f"])
        if not g and r["f"] == "Climb-ITT" and "12cm" in (r["d"] or "").lower():
            g = "12cm Climb-itt"
        if g:
            out[r["sku_id"]] = g
    return out


def slider(sliders, region, group):
    """The lift for a region and group: the measured default, or a hand-set value kept inside the allowed range."""
    sg = SLIDER_OF.get(group, group)
    d = DEFAULT_SLIDERS.get(f"{region}|{sg}", 1.0)
    v = (sliders or {}).get(f"{region}|{sg}")
    if v is None:
        return d                      # measured defaults are kept as measured (Jason 12/15: no cap)
    return max(SLIDER_MIN, min(max(SLIDER_MAX_BY.get(sg, SLIDER_MAX), d), float(v)))


def _window(cur, grp, start, weeks, fresh_weeks, min_fresh_units, stock_test="before"):
    """In-stock selling in the `weeks` Mon-Sun weeks from `start`: {(store, group): (units, in-stock weeks)}."""
    end = start + datetime.timedelta(days=7 * weeks - 1)
    back = start - datetime.timedelta(days=7 * fresh_weeks)
    wk = lambda d: (d - back).days // 7                    # week index, 0 = first look-back week
    n_all = fresh_weeks + weeks
    sold = defaultdict(lambda: [0.0] * n_all)             # (store, group) -> units by week
    fam_sold = defaultdict(lambda: [0.0] * n_all)         # (store, family root)
    fam_recv = defaultdict(lambda: [0.0] * n_all)
    cur.execute("""SELECT store_id, sku_id, date_trunc('week', sale_date)::date AS w, SUM(units_sold) AS u
                   FROM sales WHERE sale_date BETWEEN %s AND %s GROUP BY 1, 2, 3""", (back, end))
    for r in cur.fetchall():
        g = grp.get(r["sku_id"])
        if g:
            i = wk(r["w"])
            sold[(r["store_id"], g)][i] += float(r["u"] or 0)
            fam_sold[(r["store_id"], family_root(g))][i] += float(r["u"] or 0)
    cur.execute("""SELECT store_id, sku_id, date_trunc('week', delivery_date)::date AS w, SUM(units_delivered) AS u
                   FROM deliveries WHERE delivery_date BETWEEN %s AND %s GROUP BY 1, 2, 3""", (back, end))
    for r in cur.fetchall():
        g = grp.get(r["sku_id"])
        if g:
            fam_recv[(r["store_id"], family_root(g))][wk(r["w"])] += float(r["u"] or 0)
    instock = {}                                           # (store, family root) -> [bool per window week]
    for k in sorted(set(fam_recv) | set(fam_sold), key=str):   # fixed order: a set of (store, name) changes order with the hash seed
        rv, sl, flags = fam_recv[k], fam_sold[k], []
        for j in range(fresh_weeks, n_all):
            lo = j - fresh_weeks + 1
            got = sum(rv[lo:j + 1])
            gone = sum(sl[lo:j]) if stock_test == "before" else sum(sl[lo:j + 1])
            flags.append(got - gone >= min_fresh_units)
        instock[k] = flags
    out = {}
    for (st, g), u in sold.items():
        flags = instock.get((st, family_root(g))) or [False] * weeks
        out[(st, g)] = (sum(x for x, f in zip(u[fresh_weeks:], flags) if f), sum(flags))
    return out


def instock_pace(cur, last_sale_day, weeks=6, fresh_weeks=8, min_fresh_units=6, stock_test="before",
                 fallback=True, sliders=None):
    """{(store_id, group): {"pace", "weeks_in_stock", "units", "source"}} plus the medians used.

    last_sale_day: latest day with sales loaded; the window is the `weeks` full Mon-Sun weeks ending
    on or before it.

    A store x group with no in-stock week in the window (it is out now) is not left on a trial when
    it has history of its own (review how-to 12/15, step 2). In order:
      1. its own in-stock rate in the lift season last year (the first four full weeks of January);
      2. its last in-stock pace in the 13 weeks before the window, scaled by how the region's in-stock
         pace for that family has moved since, times the slider; used when higher than 1 or 1 is missing;
      3. the region x grade median, as a trial.
    For 1 and 2 "pace" is stated so that pace x the region's slider gives that demand; moving the
    slider still moves these stores."""
    end = last_sale_day - datetime.timedelta(days=(last_sale_day.weekday() + 1) % 7)       # a Sunday
    start = end - datetime.timedelta(days=7 * weeks - 1)                                   # a Monday
    grp = sku_groups(cur)
    now = _window(cur, grp, start, weeks, fresh_weeks, min_fresh_units, stock_test)
    cur.execute("SELECT store_id, region, volume_code FROM stores")
    sinfo = {r["store_id"]: (r["region"], r["volume_code"]) for r in cur.fetchall()}
    out, cell = {}, defaultdict(list)
    for (st, g), (units, n) in now.items():
        if n:
            out[(st, g)] = {"pace": units / n, "weeks_in_stock": n, "units": units, "source": "in-stock weeks"}
            if st in sinfo:
                cell[(sinfo[st][0], sinfo[st][1], g)].append(units / n)
    med = {k: statistics.median(v) for k, v in cell.items() if len(v) >= 5}
    stats = {"in_stock": len(out), "last_year": 0, "prior_pace": 0, "median_trial": 0, "decline": {}}
    if fallback:
        jan = datetime.date(end.year if end.month <= 6 else end.year, 1, 1)
        jan += datetime.timedelta(days=(7 - jan.weekday()) % 7)                            # first Monday of January
        if jan > start:                                                                    # season not reached yet this year
            jan = datetime.date(jan.year - 1, 1, 1)
            jan += datetime.timedelta(days=(7 - jan.weekday()) % 7)
        ly = _window(cur, grp, jan, 4, fresh_weeks, min_fresh_units, stock_test)
        p_start = start - datetime.timedelta(days=7 * 13)
        prior = _window(cur, grp, p_start, 13, fresh_weeks, min_fresh_units, stock_test)
        # how in-stock pace has moved from the prior 13 weeks to now, by region x family root
        mv = defaultdict(lambda: [0.0, 0.0])
        for k, (u, n) in now.items():
            pu, pn = prior.get(k, (0.0, 0))
            if n and pn and k[0] in sinfo:
                m = mv[(sinfo[k[0]][0], family_root(k[1]))]
                m[0] += u / n
                m[1] += pu / pn
        decline = {k: (a / b if b > 0 else 1.0) for k, (a, b) in mv.items()}
        stats["decline"] = {f"{k[0]}|{k[1]}": round(v, 3) for k, v in sorted(decline.items())}
        stats["last_year_window"] = [str(jan), str(jan + datetime.timedelta(days=27))]
        for k in sorted(set(ly) | set(prior), key=str):
            if k in out or k[0] not in sinfo:
                continue
            reg = sinfo[k[0]][0]
            x = slider(sliders, reg, k[1])
            lu, ln = ly.get(k, (0.0, 0))
            pu, pn = prior.get(k, (0.0, 0))
            d_ly = (lu / ln) if ln and lu > 0 else None
            d_pr = (pu / pn) * decline.get((reg, family_root(k[1])), 1.0) * x if pn and pu > 0 else None
            if d_ly is None and d_pr is None:
                continue
            use_ly = d_pr is None or (d_ly is not None and d_ly >= d_pr)
            d = d_ly if use_ly else d_pr
            out[k] = {"pace": d / x, "weeks_in_stock": 0, "units": 0.0, "own_history": True,
                      "source": ("own in-stock rate last January" if use_ly else "own last in-stock pace, prior 13 weeks")}
            stats["last_year" if use_ly else "prior_pace"] += 1
    for (st, g) in now:
        if (st, g) not in out and st in sinfo:
            m = med.get((sinfo[st][0], sinfo[st][1], g))
            if m is not None:
                out[(st, g)] = {"pace": m, "weeks_in_stock": 0, "units": 0.0, "source": "region x grade median (trial)"}
                stats["median_trial"] += 1
    return {"pace": out, "window": (start, end), "medians": med, "stats": stats}


def demand(pace, sliders, store_region):
    """{(store_id, group): weekly demand} = in-stock pace x slider."""
    return {(st, g): v["pace"] * slider(sliders, store_region.get(st), g) for (st, g), v in pace.items()}
