#!/usr/bin/env python3
"""
floor_sheet_labels.py - Bartender cart labels from per-load Floor Sheets
(e.g. "Week_50_Floor_Sheets_50-S1.xlsx"). Layout as of WK50:

  ONE LABEL PER ROW OF THE "Store Index" TAB, columns:
    Load Number | Shipment Date | Store # | Drop | Cart Variant | Cart Count
  Drop is printed only - it does NOT change the order.
  Quantity to Print (col G) = the left number of Cart Count ("2 of 3" -> 2).
  Cart Variant = the Store Index "Routing workbook column" (e.g. "CC 18");
                 falls back to "Cart (tab name)" if that column is blank/missing.
  Cart Count   = "1 of X" numbered PER STORE on the load, X = carts that store gets,
                 counted in Store Index order.
  Labels keep the EXACT row order of the Store Index (files in the order given).

  Load Number   = ROUTE on the cart tabs (falls back to the file name).
  Shipment Date = SHIP DATE on the cart tabs (most common, outliers flagged).

Checks (Issues tab + console):
  * each cart tab's "# OF CARTS" vs how many Store Index rows point at it
  * Store Index rows whose tab doesn't exist, cart tabs missing from the index
  * Store Index rows marked "not a cart" (Climb-itt bundles) are skipped
  * mixed routes / ship dates in one file

Outputs (one set per run, all loads given):
  WK##_Store_Cart_Labels.csv            whole week, Bartender source
  WK##_Store_Cart_Labels.xlsx           one tab per floor sheet / load
  WK##_Store_Cart_Labels_Check.xlsx     By Load totals, By Store, Issues

Usage:
  python floor_sheet_labels.py Week_50_Floor_Sheets_50-*.xlsx --out ./labels
Requires: openpyxl
"""
import argparse
import csv
import datetime as dt
import os
import re
import sys
from collections import Counter, defaultdict

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

HDR = ["Load Number", "Shipment Date", "Store #", "Drop", "Cart Variant", "Cart Count", "Quantity to Print"]
WID = [14, 14, 10, 7, 14, 12, 16]
ARIAL = Font(name="Arial", size=10)
ARIAL_B = Font(name="Arial", size=10, bold=True)
HDR_FONT = Font(name="Arial", size=10, bold=True, color="FFFFFF")
HDR_FILL = PatternFill("solid", fgColor="1F4E78")


def to_date(v):
    if isinstance(v, dt.datetime):
        return v
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    return None


def cart_key(name):
    m = re.match(r"^CC (\d+)", name)
    return (0, int(m.group(1)), name) if m else (1, 0, name)


def drop_key(d):
    return d if isinstance(d, (int, float)) else 9999


def tab_header(ws):
    """Header block at the top of a cart tab: SHIP DATE, CART, ROUTE, # OF CARTS."""
    h = {}
    for r in ws.iter_rows(min_row=1, max_row=8, values_only=True):
        if r and isinstance(r[0], str):
            h.setdefault(r[0].strip().upper(), r[1])  # first hit wins (row 7 repeats "# of carts")
    return h if "# OF CARTS" in h else None


def read_sheet(path, issues):
    wb = load_workbook(path, data_only=True)
    m = re.search(r"(\d{2}-[A-Z]+\d+)", os.path.basename(path))
    file_load = m.group(1) if m else None

    # cart tabs
    tabs, routes, ships = {}, Counter(), Counter()
    for ws in wb.worksheets:
        h = tab_header(ws)
        if not h:
            continue
        n = h.get("# OF CARTS")
        tabs[ws.title] = int(n) if isinstance(n, (int, float)) else None
        if h.get("ROUTE"):
            routes[str(h["ROUTE"]).strip()] += 1
        if to_date(h.get("SHIP DATE")):
            ships[to_date(h["SHIP DATE"])] += 1
    load = routes.most_common(1)[0][0] if routes else file_load
    where = load or os.path.basename(path)
    if len(routes) > 1:
        issues.append((where, "", "", f"Cart tabs show more than one ROUTE: {dict(routes)} - used {load}"))
    if file_load and load and file_load != load:
        issues.append((where, "", "", f"File name says {file_load} but tabs say ROUTE {load} - used {load}"))
    ship = ships.most_common(1)[0][0] if ships else None
    if ship is None:
        issues.append((where, "", "", "No SHIP DATE on any cart tab"))
    if len(ships) > 1:
        issues.append((where, "", "", "Mixed ship dates on tabs: "
                       + ", ".join(f"{d:%m/%d} x{n}" for d, n in ships.items()) + f" - used {ship:%m/%d}"))

    # store index
    if "Store Index" not in wb.sheetnames:
        issues.append((where, "", "", "No Store Index tab - file skipped"))
        return []
    ws = wb["Store Index"]
    hdr_row, cols = None, {}
    for i, r in enumerate(ws.iter_rows(min_row=1, max_row=5, values_only=True), start=1):
        names = [str(c).strip() if c is not None else "" for c in r]
        if "Store" in names and any(n.startswith("Cart") for n in names):
            hdr_row = i
            cols = {n: j for j, n in enumerate(names)}
            break
    if hdr_row is None:
        issues.append((where, "", "", "Store Index has no Store / Cart header row - file skipped"))
        return []
    c_store = cols["Store"]
    c_drop = cols.get("Drop")
    c_cart = next(j for n, j in cols.items() if n.startswith("Cart"))
    c_route = next((j for n, j in cols.items() if n.lower().startswith("routing")), None)

    entries = []
    for r in ws.iter_rows(min_row=hdr_row + 1, values_only=True):
        store, cart = r[c_store], r[c_cart]
        if store in (None, "") or not cart:
            continue
        cart = str(cart).strip()
        if "not a cart" in cart.lower():
            issues.append((where, store, cart, "Marked 'not a cart' in Store Index - no label"))
            continue
        variant = str(r[c_route]).strip() if c_route is not None and r[c_route] not in (None, "") else None
        if variant is None:
            issues.append((where, store, cart, "No Routing workbook column value - printed tab name"))
        entries.append(dict(load=load, ship=ship, store=store,
                            drop=r[c_drop] if c_drop is not None else None, cart=cart,
                            variant=variant or cart))

    # cross-check index vs tabs (Excel caps tab names at 31 chars)
    idx = Counter(e["cart"][:31] for e in entries)
    for t, n in idx.items():
        if t not in tabs:
            issues.append((where, "", t, f"In Store Index ({n} store rows) but no cart tab with that name"))
        elif tabs[t] is None:
            issues.append((where, "", t, "Cart tab has no # OF CARTS"))
        elif tabs[t] != n:
            issues.append((where, "", t, f"Cart tab says # OF CARTS = {tabs[t]}, Store Index has {n} row(s) - "
                                         f"{n} label(s) made"))
    for t, n in tabs.items():
        if t not in idx:
            issues.append((where, "", t, f"Cart tab ({n} carts) not in Store Index - NO LABELS MADE"))
    return entries


