"""Operations pack plan package for ROUTED master + flex runs (the Week 49 '.updated5' layout,
built by hand for Weeks 49 and 50 and moved into the engine 2026-12-03).

Why: a cart type (base build, 'CC n') is shared by many stores, but the flex shelves make most
carts unique. The floor cannot build from one tab per cart type with variants, so inside each
load every distinct build gets its own name and floor-sheet tab, named with its store(s):
'CC 1 (Store 4186)', 'CC 1 (Stores 1257, 2566, 2608)', 'CC 1 (7 carts, 1952+)'.

Steps, all on a copy of the saved order (nothing is written back; SKU / tray / unit content of
every shelf is unchanged, only WHICH Aster variety fills a tray moves):
  1. paperwork tray sizes (TRAY_UNIT_OVERRIDES)
  2. variety spread: base shelves are decided once per cart type for the week, store-specific
     shelves once per load x build, so identical shelves carry identical varieties
  3. base shelves lined up to the cart type's standard (tray-for-tray swaps inside one cart,
     between trays of the same SKU)
  4. store-specific names per load
  5. named standard base shelves ('CC 1 standard base A') for bulk building
Pure Python + openpyxl, no DB. Runs without masters or without routing use the plain
v2_exports.build_pack_plan / floor_sheets.build_floor_sheets output.
"""
import copy
import re
from collections import Counter, defaultdict

try:
    from services import v2_exports as X, floor_sheets as FS
except ImportError:                      # backend/services on sys.path (tests)
    import v2_exports as X
    import floor_sheets as FS

# SKU -> (units per tray on the order, units per tray on the paperwork). Josh 2026-12-03:
# 12cm Michelle rides a 6-pack tray at 3 per tray; the order is written at 6.
MICHELLE_SKU = 1012994247
TRAY_UNIT_OVERRIDES = {MICHELLE_SKU: (6, 3)}
KEEP_SKUS = {1015519882, MICHELLE_SKU}   # Rare 17cm (Bulbasaur) stays as built; Michelle is never substituted

# what the floor calls each product (Size column on floor sheets / ItemDescription on the plan)
FLOOR_SIZE = {1013310816: "17cm Collector", 1013310815: "12cm Collector", 1015519881: "12cm Rare Collector",
              1015519882: "17cm Rare Collector", 1012756225: "17cm Thai Con", 1012756226: "12cm Thai Con",
              1015555690: "12cm HB Collector", 1011854263: "12cm HB", 1015555691: "9cm HB",
              1012138479: "9cm Littles", 1015258015: "12cm Climb-itt Globe", 1014045331: "Dish Garden",
              MICHELLE_SKU: "12cm Michelle (3 per tray)"}
PLAN_ITEM_SKUS = {1013310816, 1013310815, 1015519881, 1015519882, 1012756225, 1012756226, 1015555690,
                  1011854263, 1015555691, 1015258015, MICHELLE_SKU}
FLOOR_SIZE_2 = {1011801253: "H2O Shenandoah", 1012138477: "H2O Elkhorn", 1012142347: "H2O Bowl",
                1012138483: "H2O Venti", 1013468845: "Small Terrarium", 1013310819: "Medium Terrarium"}
HARD_GOODS = {1015443111: "Climb-itt Support Wire", 1015443112: "Climb-itt Pole 30in",
              1015443113: "Climb-itt Support Clips", 1015443114: "Climb-itt Support Stakes",
              1015443115: "Climb-itt Pole 19in", 1015443116: "Climb-itt Plank 19in"}
DESCRIPTION = {1012138481: "PW Trial 12cm"}
# Aster code -> (Product, Items) where the variety reference has nothing printable
CODE_NAMES = {"3000610": ("Shenandoah", "Assorted"), "3000608": ("Elkhorn", "Assorted"),
              "3000568": ("H2O Bowl", "Assorted"), "3000604": ("H2O Venti", "Assorted"),
              "3000613": ("Terrarium", "Small Kit"),
              "3001179": ("Dish Garden", "6 Inch Kit"), "3001178": ("Dish Garden", "8 Inch Kit"),
              "2000255": ("Hard good", "Support Wire"), "2000250": ("Hard good", "Climbing Pole 30in"),
              "2000254": ("Hard good", "Support Clips"), "2000253": ("Hard good", "Support Stakes"),
              "2000251": ("Hard good", "Climbing Pole 19in"), "2000252": ("Hard good", "Climbing Plank 19in"),
              "1003357": ("Begonia", "Rex Etna"), "1003945": ("Begonia", "Rex Rain Dance"),
              "1003875": ("Peperomia", "Raindrop")}
UPC_BY_CODE = {"1001312": 840552206143}  # Monstera Bulbasaur 17cm carries its own UPC

STD_HEAD = ["Cart type", "Standard base shelf", "Shelves", "Identical all week", "Product", "Aster Code",
            "Variety", "Trays per shelf", "Units per shelf"]
