"""Floor sheets: one workbook per route, one tab per cart build (guide section 9; replaces the
pack team's build_floor_sheets.py for engine-written runs). Pure Python + openpyxl, no DB.

Layout per tab: header block (WEEK / CUSTOMER / SHIP DATE / CART / ROUTE + the NO SUN sign
box), then each shelf TOP SHELF FIRST: column headers, item rows, subtotal. Size / UPC /
Retail are plain values (no external formulas). Product / Items come from the Aster variety
reference; an "Assorted" name is never printed (Items left blank and listed for the catalog).
Mixed rows keep their own cart count, get a colour block, and count once in the subtotal.
Master + flex runs: a tab per BASE build; base shelves are printed once with the cart count of
the whole base build, then each flex variant with its own cart count and colour block.
"""
import io
import re
import zipfile
from collections import Counter, defaultdict

FS_HEADERS = ["# of carts", "Shelf #", "Size", "Product", "Items", "Aster Code", "Qty per display",
              "Total QT", "Upgrade", "Tray", "Tags", "SKU Label", "UPC Label", "Retail",
              "Label Requirements", "Notes"]
FS_WIDTHS = [9, 7, 16, 18, 34, 11, 10, 10, 9, 13, 8, 12, 15, 9, 16, 30]
MIX_FILLS = ["FFF2CC", "DDEBF7", "E2EFDA", "FCE4D6", "EDE7F6", "FFE6EE"]
FLEX_FILLS = ["C6E0B4", "BDD7EE", "F8CBAD", "FFE699", "D9D2E9", "B4C6E7"]
GLOBE_SKU = 1015258015            # Climb-itt Globe (3 per tray, 6 pack tray)


def kit_cart_count(krows):
    """Carts of one route x kit: a whole row's KitQuantity, or the sum of one mixed slot's rows."""
    whole = [int(r["KitQuantity"] or 0) for r in krows if "Mix" not in str(r.get("Notes") or "")]
    if whole:
        return max(whole)
    first = min(krows, key=lambda r: (int(r["Layer"]), str(r.get("Notes"))))
    m = re.match(r".*Mix\s+([A-Z])", str(first.get("Notes")))
    tag = f"Mix {m.group(1)}" if m else ""
    return sum(int(r["KitQuantity"] or 0) for r in krows
               if int(r["Layer"]) == int(first["Layer"]) and tag in str(r.get("Notes")))


def _cc_num(name):
    m = re.match(r"\s*CC\s*(\d+)", str(name or ""), re.I)
    return int(m.group(1)) if m else None


def tab_order_key(kit):
    """Holiday AA..D first, then 'CC n' by n, then everything else by name."""
    k = str(kit or "")
    hol = re.match(r"\s*Holiday\s+(AA|A|B|C|D)\b", k, re.I)
    if hol:
        return (0, ["AA", "A", "B", "C", "D"].index(hol.group(1).upper()), k)
    n = _cc_num(k)
    if n is not None:
        return (1, n, k)
    return (2, 0, k)


def tray_label(sku_id, size, trays, eaches, profile=None):
    s = str(size or "").lower()
    if int(sku_id) == GLOBE_SKU:
        return "6 pack tray"
    if profile == "box8x2":
        return "2 pack tray"
    if "dish" in s:          # 8in dish gardens ride 2 per tray, the 6in promo garden 6 per tray
        return f"{int(eaches // trays)} pack tray" if trays else "2 pack tray"
    if "17cm" in s:
        return "3 pack tray"
    if "12cm" in s:
        return "6 pack tray"
    if trays:
        return f"{int(eaches // trays)} pack tray"
    return ""


def product_items(code, ref, flagged):
    """(Product, Items) from the Aster variety reference; never print an 'Assorted' name.
    ref['code_names'] (pack_package) names a code outright."""
    named = (ref.get("code_names") or {}).get(str(code or ""))
    if named:
        return named
    g, v = (ref.get("aster_parsed") or {}).get(str(code or ""), (None, None))
    if not g and not v:
        nm = (ref.get("aster_names") or {}).get(str(code or ""), "") or ""
        parts = re.sub(r"^\d+cm\s+", "", nm).split()
        g, v = (parts[0] if parts else ""), " ".join(parts[1:])
        v = re.sub(r"\s+\d+cm\b.*$", "", v)
    if "assorted" in f"{g} {v}".lower():
        flagged.add(str(code))
        return (g if (g or "").lower() != "assorted" else ""), ""
    return g or "", v or ""


