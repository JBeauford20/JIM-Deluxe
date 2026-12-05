"""Routing check (In Limbo): read a preliminary load plan from routing and test it against the order.

No database here, so every rule is unit-tested (tests/test_routing_check.py). The router
(routers/review.py) reads the order and hands it to these functions. Nothing here changes an
order or the routed loads: it is a check, and the fixes it lists are suggestions.

  parse_paste   rows pasted from routing's workbook (Store | Load | Drop | Carts | dates),
                tab or comma separated, with or without a header row.
  analyze       per truck: drops against the limit, carts against the truck, and for a truck
                over the limit the stops to hold and the stores that could take the carts.

A drop is one stop of the truck. Stores that share a Drop number on a load (a cross dock) are
ONE drop (Josh 2026-12-03). A row with no Drop number counts as its own drop.
"""
import csv
import io
import re

MAX_DROPS = 28            # Josh 2026-12-04: more than 28 drops on a truck needs a fix
TRUCK_CARTS = 45
MAX_ROWS = 6000
ROUTE_RE = re.compile(r"^[\w\s\-./#]{1,40}$")      # same whitelist as the routing import
GRADE_RANK = {"AA": 0, "A": 1, "B": 2, "C": 3, "D": 4}

_ALIASES = {
    "store": ("store", "store #", "store#", "storeid", "store id", "store number", "str", "str #"),
    "route": ("load", "route", "load #", "load name", "truck"),
    "drop": ("drop", "stop", "stop sequence", "drop #", "stop #"),
    "carts": ("carts", "cart count", "# carts", "sum of carts"),
    "ship": ("ship date", "shipdate", "ship"),
    "deliv": ("delivery date", "del date", "del. date", "deldate", "delivery"),
}


def _int(v):
    try:
        s = str(v).strip().replace(",", "")
        return int(float(s)) if s else None
    except (TypeError, ValueError):
        return None


def _store(v):
    """'4186', '4186.0', '#4186', '0416-KINGMAN' -> store number, else None."""
    m = re.match(r"^\s*#?\s*(\d{1,6})(?:\.0+)?(?:\s*[-– ].*)?$", str(v or ""))
    return int(m.group(1)) if m else None