STD_WIDTHS = (10, 26, 9, 9, 26, 11, 48, 9, 9)


def applies(model: dict) -> bool:
    """Store-named builds need a master + flex run with routing imported."""
    return bool(X.has_masters(model) and model.get("loads") and model.get("assignments"))


def _is_master(c) -> bool:
    return bool((c.get("master_code") or "").strip())


def _lk(s):
    return (int(s["shelf_position"]), int(s["sku_id"]), s.get("kit_type"))


def _usage(m):
    u = Counter()
    for s in m["shelves"]:
        if s.get("availability_line_id"):
            u[s["availability_line_id"]] += int(s["unit_count"] or 0)
    return u


def _content(m):
    d, u = Counter(), Counter()
    for s in m["shelves"]:
        k = (s["cart_id"], int(s["shelf_position"]), int(s["sku_id"]), s.get("kit_type"), s.get("profile_id"))
        d[k] += int(s["tray_count"] or 0)
        u[k] += int(s["unit_count"] or 0)
    return d, u


def _label_ref(ref: dict) -> dict:
    """Copy of ref whose SKUs carry the floor's names (read by v2_exports.item_description and
    floor_sheets); the caller's ref is left alone."""
    ref = dict(ref)
    skus = ref["skus"] = {k: dict(v) for k, v in (ref.get("skus") or {}).items()}
    for k, d in DESCRIPTION.items():
        if k in skus:
            skus[k]["description"] = d
    size = dict(FLOOR_SIZE)
    for k, s in skus.items():
        prog = (s.get("program") or "")
        if (s.get("family") or "") == "Climb-itt" and "Climb-itt" in prog and prog[:2].isdigit():
            size.setdefault(k, prog)
    for k, lab in size.items():
        if k in skus:
            skus[k]["floor_size"] = lab
            if k in PLAN_ITEM_SKUS:
                skus[k]["pack_item"] = lab
    for k, lab in {**FLOOR_SIZE_2, **HARD_GOODS}.items():
        if k in skus:
            skus[k]["floor_size"] = lab
            skus[k]["pack_item"] = lab
            if k in HARD_GOODS:
                skus[k]["boxed"] = True
    ref["code_names"] = {**CODE_NAMES, **(ref.get("code_names") or {})}
    ref["upc_by_code"] = {**UPC_BY_CODE, **(ref.get("upc_by_code") or {})}
    return ref