def build_route_workbook(route, rows, ref, week, ship_date, flagged):
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter
    skus = ref.get("skus") or {}
    wb = openpyxl.Workbook()
    wb.remove(wb.active)
    thin = Side(style="thin", color="999999")
    box = Border(left=thin, right=thin, top=thin, bottom=thin)
    bold = Font(bold=True)
    by_kit = defaultdict(list)
    for r in rows:
        by_kit[r["KitDescription"]].append(r)
    used = set()
    for kit in sorted(by_kit, key=tab_order_key):
        krows = by_kit[kit]
        title = re.sub(r"[\[\]\*\?/\\:]", "", str(kit))[:31] or "Cart"
        base, i = title, 2
        while title in used:
            title = f"{base[:28]}~{i}"
            i += 1
        used.add(title)
        ws = wb.create_sheet(title)
        if any(r.get("Flex") for r in krows):
            _vr = defaultdict(list)
            for r in krows:
                _vr[r["Variation"]].append(r)
            n_carts = sum(kit_cart_count(rs) for rs in _vr.values())
        else:
            n_carts = kit_cart_count(krows)
        hdr = [("WEEK", week), ("CUSTOMER", "Home Depot"), ("SHIP DATE", ship_date), ("CART", kit),
               ("ROUTE", route), ("# OF CARTS", n_carts)]
        for j, (k, v) in enumerate(hdr, 1):
            ws.cell(j, 1, k).font = bold
            c = ws.cell(j, 2, v)
            if k == "SHIP DATE" and v is not None:
                c.number_format = "mm/dd/yyyy"
        ns = ws.cell(1, 5, "Include NO SUN sign")
        ns.font = Font(bold=True, color="FFFFFF")
        ns.fill = PatternFill("solid", fgColor="E75480")
        ns.alignment = Alignment(horizontal="center")
        ws.merge_cells(start_row=1, start_column=5, end_row=2, end_column=8)
        r0 = len(hdr) + 2
        if any("SOIL" in str(x.get("ItemDescription") or "").upper() for x in krows):
            ws.cell(r0 - 1, 5, "MUST INCLUDE SOIL PO").font = bold
        def write_layers(rr, lrows, fill=None):
            by_layer = defaultdict(list)
            for r in lrows:
                by_layer[int(r["Layer"])].append(r)
            for layer in sorted(by_layer, reverse=True):              # top shelf first
                for j, h in enumerate(FS_HEADERS, 1):
                    c = ws.cell(rr, j, h)
                    c.font = bold
                    c.fill = PatternFill("solid", fgColor="D9D9D9")
                    c.border = box
                rr += 1
                mix_seen, per_display, total = {}, 0, 0
                for r in sorted(by_layer[layer], key=lambda x: (str(x.get("Notes") or ""), str(x.get("AsterCode") or ""))):
                    sku = int(r["SKU"])
                    info = skus.get(sku) or {}
                    size = info.get("size_category") or ""
                    shown = info.get("floor_size") or size        # the floor's name for the product
                    eaches_, trays_ = int(r["Eaches"] or 0), int(r["Trays"] or 0)
                    tray = (f"box of {eaches_ // trays_}" if info.get("boxed") and trays_
                            else tray_label(sku, size, trays_, eaches_))
                    upc = (ref.get("upc_by_code") or {}).get(str(r.get("AsterCode") or "")) or info.get("upc")
                    prod, items = product_items(r.get("AsterCode"), ref, flagged)
                    note = r.get("Notes") or ""
                    m = re.match(r".*Mix\s+([A-Z])", str(note))
                    vals = [int(r["KitQuantity"] or 0), layer, shown, prod, items, r.get("AsterCode"),
                            int(r["Eaches"] or 0), int(r["KitQuantity"] or 0) * int(r["Eaches"] or 0),
                            r.get("Upgrade"), tray,
                            None, str(sku), upc, info.get("retail_price"), None, note or None]
                    for j, v in enumerate(vals, 1):
                        c = ws.cell(rr, j, v)
                        c.border = box
                        if m:
                            c.fill = PatternFill("solid", fgColor=MIX_FILLS[(ord(m.group(1)) - 65) % len(MIX_FILLS)])
                        elif fill:
                            c.fill = PatternFill("solid", fgColor=fill)
                    ws.cell(rr, 14).number_format = '"$"#,##0.00'
                    if m:
                        mix_seen[m.group(1)] = max(mix_seen.get(m.group(1), 0), int(r["Eaches"] or 0))
                    else:
                        per_display += int(r["Eaches"] or 0)
                    total += vals[7]
                    rr += 1
                per_display += sum(mix_seen.values())                 # each mixed slot counts once
                ws.cell(rr, 6, "Shelf total").font = bold
                ws.cell(rr, 7, per_display).font = bold
                ws.cell(rr, 8, total).font = bold
                rr += 2
            return rr

        if not any(r.get("Flex") for r in krows):
            write_layers(r0, krows)
        else:
            # MASTER + FLEX: base shelves printed once for every cart of the base build (built in
            # bulk), then each flex variant with its own cart count and colour block
            var_rows = defaultdict(list)
            for r in krows:
                var_rows[r["Variation"]].append(r)
            var_carts = {v: kit_cart_count(rs) for v, rs in var_rows.items()}
            # the same base shelf can sit at a different height on different flex variants
            # (tallest shelf at the bottom): printed once, at its most common shelf, with a note
            base_agg, base_layers = {}, defaultdict(Counter)
            for r in krows:
                if r.get("Flex"):
                    continue
                k = (str(r["SKU"]), r.get("AsterCode"), int(r["Trays"] or 0),
                     int(r["Eaches"] or 0), r.get("Notes") or "")
                base_layers[k][int(r["Layer"])] += int(r["KitQuantity"] or 0)
                if k in base_agg:
                    base_agg[k]["KitQuantity"] = int(base_agg[k]["KitQuantity"] or 0) + int(r["KitQuantity"] or 0)
                else:
                    base_agg[k] = dict(r)
            for k, r in base_agg.items():
                lay = base_layers[k]
                r["Layer"] = max(lay, key=lambda x: (lay[x], -x))
                if len(lay) > 1:
                    where = ", ".join(f"shelf {x} on {n}" for x, n in sorted(lay.items()))
                    r["Notes"] = f"{r.get('Notes') + ' — ' if r.get('Notes') else ''}position varies: {where}"
            ws.cell(r0, 1, f"BASE SHELVES — build for all {n_carts} carts").font = bold
            rr = write_layers(r0 + 1, list(base_agg.values()))
            for i, v in enumerate(sorted(var_rows), 1):
                fill = FLEX_FILLS[(i - 1) % len(FLEX_FILLS)]
                c = ws.cell(rr, 1, f"FLEX VARIANT {i} — add to {var_carts[v]} cart(s)")
                c.font = bold
                c.fill = PatternFill("solid", fgColor=fill)
                rr = write_layers(rr + 1, [r for r in var_rows[v] if r.get("Flex")], fill)
        for j, w in enumerate(FS_WIDTHS, 1):
            ws.column_dimensions[get_column_letter(j)].width = w
    return wb