def parse_paste(text: str) -> dict:
    """Entries from pasted rows. With no header row the columns are read as Store, Load, Drop."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    lines = [ln for ln in text.split("\n") if ln.strip()]
    if not lines:
        return {"entries": [], "rows_read": 0, "rows_bad": 0, "bad_examples": [], "columns": {}, "header": False}
    delim = "\t" if any("\t" in ln for ln in lines[:5]) else ("," if any("," in ln for ln in lines[:5]) else None)
    if delim:
        rows = list(csv.reader(io.StringIO("\n".join(lines)), delimiter=delim))
    else:
        rows = [ln.split() for ln in lines]
    rows = rows[:MAX_ROWS]

    head = [str(c or "").strip().lower() for c in rows[0]]
    cols = {}
    for key, names in _ALIASES.items():
        for i, h in enumerate(head):
            if h in names and key not in cols:
                cols[key] = i
    header = "store" in cols and "route" in cols
    if header:
        body = rows[1:]
    else:
        cols = {"store": 0, "route": 1, "drop": 2}
        body = rows

    def cell(r, k):
        i = cols.get(k)
        return r[i] if i is not None and i < len(r) else None

    entries, bad, examples, seen = [], 0, [], set()
    for r in body:
        st, route = _store(cell(r, "store")), str(cell(r, "route") or "").strip()
        if st is None or not route or not ROUTE_RE.match(route):
            # sub-total and blank-store rows are common in a pasted sheet: count, do not fail
            bad += 1
            if len(examples) < 5:
                examples.append(" | ".join(str(c) for c in r)[:120])
            continue
        if (st, route) in seen:
            continue
        seen.add((st, route))
        entries.append({"store_id": st, "route": route, "drop": _int(cell(r, "drop")),
                        "carts": _int(cell(r, "carts")),
                        "ship": (str(cell(r, "ship")).strip()[:20] or None) if cell(r, "ship") else None,
                        "deliv": (str(cell(r, "deliv")).strip()[:20] or None) if cell(r, "deliv") else None})
    return {"entries": entries, "rows_read": len(body), "rows_bad": bad, "bad_examples": examples,
            "columns": {k: head[i] if header else k for k, i in cols.items()}, "header": header}


def _region(route: str):
    """'50-W5' -> 'W'. Trucks that share it are the ones routing could move a stop to."""
    m = re.search(r"-\s*([A-Za-z]+)\s*\d+\s*$", route or "")
    return m.group(1).upper() if m else None


def _rank(g):
    return GRADE_RANK.get(str(g or "").upper(), 5)


def analyze(entries: list, stores: dict, max_drops: int = MAX_DROPS, truck_carts: int = TRUCK_CARTS) -> dict:
    """stores: {store_id: {"carts": n, "grade": "A", "value": wholesale $, "name": ..., "city": ..., "state": ...}}
    for every store on the order with at least one cart."""
    order_ids = set(stores)
    by_store = {}
    for e in entries:
        by_store.setdefault(e["store_id"], []).append(e)
    not_in_order = sorted(s for s in by_store if s not in order_ids)
    not_routed = sorted(order_ids - set(by_store))
    split = sorted(s for s, es in by_store.items() if s in order_ids and len(es) > 1)

    loads = {}
    for e in entries:
        if e["store_id"] not in order_ids:
            continue
        n_loads = len(by_store[e["store_id"]])
        own = stores[e["store_id"]].get("carts") or 0
        carts = e.get("carts")
        if carts is None:                      # no cart count on the row: the store's carts, shared over its loads
            carts = own if n_loads == 1 else round(own / n_loads, 1)
        L = loads.setdefault(e["route"], {"stops": {}, "ship": None, "deliv": None})
        key = ("d", e["drop"]) if e.get("drop") is not None else ("s", e["store_id"])
        L["stops"].setdefault(key, []).append({"store_id": e["store_id"], "carts": carts})
        L["ship"] = L["ship"] or e.get("ship")
        L["deliv"] = L["deliv"] or e.get("deliv")

    def info(sid, carts):
        s = stores[sid]
        return {"store_id": sid, "name": s.get("name"), "city": s.get("city"), "state": s.get("state"),
                "grade": s.get("grade"), "carts": carts, "value": round(float(s.get("value") or 0))}

    trucks = []
    for route in sorted(loads):
        L = loads[route]
        stops = L["stops"]
        carts = sum(x["carts"] for xs in stops.values() for x in xs)
        n_stores = sum(len(xs) for xs in stops.values())
        trucks.append({"load": route, "region": _region(route), "drops": len(stops), "stores": n_stores,
                       "carts": round(carts, 1), "cross_dock_groups": sum(1 for xs in stops.values() if len(xs) > 1),
                       "over_drops": max(0, len(stops) - max_drops), "over_carts": max(0, round(carts - truck_carts, 1)),
                       "carts_per_drop": round(carts / len(stops), 2) if stops else None,
                       "ship": L["ship"], "deliv": L["deliv"], "has_drop_numbers": any(k[0] == "d" for k in stops)})

    by_load = {t["load"]: t for t in trucks}
    for t in trucks:
        if not t["over_drops"]:
            continue
        stops = loads[t["load"]]["stops"]
        # Stops to hold to next week: a drop serving one store, fewest carts first, then the
        # lowest grade, then the smallest order. A cross-dock group is left alone: holding one
        # of its stores does not remove the drop.
        single = [info(xs[0]["store_id"], xs[0]["carts"]) for xs in stops.values() if len(xs) == 1]
        single.sort(key=lambda s: (s["carts"], -_rank(s["grade"]), s["value"], s["store_id"]))
        hold = single[:t["over_drops"]]
        held = {s["store_id"] for s in hold}
        freed = round(sum(s["carts"] for s in hold), 1)
        # Stores that stay on the truck and could take the freed carts: best grade, biggest order first.
        stay = [info(x["store_id"], x["carts"]) for xs in stops.values() for x in xs if x["store_id"] not in held]
        stay.sort(key=lambda s: (_rank(s["grade"]), -s["value"], s["store_id"]))
        # Or routing moves stops to a truck in the same region that has room.
        room = [{"load": o["load"], "spare_drops": max_drops - o["drops"], "spare_carts": round(truck_carts - o["carts"], 1),
                 "ship": o["ship"]}
                for o in trucks if o["load"] != t["load"] and o["region"] == t["region"]
                and o["drops"] < max_drops and o["carts"] < truck_carts]
        room.sort(key=lambda o: (-o["spare_drops"], -o["spare_carts"]))
        t["fix"] = {"hold": hold, "short_by": t["over_drops"] - len(hold), "carts_freed": freed,
                    "value_held": sum(s["value"] for s in hold), "refill": stay[:max(3, len(hold))],
                    "drops_after": t["drops"] - len(hold), "trucks_with_room": room[:4]}

    over = [t for t in trucks if t["over_drops"]]
    tot_drops = sum(t["drops"] for t in trucks)
    tot_carts = sum(t["carts"] for t in trucks)
    return {
        "max_drops": max_drops, "truck_carts": truck_carts,
        "trucks": trucks,
        "summary": {"trucks": len(trucks), "over_drops": len(over), "at_limit": sum(1 for t in trucks if t["drops"] == max_drops),
                    "over_carts": sum(1 for t in trucks if t["over_carts"]),
                    "worst_drops": max([t["drops"] for t in trucks], default=0),
                    "drops": tot_drops, "carts": round(tot_carts, 1),
                    "carts_per_drop": round(tot_carts / tot_drops, 2) if tot_drops else None,
                    "carts_per_drop_needed": round(truck_carts / max_drops, 2),
                    "stores_routed": len(set(by_store) & order_ids), "stores_on_order": len(order_ids),
                    "stores_to_hold": sum(len(t["fix"]["hold"]) for t in over),
                    "value_held": sum(t["fix"]["value_held"] for t in over),
                    "no_drop_numbers": sorted(t["load"] for t in trucks if not t["has_drop_numbers"]),
                    "ok": not over and not not_routed and not not_in_order},
        "not_routed": [info(s, stores[s].get("carts") or 0) for s in not_routed],
        "not_in_order": not_in_order,
        "split_stops": split,
    }
