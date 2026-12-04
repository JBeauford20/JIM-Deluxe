"""
Export router — generates Aster ERP import files and Cart Config Excel exports.
"""
import io, csv, math
from collections import defaultdict
from fastapi import APIRouter, HTTPException, Depends
from fastapi.responses import StreamingResponse
from db import get_db, cursor
from routers.auth import require_role, get_current_user

router = APIRouter()

@router.get("/runs/{run_id}/aster-import")
def export_aster(
    run_id: str,
    user=Depends(require_role("manager", "admin"))
):
    """
    Export approved orders for a run as Aster ERP import CSV.
    Columns: StoreNumber, AsterCode, Quantity
    Only approved orders; only lines with approved_qty set.
    """
    with get_db() as conn:
        cur = cursor(conn)

        # Confirm run exists and has approved orders
        cur.execute("""
            SELECT rr.shipping_week, COUNT(o.id) AS approved_count
            FROM recommendation_runs rr
            JOIN orders o ON o.run_id = rr.id AND o.status = 'approved'
            WHERE rr.id = %s
            GROUP BY rr.shipping_week
        """, (run_id,))
        run = cur.fetchone()
        if not run:
            raise HTTPException(404, "No approved orders found for this run")

        # Pull one row per order line — DISTINCT ON (store_id, order_line_id) ensures
        # each allocation appears exactly once in the CSV so Quantity sums correctly.
        # Preference: 3M kitted codes over 1M, then lowest aster_code for determinism.
        # aster_code will be NULL when no mapping exists — surfaced as a warning, never
        # written as an HD SKU number.
        cur.execute("""
            SELECT DISTINCT ON (o.store_id, ol.id)
                o.store_id                                                      AS store_number,
                apm.aster_code,
                ol.sku_id,
                COALESCE(ol.approved_qty, ol.draft_qty, ol.recommended_qty)    AS quantity,
                ol.kit_type,
                k.description                                                   AS sku_description,
                apm.aster_name,
                apm.code_level
            FROM order_lines ol
            JOIN orders o ON o.id = ol.order_id
            JOIN skus k ON k.sku_id = ol.sku_id
            JOIN stores s ON s.store_id = o.store_id
            LEFT JOIN aster_product_mapping apm ON (
                apm.hd_sku_id = ol.sku_id
                AND apm.active = true
                AND (
                    -- 3M match: exact hard_good_type match
                    (ol.kit_type IS NOT NULL AND apm.hard_good_type = ol.kit_type)
                    OR
                    -- 1M match: any 1M code for this SKU covers grower/jute/ceramic
                    (apm.code_level = '1M'
                     AND ol.kit_type IN ('grower_pot', 'jute_kit', 'ceramic_kit', 'mixed'))
                    OR
                    -- Fallback for null kit_type: use any 3M mapping
                    (ol.kit_type IS NULL AND apm.code_level = '3M')
                )
            )
            WHERE o.run_id = %s
              AND o.status = 'approved'
              AND COALESCE(s.store_status, 'active')
                  NOT IN ('do_not_ship', 'paused', 'inactive', 'hold')
              AND COALESCE(ol.approved_qty, ol.draft_qty, ol.recommended_qty) > 0
            ORDER BY
                o.store_id,
                ol.id,
                apm.code_level DESC NULLS LAST,   -- prefer 3M over 1M
                apm.aster_code   ASC  NULLS LAST  -- lowest code for determinism
        """, (run_id,))
        rows = cur.fetchall()

    if not rows:
        raise HTTPException(404, "No approved order lines with quantity found")

    # Split mapped vs unmapped — never write an HD SKU into the Aster column
    mapped_rows   = [r for r in rows if r["aster_code"] is not None]
    unmapped_skus = {}   # sku_id → {description, kit_type, store_count}
    for r in rows:
        if r["aster_code"] is None:
            sid = r["sku_id"]
            if sid not in unmapped_skus:
                unmapped_skus[sid] = {
                    "description": r["sku_description"],
                    "kit_type":    r["kit_type"] or "",
                    "stores":      set(),
                }
            unmapped_skus[sid]["stores"].add(r["store_number"])

    # Build CSV
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["StoreNumber", "AsterCode", "Quantity", "Description", "KitType"])
    for r in mapped_rows:
        writer.writerow([
            r["store_number"],
            r["aster_code"],
            r["quantity"],
            r["sku_description"],
            r["kit_type"] or "",
        ])

    # Append warning section for unmapped SKUs so they are visible but
    # cannot corrupt the ERP import (rows begin with # so they are skipped
    # by standard CSV parsers but are human-readable)
    if unmapped_skus:
        writer.writerow([])
        writer.writerow(["# UNMAPPED SKUS — no Aster code found, excluded from import above"])
        writer.writerow(["# Add these SKUs to aster_product_mapping to include them in future exports"])
        writer.writerow(["# HD_SKU_ID", "Description", "KitType", "StoresAffected"])
        for sku_id, info in sorted(unmapped_skus.items()):
            writer.writerow([
                f"# {sku_id}",
                info["description"],
                info["kit_type"],
                len(info["stores"]),
            ])

    week = str(run["shipping_week"]).replace("-", "")
    filename = f"TPC_IPR_AsterImport_WK{week}_{run_id[:8]}.csv"
    output.seek(0)

    return StreamingResponse(
        iter([output.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'}
    )


# ── CART CONFIG EXCEL EXPORT ──────────────────────────────────────────────────

H2O_FAMILIES = {"H2O Bowl", "H2O OPP", "H2O Venti"}
LABEL_REQ    = "Retail/SKU/UPC/PBS/Genus/Size"
COL_HEADERS  = [
    "Cart Key", "# of carts", "Shelf #", "Size",
    "Product", "Items", "Aster Code",
    "Qty per display", "Total QT",
    "Upgrade", "Tray", "Tags",
    "SKU Label", "UPC Label", "Retail",
    "Label Requirements:", "Notes:"
]

# Column widths (A=1 … Q=17)
_COL_WIDTHS = [8, 10, 8, 20, 18, 22, 12, 16, 12, 10, 14, 6, 14, 14, 8, 28, 12]
# Bold columns in data rows: E=5, F=6, G=7
_DATA_BOLD_COLS = {5, 6, 7}


# Row styling for the cart-config export. `ws.max_row` rescans every cell in the sheet, and
# it was called for each appended row — quadratic, ~2 minutes on a 700-cart run (2026-11-22).
# `ws._current_row` is the row `append` just wrote (O(1)); style objects are shared.
def _styles():
    from openpyxl.styles import Font, Alignment
    return Font(bold=True), Alignment(horizontal='center')


_STYLE_CACHE = {}


def _last_row(ws):
    if "s" not in _STYLE_CACHE:
        _STYLE_CACHE["s"] = _styles()
    r = ws._current_row
    return _STYLE_CACHE["s"], [ws.cell(row=r, column=c) for c in range(1, ws.max_column_hint + 1)]


def _style_header(ws):
    """Last appended row → all cells bold + centered."""
    (bold, center), cells = _last_row(ws)
    for cell in cells:
        cell.font      = bold
        cell.alignment = center


def _style_data(ws):
    """Last appended row → E/F/G bold+centered, rest centered."""
    (bold, center), cells = _last_row(ws)
    for i, cell in enumerate(cells, 1):
        cell.alignment = center
        if i in _DATA_BOLD_COLS:
            cell.font = bold


def _style_subtotal(ws):
    """Last appended row → only columns H(8) and I(9) bold+centered."""
    (bold, center), _cells = _last_row(ws)
    r = ws._current_row
    for i in (8, 9):
        cell = ws.cell(row=r, column=i)
        cell.font      = bold
        cell.alignment = center


def _distribute_trays(total_trays, aster_list):
    """
    Spread total_trays across (aster_code, units_available) pairs
    proportionally using the largest-remainder method so the sum
    always equals total_trays exactly.
    """
    if not aster_list or total_trays <= 0:
        return []
    # Collapse duplicate codes (sum their units) — duplicates would double-emit
    # rows below because the result dict is keyed by code.
    if len({c for c, _ in aster_list}) != len(aster_list):
        agg = {}
        for code, units in aster_list:
            agg[code] = agg.get(code, 0) + units
        aster_list = list(agg.items())
    total_units = sum(u for _, u in aster_list)
    if total_units == 0:
        # Even split that still conserves the total (old floor-only split lost trays)
        n = len(aster_list)
        base, rem = divmod(total_trays, n)
        return [(code, base + (1 if i < rem else 0))
                for i, (code, _) in enumerate(aster_list)]

    raw      = [(code, total_trays * units / total_units)
                for code, units in aster_list]
    floors   = [(code, int(r), r - int(r)) for code, r in raw]
    used     = sum(f for _, f, _ in floors)
    remainder = total_trays - used
    # Give the leftover trays to the entries with the largest fractional parts
    sorted_by_frac = sorted(range(len(floors)), key=lambda i: -floors[i][2])
    result = {code: f for code, f, _ in floors}
    for i in range(remainder):
        code = floors[sorted_by_frac[i]][0]
        result[code] += 1

    return [(code, result[code]) for code, _ in aster_list]


@router.get("/runs/{run_id}/cart-config-export")
def cart_config_export(run_id: str, user=Depends(get_current_user)):
    """
    Generate Excel cart config export in the standard TPC format:
    one block per shelf per HD SKU group, with one tray-row per Aster variety.
    H2O SKUs use a single HD-SKU-level row (no variety breakdown).
    """
    try:
        import openpyxl
    except ImportError:
        raise HTTPException(503, "openpyxl not installed")

    with get_db() as conn:
        cur = cursor(conn)

        # Run metadata
        cur.execute(
            "SELECT batch_id, shipping_week FROM recommendation_runs WHERE id = %s",
            (run_id,)
        )
        run_row = cur.fetchone()
        if not run_row:
            raise HTTPException(404, "Run not found")
        batch_id     = run_row["batch_id"]
        shipping_week = run_row["shipping_week"]

        # Variety reference: aster_code → (genus, variety)
        cur.execute(
            "SELECT aster_code, parsed_genus, parsed_variety FROM variety_parsed_reference"
        )
        variety_ref = {
            r["aster_code"]: (r["parsed_genus"] or "", r["parsed_variety"] or "")
            for r in cur.fetchall()
        }

        # Pricebook: sku_id → (upc, retail)
        cur.execute("SELECT sku_id, upc, retail_price FROM pricebook_hd")
        pricebook = {r["sku_id"]: (r["upc"], r["retail_price"]) for r in cur.fetchall()}

        # Availability pool: sku_id → [(aster_code_text, units), ...] sorted by units desc
        # plant_id is stored as text — keep as-is, convert to int for variety_ref lookup later
        cur.execute("""
            SELECT sku_id, plant_id AS aster_code, units_available
            FROM availability_lines
            WHERE batch_id = %s AND plant_id IS NOT NULL
            ORDER BY sku_id, units_available DESC
        """, (batch_id,))
        aster_pool = defaultdict(list)
        for r in cur.fetchall():
            aster_pool[r["sku_id"]].append((r["aster_code"], r["units_available"]))

        # Packing profiles
        cur.execute(
            "SELECT id, units_per_tray FROM packing_profiles WHERE active = true"
        )
        profiles_upt = {r["id"]: r["units_per_tray"] or 1 for r in cur.fetchall()}

        # Aggregate actual totals across ALL carts per config+shelf+SKU.
        # Using representative-cart × cart_count was wrong: after Jaccard
        # config consolidation many carts share a code but don't all carry
        # every SKU — the representative cart may have a SKU that only a
        # fraction of the config's carts actually received.
        cur.execute("""
            SELECT
                oc.config_code,
                cs.shelf_position,
                cs.sku_id,
                cs.profile_id,
                cs.kit_type,
                sk.family,
                sk.description,
                SUM(cs.unit_count)          AS actual_total_units,
                cc.cart_count,
                cc.cart_key,
                -- Divide by COUNT(*) = carts that actually carry this SKU,
                -- not cc.cart_count which is all carts with this config code.
                -- e.g. CC1=173 carts but only 27 have 17cm → 1134÷27=42, not 1134÷173=7
                ROUND(SUM(cs.unit_count)::numeric / NULLIF(COUNT(*), 0), 0)
                                            AS avg_unit_count
            FROM cart_shelves cs
            JOIN order_carts oc ON oc.id = cs.cart_id
            JOIN orders o       ON o.id  = oc.order_id
            JOIN skus sk        ON sk.sku_id = cs.sku_id
            JOIN (
                SELECT oc2.config_code,
                       COUNT(*)                                           AS cart_count,
                       (array_agg(oc2.cart_key ORDER BY oc2.cart_key))[1] AS cart_key
                FROM order_carts oc2
                JOIN orders o2 ON o2.id = oc2.order_id
                WHERE o2.run_id = %s
                GROUP BY oc2.config_code
            ) cc ON cc.config_code = oc.config_code
            WHERE o.run_id = %s
            GROUP BY oc.config_code, cs.shelf_position, cs.sku_id,
                     cs.profile_id, cs.kit_type, sk.family, sk.description,
                     cc.cart_count, cc.cart_key
            ORDER BY oc.config_code, cs.shelf_position DESC, cs.sku_id
        """, (run_id, run_id))
        all_shelves = cur.fetchall()

    # Index by config_code
    shelves_by_config = defaultdict(list)
    for s in all_shelves:
        shelves_by_config[s["config_code"]].append(s)

    # Unique ordered config codes
    seen_codes = list(dict.fromkeys(s["config_code"] for s in all_shelves))

    # ── Build workbook ────────────────────────────────────────────────────────
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Cart Configurations"
    ws.max_column_hint = len(COL_HEADERS)       # fixed width; avoids rescanning the sheet

    # Set column widths to match template proportions
    from openpyxl.utils import get_column_letter
    for i, w in enumerate(_COL_WIDTHS, 1):
        ws.column_dimensions[get_column_letter(i)].width = w

    for code in seen_codes:
        shelves    = shelves_by_config.get(code, [])
        if not shelves:
            continue
        cart_count = int(shelves[0]["cart_count"] or 1)
        cart_key   = shelves[0]["cart_key"] or code

        shelf_groups = defaultdict(list)
        for s in shelves:
            shelf_groups[s["shelf_position"]].append(s)

        for pos in sorted(shelf_groups.keys(), reverse=True):
            for shelf_row in shelf_groups[pos]:
                sku_id     = shelf_row["sku_id"]
                family     = shelf_row["family"] or ""
                desc       = shelf_row["description"] or ""
                profile_id = shelf_row["profile_id"] or ""
                unit_count   = int(shelf_row["avg_unit_count"] or 0)
                actual_total = int(shelf_row["actual_total_units"] or 0)

                upt      = profiles_upt.get(profile_id, 1)
                tray_lbl = f"{upt} pack tray"
                upc, retail = pricebook.get(sku_id, (None, None))

                # One header + data + subtotal block per SKU per shelf position
                ws.append(COL_HEADERS)
                _style_header(ws)

                if family in H2O_FAMILIES:
                    h2o_items = family.replace("H2O ", "")
                    ws.append([
                        code, cart_count, pos, family,
                        "H2O", h2o_items,
                        sku_id, unit_count, actual_total,
                        "", tray_lbl, "PW",
                        sku_id, upc, retail, LABEL_REQ, None
                    ])
                    _style_data(ws)
                    ws.append([None]*7 + [unit_count, actual_total] + [None]*8)
                    _style_subtotal(ws)

                else:
                    asters = aster_pool.get(sku_id, [])
                    if not asters:
                        ws.append([
                            code, cart_count, pos, family,
                            desc, desc,
                            sku_id, unit_count, actual_total,
                            "", tray_lbl, "PW",
                            sku_id, upc, retail, LABEL_REQ, None
                        ])
                        _style_data(ws)
                        ws.append([None]*7 + [unit_count, actual_total] + [None]*8)
                        _style_subtotal(ws)
                    else:
                        total_sku_avail = sum(u for _, u in asters) or 1

                        # Largest-remainder on actual_total for Total QT
                        raw_tot   = [(ac, actual_total * u / total_sku_avail) for ac, u in asters]
                        fl_tot    = [(ac, int(r), r - int(r)) for ac, r in raw_tot]
                        used_tot  = sum(f for _, f, _ in fl_tot)
                        rem_tot   = actual_total - used_tot
                        by_frac_t = sorted(range(len(fl_tot)), key=lambda i: -fl_tot[i][2])
                        qt_map    = {ac: f for ac, f, _ in fl_tot}
                        for i in range(rem_tot):
                            qt_map[fl_tot[by_frac_t[i]][0]] += 1

                        # Largest-remainder on unit_count for Qty per display
                        raw_d    = [(ac, unit_count * u / total_sku_avail) for ac, u in asters]
                        fl_d     = [(ac, int(r), r - int(r)) for ac, r in raw_d]
                        used_d   = sum(f for _, f, _ in fl_d)
                        rem_d    = unit_count - used_d
                        by_frac_d = sorted(range(len(fl_d)), key=lambda i: -fl_d[i][2])
                        disp_map  = {ac: f for ac, f, _ in fl_d}
                        for i in range(rem_d):
                            disp_map[fl_d[by_frac_d[i]][0]] += 1

                        sku_total_disp = 0
                        sku_total_qt   = 0
                        for aster_code, aster_avail in asters:
                            total_qt = qt_map.get(aster_code, 0)
                            qty      = disp_map.get(aster_code, 0)
                            if total_qt <= 0 and qty <= 0:
                                continue
                            sku_total_disp += qty
                            sku_total_qt   += total_qt
                            try:
                                aster_int = int(aster_code)
                            except (ValueError, TypeError):
                                aster_int = 0
                            genus, variety = variety_ref.get(aster_int, ("", ""))
                            if not genus and not variety:
                                genus   = family
                                variety = str(aster_code)
                            ws.append([
                                code, cart_count, pos, family,
                                genus, variety,
                                aster_code, qty, total_qt,
                                "", tray_lbl, "PW",
                                sku_id, upc, retail, LABEL_REQ, None
                            ])
                            _style_data(ws)
                        ws.append([None]*7 + [sku_total_disp, sku_total_qt] + [None]*8)
                        _style_subtotal(ws)

    # Stream xlsx
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    wk  = str(shipping_week).replace("-", "")
    fname = f"TPC_IPR_CartConfigs_WK{wk}_{run_id[:8]}.xlsx"
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'}
    )


# ══ IPR v2 RUN EXPORTS (2026-11-19) ═══════════════════════════════════════════
# The files routing and operations receive today, generated from a run:
#   stores-and-carts.xlsx -> routing team ("Week NN Stores and Carts.xlsx")
#   pack-plan.xlsx        -> operations   ("Week NN Pack Plan File.xlsx")
#   aster.csv             -> Aster ERP import (3M kit codes for 12/17cm jute/ceramic)
# Builders live in services/v2_exports.py; the routing Workbook import is
# POST /api/routing/runs/{run_id}/workbook.
from fastapi import Query
from services import v2_exports as v2x
from routers.concurrency import log_change, bump_activity


def _v2_model(cur, run_id: str):
    model = v2x.load_run(cur, run_id)
    if not model:
        raise HTTPException(404, "Run not found")
    if not model["carts"]:
        raise HTTPException(400, "Run has no carts")
    ref = v2x.load_reference(cur, model["run"]["batch_id"])
    v2x.ensure_config_names(cur, model)   # CC 1..n, persisted per run on first export
    return model, ref


def _xlsx_response(wb, fname: str, extra_headers: dict | None = None):
    headers = {"Content-Disposition": f'attachment; filename="{fname}"'}
    headers.update(extra_headers or {})
    return StreamingResponse(io.BytesIO(v2x.workbook_bytes(wb)), media_type=v2x.XLSX_MIME,
                             headers=headers)


@router.get("/runs/{run_id}/stores-and-carts.xlsx")
def export_stores_and_carts(run_id: str, mark_submitted: bool = Query(True),
                            user=Depends(require_role("order_writer", "manager", "admin"))):
    """Routing request in the routing team's own layout (Week 46/47 'Stores and Carts').
    Replaces the CSV request-export; by default marks the run 'submitted' the same way."""
    with get_db() as conn:
        cur = cursor(conn)
        model, ref = _v2_model(cur, run_id)
        wb, rep = v2x.build_stores_and_carts(model, ref)
        if mark_submitted:
            cur.execute("""
                UPDATE recommendation_runs
                SET routing_status = 'submitted', routing_submitted_at = now(),
                    pipeline_status = CASE WHEN engine_version = 'v2'
                                           THEN 'Sent to Pin Routes' ELSE pipeline_status END
                WHERE id = %s AND routing_status <> 'routed'
            """, (run_id,))
            log_change(cur, run_id, "run", run_id, "stores_and_carts_export",
                       user.get("email") if isinstance(user, dict) else None)
            bump_activity(cur, run_id)
    wk = v2x.week_number(model["run"]["shipping_week"])
    return _xlsx_response(wb, f"Week {wk} Stores and Carts.xlsx",
                          {"X-Config-Columns": str(rep["distinct_configs"])})


@router.get("/runs/{run_id}/pack-plan.xlsx")
def export_ops_pack_plan(run_id: str,
                         user=Depends(require_role("order_writer", "manager", "admin"))):
    """Operations pack plan. Once routing is imported, a master + flex run prints every
    distinct build inside a load under its own store-named cart (services/pack_package.py,
    the Week 49 layout). Before routing, carts appear under Route 'UNROUTED' in the plain layout."""
    from services import pack_package
    with get_db() as conn:
        cur = cursor(conn)
        model, ref = _v2_model(cur, run_id)
    wb, rep, layout = pack_package.ops_pack_plan(model, ref)
    wk = v2x.week_number(model["run"]["shipping_week"])
    return _xlsx_response(wb, f"Week {wk} Pack Plan File.xlsx",
                          {"X-Pack-Layout": layout,
                           "X-Unrouted-Rows": str(rep["unrouted_rows"]),
                           "X-Rows-Without-Aster": str(rep["rows_without_aster_code"])})


@router.get("/runs/{run_id}/pack-checks")
def pack_plan_checks(run_id: str, user=Depends(require_role("order_writer", "manager", "admin"))):
    """The pack team's weekly check list (guide 2026-11-25) on this run: findings worst first."""
    from services import pack_checks
    with get_db() as conn:
        cur = cursor(conn)
        model, ref = _v2_model(cur, run_id)
    rows, _lay, _n = v2x.pack_plan_rows(model, ref)
    findings = pack_checks.run_checks(model, ref, rows, kit_name_of=v2x.config_names(model))
    return {"run_id": run_id, "summary": pack_checks.summarize(findings), "findings": findings}


@router.get("/runs/{run_id}/floor-sheets.zip")
def export_floor_sheets(run_id: str, user=Depends(require_role("order_writer", "manager", "admin"))):
    """Floor sheets per routed route (one tab per cart build; store-named builds on master +
    flex runs, see services/pack_package.py). Import routing first: carts not on a load are
    left out and counted in X-Unrouted-Rows."""
    from services import pack_package
    with get_db() as conn:
        cur = cursor(conn)
        model, ref = _v2_model(cur, run_id)
    wk = v2x.week_number(model["run"]["shipping_week"])
    data, rep, _layout = pack_package.ops_floor_sheets(model, ref, wk)
    if not rep["files"]:
        raise HTTPException(400, "No routed carts yet: import the routing workbook first")
    return StreamingResponse(io.BytesIO(data), media_type="application/zip", headers={
        "Content-Disposition": f'attachment; filename="Week {wk} Floor Sheets.zip"',
        "X-Routes": str(rep["routes"]), "X-Unrouted-Rows": str(rep["unrouted_rows"]),
        "X-Assorted-Codes": ",".join(rep["assorted_codes_for_catalog"])[:500]})


@router.get("/runs/{run_id}/aster.csv")
def export_aster_v2(run_id: str, include_draft: bool = Query(False),
                    user=Depends(require_role("manager", "admin"))):
    """Aster ERP import from cart contents: one row per store x Aster code. 12/17cm 1M
    varieties are swapped to their 3M jute/ceramic kit code per the engine's kit choice.
    Approved/exported orders only unless include_draft=true."""
    with get_db() as conn:
        cur = cursor(conn)
        model, ref = _v2_model(cur, run_id)
    text, rep = v2x.build_aster_csv(model, ref, include_draft=include_draft)
    if not text:
        raise HTTPException(404, "No approved order lines with quantity found"
                                 + ("" if include_draft else " (pass include_draft=true for drafts)"))
    wk = v2x.week_number(model["run"]["shipping_week"])
    return StreamingResponse(
        iter([text]), media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="IPRv2_AsterImport_WK{wk:02d}_{run_id[:8]}.csv"',
                 "X-Aster-Gaps": str(len(rep["gaps"]))})