def day_folder(ship) -> str:
    """Folder for one ship day inside the floor sheet zip, e.g. '12-10 Thursday'."""
    try:
        return f"{ship:%m-%d %A}"
    except (TypeError, ValueError):
        return "No ship date"


def label_prefix(week, routes) -> str:
    """'WK50_W2_W3_W5' for routes 50-W2, 50-W3, 50-W5 (the name the pack team uses)."""
    return "_".join([f"WK{week}"] + [str(r).split("-", 1)[-1] for r in routes])


def build_floor_sheets(rows, ref, week, decorate=None):
    """(zip bytes, report): one folder per SHIP DAY (pack team 2026-12-09). Each holds
    'Week NN Floor Sheets <route>.xlsx' for the routes shipping that day and, per region, the cart
    label files made by Tyler's script (services/floor_sheet_labels.py) from those workbooks.
    decorate(route, workbook) may add sheets before the file is saved."""
    from services.v2_exports import print_setup
    by_route = defaultdict(list)
    for r in rows:
        by_route[r["Route"]].append(r)
    flagged, files, labels, days = set(), [], [], defaultdict(list)
    for route in sorted(by_route, key=str):
        if route in (None, "UNROUTED"):
            continue
        rs = by_route[route]
        ship = next((r["ShipDate"] for r in rs if r.get("ShipDate")), None)
        wb = build_route_workbook(route, rs, ref, week, ship, flagged)
        if decorate:
            decorate(route, wb)
        print_setup(wb)
        b = io.BytesIO()
        wb.save(b)
        days[ship].append((route, f"Week {week} Floor Sheets {route}.xlsx", b.getvalue()))
    try:
        from services.label_outputs import label_files
    except ImportError:
        label_files = None
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for ship in sorted(days, key=lambda d: (d is None, str(d))):
            folder = day_folder(ship)
            regions = defaultdict(list)
            for route, name, data in days[ship]:
                z.writestr(f"{folder}/{name}", data)
                files.append(f"{folder}/{name}")
                m = re.search(r"[A-Za-z]+", str(route).split("-", 1)[-1])
                regions[m.group(0) if m else ""].append((route, name, data))
            for reg in sorted(regions):
                if not label_files:
                    break
                made = label_files([(n, d) for _r, n, d in regions[reg]],
                                   label_prefix(week, [r for r, _n, _d in regions[reg]]))
                for fn, data in made.items():
                    z.writestr(f"{folder}/Labels/{fn}", data)
                    labels.append(f"{folder}/Labels/{fn}")
    return buf.getvalue(), {"files": files, "routes": len(files), "label_files": labels,
                            "ship_days": len(days),
                            "unrouted_rows": sum(1 for r in rows if r["Route"] in (None, "UNROUTED")),
                            "assorted_codes_for_catalog": sorted(flagged)}