def _spread_varieties(m, ref, names0, route_of, sh_by_cart):
    """Re-deal Aster varieties so identical shelves get identical plants: base shelves per cart
    type for the week, other shelves per load x build. Returns (new shelves, info)."""
    avail, skus = ref["avail"], ref["skus"]
    m0_usage = _usage(m)
    lines_by_sku = defaultdict(list)
    for i, a in avail.items():
        if a.get("plant_id") and (a.get("units_available") or 0) > 0:
            lines_by_sku[int(a["sku_id"])].append(i)
    for s in m["shelves"]:      # the engine also fills a SKU from lines filed under another SKU (9cm pots -> Littles)
        if s.get("availability_line_id") and s["availability_line_id"] not in lines_by_sku[int(s["sku_id"])]:
            lines_by_sku[int(s["sku_id"])].append(s["availability_line_id"])
    pool_lines = lambda sku: lines_by_sku.get(sku, [])

    def kit_ok(i, sku, kit):
        if ((skus.get(sku) or {}).get("family") in X.KIT_FAMILIES) and kit in X.KIT_TYPES:
            return bool(ref["kit3m"].get(X._norm_name(ref["aster_names"].get(str(avail[i]["plant_id"]), "")), {}).get(kit))
        return True

    def shelf_sig(c, pos):
        d = Counter()
        for s in sh_by_cart[c["id"]]:
            if int(s["shelf_position"]) == pos:
                d[(int(s["sku_id"]), s.get("kit_type"), s.get("profile_id"))] += int(s["tray_count"] or 0) * 1000
                d[("u", int(s["sku_id"]), s.get("kit_type"))] += int(s["unit_count"] or 0)
        return tuple(sorted(d.items(), key=str))

    def gk_of(c, pos):
        if _is_master(c) and pos not in {int(x) for x in (c.get("flex_positions") or [])}:
            return ("B", names0[c["id"]], pos, shelf_sig(c, pos))
        return ("F", route_of.get(c["id"], (X.UNROUTED, None))[0], names0[c["id"]],
                X.cart_signature(c, sh_by_cart[c["id"]]))

    groups, gpos = defaultdict(list), defaultdict(set)
    gk_cache = {}
    for c in m["carts"]:
        for pos in sorted({int(s["shelf_position"]) for s in sh_by_cart[c["id"]]}):
            gk = gk_cache[(c["id"], pos)] = gk_of(c, pos)
            if c not in groups[gk]:
                groups[gk].append(c)
            gpos[gk].add(pos)

    def realloc_line(c, key):
        pos, sku, kit = key
        if (c.get("handling_tag") or "").strip() or sku in KEEP_SKUS:
            return False
        segs = [s for s in sh_by_cart[c["id"]] if _lk(s) == key]
        t = sum(int(s["tray_count"] or 0) for s in segs)
        u = sum(int(s["unit_count"] or 0) for s in segs)
        if not t or u % t or any(not s.get("availability_line_id") for s in segs):
            return False
        return len(pool_lines(sku)) >= 2

    rem = {i: max(a.get("units_available") or 0, m0_usage[i]) for i, a in avail.items()}
    todo = []
    for gk, carts in groups.items():
        c0 = carts[0]
        keys = sorted({_lk(s) for s in sh_by_cart[c0["id"]] if int(s["shelf_position"]) in gpos[gk]},
                      key=lambda k: (k[0], k[1], str(k[2])))
        for key in keys:
            if realloc_line(c0, key):
                todo.append((gk, key))
    todo_set = set(todo)
    in_todo = lambda c, s: (gk_cache[(c["id"], int(s["shelf_position"]))], _lk(s)) in todo_set
    for c in m["carts"]:
        for s in sh_by_cart[c["id"]]:
            if not in_todo(c, s) and s.get("availability_line_id"):
                rem[s["availability_line_id"]] -= int(s["unit_count"] or 0)
    new_rows = defaultdict(list)
    group_codes = defaultdict(set)
    shelf_codes = defaultdict(Counter)
    for gk, carts in groups.items():
        for s in sh_by_cart[carts[0]["id"]]:
            if int(s["shelf_position"]) in gpos[gk] and (gk, _lk(s)) not in todo_set and s.get("availability_line_id"):
                group_codes[gk].add(s["availability_line_id"])
                shelf_codes[(gk, _lk(s)[0])][s["availability_line_id"]] += 1
    soft = Counter()
    order = lambda it: (len(pool_lines(it[1][1])), it[0][0], -len(groups[it[0]]), str(it[0]), it[1][0], it[1][1], str(it[1][2]))
    for gk, key in sorted(todo, key=order):
        pos, sku, kit = key
        carts = groups[gk]
        K = len(carts)
        c0 = carts[0]
        segs = [s for s in sh_by_cart[c0["id"]] if _lk(s) == key]
        T = sum(int(s["tray_count"]) for s in segs)
        upt = sum(int(s["unit_count"]) for s in segs) // T
        prof = segs[0]["profile_id"]
        pool = pool_lines(sku)
        kok = {i: kit_ok(i, sku, kit) for i in pool}
        per_cart = [Counter() for _ in carts]
        frag = defaultdict(list)
        for _p in range(T):
            drawn = False          # True when this tray's whole-tray draws were already taken off rem
            sc = shelf_codes[(gk, pos)]
            whole = [i for i in pool if rem[i] >= K * upt]
            fresh = [i for i in whole if i not in sc]
            if fresh:
                pick = max(fresh, key=lambda i: (kok[i], i not in group_codes[gk], rem[i], i))
                assign = [(pick, list(range(K)))]
            elif whole:
                pick = max(whole, key=lambda i: (kok[i], -sc[i], rem[i], i))
                assign = [(pick, list(range(K)))]
            else:
                assign, left, drawn = [], list(range(K)), True
                for i in sorted([i for i in pool if rem[i] >= upt], key=lambda i: (i in sc, -rem[i], i)):
                    n = min(len(left), rem[i] // upt)
                    assign.append((i, left[:n]))
                    left = left[n:]
                    rem[i] -= upt * n      # drawn now, so the part-tray fills below see what is really left
                    if not left:
                        break
                for j in left:
                    need, first = upt, True
                    for i in sorted([i for i in pool if rem[i] > 0], key=lambda i: (-rem[i], i)):
                        take = min(rem[i], need)
                        frag[j].append((i, 1 if first else 0, take))
                        first = False
                        rem[i] -= take
                        need -= take
                        sc[i] += 1
                        group_codes[gk].add(i)
                        if not need:
                            break
                    if need:
                        i = max(pool, key=lambda i: (avail[i].get("shipping_origin") != "CG", avail[i].get("units_available") or 0, i))
                        frag[j].append((i, 1 if first else 0, need))
                        rem[i] -= need
                        soft[i] += need
            for i, idxs in assign:
                if not drawn:
                    rem[i] -= upt * len(idxs)
                sc[i] += 1
                group_codes[gk].add(i)
                for j in idxs:
                    per_cart[j][i] += 1
        for j, c in enumerate(carts):
            for i, t, u in frag[j]:
                new_rows[c["id"]].append({"cart_id": c["id"], "shelf_position": pos, "sku_id": sku, "profile_id": prof,
                                          "kit_type": kit, "tray_count": t, "unit_count": u, "availability_line_id": i})
            for i, t in per_cart[j].items():
                new_rows[c["id"]].append({"cart_id": c["id"], "shelf_position": pos, "sku_id": sku, "profile_id": prof,
                                          "kit_type": kit, "tray_count": t, "unit_count": t * upt,
                                          "availability_line_id": i})
    out = []
    for c in m["carts"]:
        out += [s for s in sh_by_cart[c["id"]] if not in_todo(c, s)]
        out += new_rows[c["id"]]
    return out, {"lines_respread": len(todo),
                 "part_tray_over": {str(avail[i]["plant_id"]): v for i, v in soft.items()}}


def standardise(m, ref, route_of):
    """Base shelves of one cart type get the SAME varieties (pull-team request, Week 49): only
    swaps varieties tray-for-tray inside one cart, between trays of the same SKU. Every shelf
    keeps its SKU / tray / unit / kit content and every cart keeps exactly its plants.
    Returns (model copy, slots {(type, sig, ordinal): [(cart, shelf)]}, status)."""
    m = copy.deepcopy(m)
    av = ref["avail"]
    code = lambda line: str((av.get(line) or {}).get("plant_id") or "")
    names = m["config_names"]
    segs = []
    for s in m["shelves"]:      # whole-tray segments -> single trays (re-merged at the end)
        t, u = int(s["tray_count"] or 0), int(s["unit_count"] or 0)
        if t > 1 and u % t == 0:
            segs += [dict(s, tray_count=1, unit_count=u // t) for _ in range(t)]
        else:
            segs.append(dict(s))
    by = defaultdict(list)
    for s in segs:
        by[s["cart_id"]].append(s)
    cls = lambda s: (int(s["sku_id"]), int(s["unit_count"]))          # swap class: same SKU, same tray size
    whole = lambda s: int(s["tray_count"] or 0) == 1 and s.get("availability_line_id")
    carts = [c for c in m["carts"] if _is_master(c) and c["id"] in route_of and by[c["id"]]]
    slots = defaultdict(list)
    for c in carts:
        fx = {int(x) for x in (c.get("flex_positions") or [])}
        seen = Counter()
        lay = defaultdict(list)
        for s in by[c["id"]]:
            lay[int(s["shelf_position"])].append(s)
        for p in sorted(lay):
            if p in fx:
                continue
            sig = tuple(sorted(Counter(cls(s) for s in lay[p] if whole(s)).items()))
            if not sig:
                continue
            slots[(names[c["id"]], sig, seen[sig])].append((c, p))
            seen[sig] += 1
    orig = {id(s): (int(s["shelf_position"]), s.get("availability_line_id")) for s in segs}
    remaining = {c["id"]: Counter((cls(s), s["availability_line_id"]) for s in by[c["id"]] if whole(s)) for c in carts}
    reserve = defaultdict(list)
    recipes = {}
    for key in sorted(slots, key=lambda k: (k[0], -len(slots[k]), k[2], str(k[1]))):
        members, rec = slots[key], []
        took = {c["id"]: Counter() for c, _ in members}
        for (k, n) in key[1]:
            cur = Counter(s["availability_line_id"] for c, p in members for s in by[c["id"]]
                          if int(s["shelf_position"]) == p and whole(s) and cls(s) == k)
            for _ in range(n):
                cand = Counter()
                for c, _p in members:
                    for (kk, line), have in remaining[c["id"]].items():
                        if kk == k and have - took[c["id"]][(k, line)] > 0:
                            cand[line] += 1
                # one variety per tray position where possible; a repeat only when nothing else is on the carts
                chosen = [x for kk, x in rec if kk == k]
                fresh = [l for l in cand if l not in chosen] or list(cand)
                line = max(fresh, key=lambda l: (cand[l], cur[l], -int(code(l) or 0)))
                rec.append((k, line))
                for c, _p in members:
                    if remaining[c["id"]][(k, line)] - took[c["id"]][(k, line)] > 0:
                        took[c["id"]][(k, line)] += 1
        for c, p in members:
            for kl, q in took[c["id"]].items():
                remaining[c["id"]][kl] -= q
                reserve[(c["id"], p)] += [kl] * q
        recipes[key] = rec
    # place: reserved varieties on their base shelf, everything else stays where it was when it can
    for c in carts:
        pos = [s for s in by[c["id"]] if whole(s)]
        free = Counter({k: v for k, v in remaining[c["id"]].items() if v > 0})
        todo = []
        for p in sorted({int(s["shelf_position"]) for s in pos}):
            want = Counter(reserve.get((c["id"], p), []))
            here = [s for s in pos if int(s["shelf_position"]) == p]
            for s in here:                                   # keep in place what already matches
                k = (cls(s), s["availability_line_id"])
                if want[k] > 0:
                    want[k] -= 1
                    s["_done"] = True
            for s in here:
                if s.get("_done"):
                    continue
                k = next((kk for kk in want if want[kk] > 0 and kk[0] == cls(s)), None)
                if k:
                    want[k] -= 1
                    s["availability_line_id"] = k[1]
                    s["_done"] = True
                else:
                    todo.append(s)
            if +want:
                raise ValueError(f"base shelf standard could not be placed on cart {c['id']} shelf {p}")
        for s in todo:                                       # leftovers: stay put if still unplaced
            k = (cls(s), orig[id(s)][1])
            if free[k] > 0:
                free[k] -= 1
                s["availability_line_id"] = k[1]
                s["_done"] = True
        for s in todo:
            if s.get("_done"):
                continue
            k = next(kk for kk in sorted(free, key=str) if free[kk] > 0 and kk[0] == cls(s))
            free[k] -= 1
            s["availability_line_id"] = k[1]
            s["_done"] = True
        if +free:
            raise ValueError(f"plants left over on cart {c['id']} after the base shelf standard")
        for s in pos:
            s.pop("_done", None)
    agg, out = {}, []                                        # re-merge single trays
    for s in segs:
        if int(s["tray_count"] or 0) != 1:
            out.append(s)
            continue
        k = tuple((kk, str(v)) for kk, v in sorted(s.items()) if kk not in ("tray_count", "unit_count", "id"))
        if k in agg:
            agg[k]["tray_count"] += 1
            agg[k]["unit_count"] += int(s["unit_count"])
        else:
            agg[k] = s
            out.append(s)
    m["shelves"] = out
    status = {}
    shelf_now = defaultdict(Counter)
    for s in m["shelves"]:
        t = int(s["tray_count"] or 0)
        if t and s.get("availability_line_id"):
            shelf_now[(s["cart_id"], int(s["shelf_position"]))][((int(s["sku_id"]), int(s["unit_count"]) // t),
                                                                 s["availability_line_id"])] += t
    for key, members in slots.items():
        want = Counter(recipes[key])
        for c, p in members:
            status[(c["id"], p)] = shelf_now[(c["id"], p)] == want
    return m, slots, status


def _invariants(m0, m1):
    def per(mm, f, w="unit_count"):
        c = Counter()
        for s in mm["shelves"]:
            c[f(s)] += int(s[w] or 0)
        return +c
    a = lambda s: (s["cart_id"], s.get("availability_line_id"))
    b = lambda s: (s["cart_id"], int(s["shelf_position"]), int(s["sku_id"]), s.get("kit_type"))
    if per(m0, a) != per(m1, a):
        raise ValueError("the plants on a cart changed")
    if per(m0, b) != per(m1, b) or per(m0, b, "tray_count") != per(m1, b, "tray_count"):
        raise ValueError("the SKU / kit make-up of a shelf changed")


def prepare(model: dict, ref: dict) -> dict:
    """The package's working set: transformed model copy, labelled ref, pack-plan rows, store
    index, standard base shelves. Raises ValueError if any cart's content would change."""
    m = copy.deepcopy(model)
    X.config_names(m)
    ref = _label_ref(ref)
    avail, skus = ref["avail"], ref["skus"]
    tray_changes = []
    for s in m["shelves"]:
        ov = TRAY_UNIT_OVERRIDES.get(int(s["sku_id"]))
        t = int(s["tray_count"] or 0)
        if ov and t and int(s["unit_count"] or 0) == ov[0] * t:
            tray_changes.append((s["cart_id"], int(s["sku_id"]), t, int(s["unit_count"])))
            s["unit_count"] = ov[1] * t
    m0 = copy.deepcopy(m)
    names0 = dict(X.config_names(m))
    route_of = X._routing_index(m)
    route = lambda cid: route_of.get(cid, (X.UNROUTED, None))[0]
    sh_by_cart = defaultdict(list)
    for s in m["shelves"]:
        sh_by_cart[s["cart_id"]].append(s)

    m["shelves"], info = _spread_varieties(m, ref, names0, route_of, sh_by_cart)
    if _content(m0) != _content(m):
        raise ValueError("cart content changed in the variety spread")
    m1, slots, status = standardise(m, ref, route_of)
    _invariants(m, m1)
    if _content(m0) != _content(m1):
        raise ValueError("cart content changed in the base shelf standard")
    m = m1

    # store-specific names: one per load x base x exact build (content and varieties)
    sh2 = defaultdict(list)
    for s in m["shelves"]:
        sh2[s["cart_id"]].append(s)
    ng = defaultdict(list)
    for c in m["carts"]:
        if _is_master(c):
            ng[(route(c["id"]), names0[c["id"]], X.cart_signature(c, sh2[c["id"]]),
                frozenset(Counter((int(s_["shelf_position"]), s_.get("availability_line_id"), int(s_["unit_count"]))
                                  for s_ in sh2[c["id"]]).items()))].append(c)
    newname, used = {}, Counter()
    for (rt, base, _sig, _var), cs in sorted(ng.items(), key=lambda kv: (kv[0][0], X._config_sort_key(kv[0][1]),
                                                                        min(c["store_id"] for c in kv[1]))):
        stores = sorted({int(c["store_id"]) for c in cs})
        if len(stores) == 1:
            lab = f"{base} (Store {stores[0]})"
        elif len(stores) <= 3:
            lab = f"{base} (Stores {', '.join(map(str, stores))})"
        else:
            lab = f"{base} ({len(cs)} carts, {stores[0]}+)"
        used[(rt, lab)] += 1
        if used[(rt, lab)] > 1:
            lab = f"{lab} #{used[(rt, lab)]}"
        for c in cs:
            newname[c["id"]] = lab
    m["config_names"] = {**m["config_names"], **newname}
    names = X.config_names(m)

    # every group of 2+ identical base shelves of a cart type is a named standard (A = biggest batch)
    code = lambda line: str((avail.get(line) or {}).get("plant_id") or "")
    cont = defaultdict(lambda: defaultdict(lambda: [0, 0]))
    for s in m["shelves"]:
        v = cont[(s["cart_id"], int(s["shelf_position"]))][(int(s["sku_id"]), s.get("availability_line_id"))]
        v[0] += int(s["tray_count"] or 0)
        v[1] += int(s["unit_count"] or 0)
    frz = lambda cid, p: frozenset((k, tuple(v)) for k, v in cont[(cid, p)].items())
    std = defaultdict(list)                     # (type, content) -> [(cart, shelf)]
    for key, mem in slots.items():
        for c, p in mem:
            std[(key[0], frz(c["id"], p))].append((c, p))
    std_id, n = {}, Counter()
    for k in sorted(std, key=lambda k: (X._config_sort_key(k[0]), -len(std[k]), sorted(map(str, k[1])))):
        if len(std[k]) >= 2:
            std_id[k] = f"{k[0]} standard base {chr(65 + n[k[0]]) if n[k[0]] < 26 else 'A' + chr(65 + n[k[0]] - 26)}"
            n[k[0]] += 1
    std_note = {}
    for k, mem in std.items():
        for c, p in mem:
            note = (f"SAME AS {std_id[k]} ({len(mem)} shelves this week)" if k in std_id
                    else "one-off base shelf (no other cart has this exact shelf)")
            std_note.setdefault((route(c["id"]), names[c["id"]], int(p)), set()).add(note)

    rows, layouts, notes = X.pack_plan_rows(m, ref)
    master_names = set(newname.values())
    for r in rows:
        if r["KitDescription"] in master_names:
            if r.get("Flex"):
                r["Notes"] = re.sub(r"Flex shelf", "Store-specific shelf", r.get("Notes") or "Store-specific shelf")
            else:
                r["Notes"] = "Base shelf" + (f" - {r['Notes']}" if r.get("Notes") else "")
                sb = std_note.get((r["Route"], r["KitDescription"], int(r["Layer"])))
                if sb and len(sb) == 1:
                    r["Notes"] = "Base shelf - " + next(iter(sb))
        r["Flex"] = False                       # every build has its own tab: no variant blocks
    units = sum(int(s["unit_count"] or 0) for s in m["shelves"])
    if sum(r["Total Used"] for r in rows) != units:
        raise ValueError("pack plan units do not equal the units on the carts")

    stop_of = {a["order_cart_id"]: a.get("stop_sequence") for a in m["assignments"]}
    idx_rows = defaultdict(list)
    for c in m["carts"]:
        st = ref["stores"].get(c["store_id"]) or {}
        idx_rows[route(c["id"])].append((stop_of.get(c["id"]), int(c["store_id"]), st.get("city") or "",
                                         st.get("state") or "", names[c["id"]], names0[c["id"]]))
    # cart type ascending, then drop, then store (pack team 2026-12-09: the label script prints in this order)
    idx_key = lambda r: (X._config_sort_key(r[5]), r[0] if r[0] is not None else 999, r[1], r[4])
    vname = lambda cd: " ".join(FS.product_items(cd, ref, set())).strip()

    def std_rows(rt=None):
        out = []
        for k, sid in sorted(std_id.items(), key=lambda kv: (X._config_sort_key(kv[0][0]), len(kv[1]), kv[1])):
            mem = [(c, p) for c, p in std[k] if rt is None or route(c["id"]) == rt]
            if not mem:
                continue
            for (sku, line), (tr, un) in sorted(k[1], key=lambda x: (x[0][0], code(x[0][1]))):
                sk = skus.get(sku) or {}
                out.append([k[0], sid, len(mem), len(std[k]), sk.get("floor_size") or sk.get("size_category"),
                            code(line), vname(code(line)), tr, un])
        return out

    cart_by_id = {c["id"]: c for c in m["carts"]}
    return {"model": m, "ref": ref, "rows": rows, "layouts": layouts, "notes": notes, "names": names,
            "names0": names0, "route": route, "idx_rows": {k: sorted(v, key=idx_key) for k, v in idx_rows.items()},
            "std_rows": std_rows, "cart_by_id": cart_by_id, "tray_changes": tray_changes,
            "stats": {**info, "units": units, "cart_types": len(set(names0.values())),
                      "cart_tabs": len({(route(c), nm) for c, nm in names.items()}),
                      "routes": len(idx_rows), "base_shelves": len(status),
                      "base_shelves_on_standard": sum(1 for v in status.values() if v),
                      "standards": len(std_id),
                      "codes_over_availability": sorted(
                          str(avail[i]["plant_id"]) for i, u in _usage(m).items()
                          if i in avail and u > (avail[i].get("units_available") or 0))}}


def _titled(ws, title, head, rows, widths, size=13):
    from openpyxl.styles import Font
    ws.append([title])
    ws["A1"].font = Font(bold=True, size=size)
    ws.append(head)
    for c in ws[2]:
        c.font = Font(bold=True)
    for r in rows:
        ws.append(list(r))
    for i, w in enumerate(widths):
        ws.column_dimensions[chr(65 + i)].width = w


def _cart_summary(ws, week, route, idx):
    """Floor-readable 'which carts go to which stores' from the Store Index rows (pack team
    2026-12-09): one line per cart tab in cart order, then one line per store in drop order."""
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    thin = Side(style="thin", color="666666")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    big, head = Font(size=14), Font(size=14, bold=True, color="FFFFFF")
    fill, band = PatternFill("solid", fgColor="1F4E78"), PatternFill("solid", fgColor="EEF3F8")

    def table(r0, title, heads, rows, group_col):
        ws.cell(r0, 1, title).font = Font(size=16, bold=True)
        for j, h in enumerate(heads, 1):
            c = ws.cell(r0 + 1, j, h)
            c.font, c.fill, c.border = head, fill, box
            c.alignment = Alignment(horizontal="center", vertical="center")
        prev, shade = object(), False
        for i, row in enumerate(rows, r0 + 2):
            if row[group_col] != prev:
                prev, shade = row[group_col], not shade
            for j, v in enumerate(row, 1):
                c = ws.cell(i, j, X.xl(v))
                c.font, c.border = big, box
                c.alignment = Alignment(horizontal="left" if j in (2, 5) else "center", vertical="center")
                if shade:
                    c.fill = band
            ws.row_dimensions[i].height = 22
        return r0 + 2 + len(rows)

    per_store = Counter(r[1] for r in idx)
    ws.cell(1, 1, f"Week {week} - {route} - {len(idx)} carts to {len(per_store)} stores").font = Font(size=18, bold=True)
    by_cart = sorted(idx, key=lambda r: (X._config_sort_key(r[5]), r[4], r[1]))
    nxt = table(3, "BY CART - where each cart goes", ["Cart", "Cart tab", "Store", "Drop", "City", "State"],
                [[r[5], r[4], r[1], r[0], r[2], r[3]] for r in by_cart], 0)
    by_store = sorted(idx, key=lambda r: (r[0] if r[0] is not None else 999, r[1], X._config_sort_key(r[5])))
    seen = Counter()
    rows = []
    for r in by_store:
        seen[r[1]] += 1
        rows.append([r[0], f"{seen[r[1]]} of {per_store[r[1]]}", r[1], r[5], r[2], r[3]])
    table(nxt + 2, "BY STORE - what each store gets, in drop order",
          ["Drop", "Cart count", "Store", "Cart", "City", "State"], rows, 2)
    for col, w in zip("ABCDEF", (12, 34, 12, 10, 28, 9)):
        ws.column_dimensions[col].width = w


def build_pack_plan(model: dict, ref: dict, pkg: dict | None = None):
    """(Workbook, report) — 'Week NN Pack Plan File.xlsx' with store-named builds. Tabs: Store
    Index, Base Shelf Standards, Totals Used, Routing Report, Deductions, Sheet, Cart Layouts,
    Checks (+ a tab per paperwork tray-size change)."""
    from openpyxl.styles import Font
    pkg = pkg or prepare(model, ref)
    m, pref, st = pkg["model"], pkg["ref"], pkg["stats"]
    wb, rep = X.build_pack_plan(m, pref, rows=(pkg["rows"], pkg["layouts"], pkg["notes"]))
    for row in wb["Checks"].iter_rows():
        for c in row:
            if isinstance(c.value, str) and c.value.startswith("Base cart configs"):
                for d in row:
                    if d.value in ("High", "OK"):
                        d.value = "Info"
                    elif isinstance(d.value, str) and d.value.startswith("Re-run with"):
                        d.value = None
                    elif isinstance(d.value, str) and "base builds for" in d.value:
                        d.value = f"{st['cart_tabs']} builds for {len(m['carts'])} carts"
                c.value = (f"Cart builds: {st['cart_tabs']} cart tabs across {st['routes']} routes on "
                           f"{st['cart_types']} cart types (each build has its own tab, named with the store)")
    # the 50-config limit counts cart TYPES; store-named builds are not base configs
    chk = dict(rep.get("checks") or {})
    for sev in ("High", "OK"):
        d = {k: v for k, v in (chk.get(sev) or {}).items() if not k.startswith("Base cart configs")}
        if d != (chk.get(sev) or {}):
            if sev == "High":
                rep["checks_high"] = max(0, rep.get("checks_high", 0) - 1)
            chk[sev] = d
            if not d:
                chk.pop(sev)
    rep["checks"] = chk
    _titled(wb.create_sheet("Base Shelf Standards", 0),
            "Standard base shelves by cart type - every base shelf of a type carries the same plants. Build these in bulk.",
            STD_HEAD, pkg["std_rows"](), STD_WIDTHS)
    for sku, (was, now) in TRAY_UNIT_OVERRIDES.items():
        ch = [x for x in pkg["tray_changes"] if x[1] == sku]
        if not ch:
            continue
        label = (pref["skus"].get(sku) or {}).get("floor_size") or str(sku)
        ws = wb.create_sheet("Michelle 3 per tray" if sku == MICHELLE_SKU else f"{sku} {now} per tray"[:31])
        label = re.sub(r"\s*\(\d+ per tray\)$", "", label)
        per_shelf = f", {now * 6} per shelf" if sku == MICHELLE_SKU else ""
        ws.append([f"{label} (SKU {sku}) ships {now} per tray{per_shelf}. The order was written at {was} per tray; "
                   f"this paperwork shows {now}."])
        ws["A1"].font = Font(bold=True, size=13)
        ws.append(["Route", "Store", "Cart", "Trays", "Units on the order", "Units on this pack plan"])
        cb = pkg["cart_by_id"]
        for cid, _sku, t, u in sorted(ch, key=lambda x: (pkg["route"](x[0]), int(cb[x[0]]["store_id"]))):
            ws.append([pkg["route"](cid), int(cb[cid]["store_id"]), pkg["names"][cid], t, u, now * t])
    ws = wb.create_sheet("Store Index", 0)
    ws.append(["Route", "Drop", "Store", "City", "State", "Cart (floor sheet tab)", "Routing workbook column"])
    for rt in sorted(pkg["idx_rows"]):
        for row in pkg["idx_rows"][rt]:
            ws.append([rt, *[X.xl(v) for v in row]])
    for c in ws[1]:
        c.font = Font(bold=True)
    for col, w in zip("ABCDEFG", (9, 6, 8, 24, 7, 34, 24)):
        ws.column_dimensions[col].width = w
    wb.active = 0
    return wb, {**rep, "package": st}


def build_floor_sheets(model: dict, ref: dict, week, pkg: dict | None = None):
    """(zip bytes, report): one workbook per load; Store Index and Base Shelf Standards first,
    then one tab per build."""
    pkg = pkg or prepare(model, ref)

    def front(route, wb):
        _titled(wb.create_sheet("Base Shelf Standards", 0),
                f"Week {week} - {route} - standard base shelves by cart type", STD_HEAD,
                pkg["std_rows"](route), STD_WIDTHS)
        _cart_summary(wb.create_sheet("Cart Summary", 0), week, route, pkg["idx_rows"].get(route, []))
        ix = wb.create_sheet("Store Index", 0)
        _titled(ix, f"Week {week} - {route} - which cart goes to which store",
                ["Drop", "Store", "City", "State", "Cart (tab name)", "Routing workbook column"],
                [[X.xl(v) for v in r] for r in pkg["idx_rows"].get(route, [])], (6, 8, 24, 7, 34, 24), size=14)

    data, rep = FS.build_floor_sheets(pkg["rows"], pkg["ref"], week, decorate=front)
    return data, {**rep, "package": pkg["stats"]}


# ── what the downloads call ──────────────────────────────────────────────────
_FALLBACK = (ValueError, KeyError, StopIteration, ZeroDivisionError)


def ops_pack_plan(model: dict, ref: dict):
    """(Workbook, report, layout) for 'Week NN Pack Plan File.xlsx'. layout = 'store_builds'
    for a routed master + flex run, else 'plain' (v2_exports.build_pack_plan). A run the
    store-build pass cannot handle falls back to plain and says why in report['package_error']."""
    err = None
    if applies(model):
        try:
            wb, rep = build_pack_plan(model, ref)
            return wb, rep, "store_builds"
        except _FALLBACK as e:
            err = f"{type(e).__name__}: {e}"
    wb, rep = X.build_pack_plan(model, ref)
    return wb, ({**rep, "package_error": err} if err else rep), "plain"


def ops_floor_sheets(model: dict, ref: dict, week):
    """(zip bytes, report, layout) for 'Week NN Floor Sheets.zip'; same rule as ops_pack_plan."""
    err = None
    if applies(model):
        try:
            data, rep = build_floor_sheets(model, ref, week)
            return data, rep, "store_builds"
        except _FALLBACK as e:
            err = f"{type(e).__name__}: {e}"
    rows, _lay, _n = X.pack_plan_rows(model, ref)
    data, rep = FS.build_floor_sheets(rows, ref, week)
    return data, ({**rep, "package_error": err} if err else rep), "plain"