def style(ws, hdr, data, widths):
    ws.append(hdr)
    for c in ws[1]:
        c.font, c.fill, c.alignment = HDR_FONT, HDR_FILL, Alignment(horizontal="center")
    for d in data:
        ws.append(d)
    for row in ws.iter_rows(min_row=2):
        for c in row:
            c.font = ARIAL
            if isinstance(c.value, dt.datetime):
                c.number_format = "mm/dd/yyyy"
    for i, w in enumerate(widths):
        ws.column_dimensions[chr(65 + i)].width = w
    ws.freeze_panes = "A2"
    if ws.max_row > 1:
        ws.auto_filter.ref = ws.dimensions


def main():
    ap = argparse.ArgumentParser(description="Store-level cart labels from floor sheet Store Index tabs.")
    ap.add_argument("sheets", nargs="+")
    ap.add_argument("--out", default=".")
    ap.add_argument("--week", help="file prefix, e.g. WK50 (default: from load numbers)")
    a = ap.parse_args()

    issues, entries = [], []
    for p in a.sheets:
        entries += read_sheet(p, issues)
    if not entries:
        sys.exit("No Store Index rows found.")

    # number carts per store within each load - Store Index order is kept as-is
    per = Counter((e["load"], e["store"]) for e in entries)
    seen = Counter()
    labels = []
    fmt = lambda d: d.strftime("%m/%d/%Y") if d else ""
    for e in entries:
        k = (e["load"], e["store"])
        seen[k] += 1
        e["count"] = f"{seen[k]} of {per[k]}"
        labels.append([e["load"], fmt(e["ship"]), e["store"], e["drop"], e["variant"], e["count"], seen[k]])

    week = a.week or "WK" + str(entries[0]["load"]).split("-")[0]
    os.makedirs(a.out, exist_ok=True)
    loads = list(dict.fromkeys(e["load"] for e in entries))

    p_csv = os.path.join(a.out, f"{week}_Store_Cart_Labels.csv")
    with open(p_csv, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(HDR)
        w.writerows(labels)

    wb = Workbook()
    wb.remove(wb.active)
    for l in loads:
        style(wb.create_sheet(str(l)[:31]), HDR, [x for x in labels if x[0] == l], WID)
    p_xl = os.path.join(a.out, f"{week}_Store_Cart_Labels.xlsx")
    wb.save(p_xl)

    wb = Workbook()
    ws = wb.active
    ws.title = "By Load"
    tot = []
    for l in loads:
        es = [e for e in entries if e["load"] == l]
        tot.append([l, es[0]["ship"], len({e["store"] for e in es}), len(es)])
    style(ws, ["Load Number", "Shipment Date", "Stores", "Labels"], tot, [14, 14, 10, 10])
    r = ws.max_row + 1
    ws.cell(r, 1, "TOTAL").font = ARIAL_B
    ws.cell(r, 3, f"=SUM(C2:C{r - 1})").font = ARIAL_B
    ws.cell(r, 4, f"=SUM(D2:D{r - 1})").font = ARIAL_B
    style(wb.create_sheet("By Store"), ["Load Number", "Shipment Date", "Drop", "Store #", "Cart Variant",
                                        "Cart Count", "Cart (tab name)"],
          [[e["load"], e["ship"], e["drop"], e["store"], e["variant"], e["count"], e["cart"]] for e in entries],
          [14, 14, 7, 10, 14, 12, 36])
    style(wb.create_sheet("Issues"), ["Load", "Store", "Cart", "Issue"],
          [list(i) for i in issues] or [["", "", "", "No issues found"]], [12, 10, 36, 90])
    p_ck = os.path.join(a.out, f"{week}_Store_Cart_Labels_Check.xlsx")
    wb.save(p_ck)

    print(f"{len(labels)} labels across {len(loads)} load(s)")
    for row in tot:
        print(f"  {row[0]:8} {fmt(row[1])}  {row[2]:3} stores  {row[3]:4} labels")
    if issues:
        print(f"\n{len(issues)} issue(s):")
        for i in issues:
            print("  [" + "] [".join(str(x) for x in i[:3]) + "] " + i[3])
    print("\nWrote:\n  " + "\n  ".join([p_csv, p_xl, p_ck]))


if __name__ == "__main__":
    main()