@router.get("/runs/{run_id}/v2-export-report")
def export_report_v2(run_id: str, user=Depends(get_current_user)):
    """What the three exports would contain: distinct cart configs, unrouted carts,
    Aster gaps (no variety line / no 3M kit code) and the realized jute/ceramic split."""
    with get_db() as conn:
        cur = cursor(conn)
        model, ref = _v2_model(cur, run_id)
    _, sc = v2x.build_stores_and_carts(model, ref)
    _, pp = v2x.build_pack_plan(model, ref)
    _, ast = v2x.build_aster_csv(model, ref, include_draft=True)
    ast["gaps"] = ast.get("gaps", [])[:100]
    return {"stores_and_carts": sc, "pack_plan": pp, "aster": ast}


@router.get("/runs/{run_id}/reconcile")
def reconcile_v2(run_id: str, user=Depends(get_current_user)):
    """Order -> carts -> pack plan -> Stores & Carts -> Aster unit reconciliation (PASS/FAIL).
    Release is refused while this FAILs. Read-only."""
    from services.export_reconcile import reconcile_run
    with get_db() as conn:
        return reconcile_run(cursor(conn), run_id)


@router.get("/runs/{run_id}/config-names")
def config_names_v2(run_id: str, user=Depends(get_current_user)):
    """The run's cart config names (CC 1..n + permanent carts) — the same names the
    Stores and Carts / Pack Plan exports print. Persists them on first call."""
    with get_db() as conn:
        cur = cursor(conn)
        model = v2x.load_run(cur, run_id)
        if not model:
            raise HTTPException(404, "Run not found")
        names = v2x.ensure_config_names(cur, model)
    per = {}
    for c in model["carts"]:
        e = per.setdefault(names[c["id"]], {"name": names[c["id"]], "cart_count": 0, "stores": set(),
                                            "engine_codes": set()})
        e["cart_count"] += 1
        e["stores"].add(c["store_id"])
        e["engine_codes"].add(c.get("config_code"))
    out = sorted(per.values(), key=lambda e: v2x._config_sort_key(e["name"]))
    return {"persisted": model["config_names_persisted"],
            "configs": [{**e, "stores": len(e["stores"]), "engine_codes": sorted(filter(None, e["engine_codes"]))}
                        for e in out],
            "carts": {cid: n for cid, n in names.items()}}
