"""Orders router — list, approve, mark reviewed."""
import uuid
from typing import List
from fastapi import APIRouter, BackgroundTasks, HTTPException, Depends
from pydantic import BaseModel
from db import get_db, cursor
from routers.auth import get_current_user, require_role
from routers.concurrency import log_change, bump_activity

router = APIRouter()


# ── Manual "from-scratch" plan (I4): a manual plan is a first-class draft run so every
# record (orders/carts/ledger/lines) is integrated with Review, Inventory Draw, exports. ──
class ManualRunRequest(BaseModel):
    batch_id: str
    shipping_week: str


class AddStoresRequest(BaseModel):
    store_ids: List[int]


@router.post("/manual-run")
def create_manual_run(req: ManualRunRequest, user=Depends(require_role("order_writer", "manager", "admin"))):
    """Create an empty draft run the user builds by hand (no engine). Attaches to the uploaded
    availability batch so inventory drawdown + exports work exactly like an engine run."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("SELECT id FROM availability_batches WHERE id = %s", (req.batch_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Availability batch not found")
        cur.execute("""
            INSERT INTO recommendation_runs
                (batch_id, shipping_week, stores_scored, stores_served, total_carts, total_units,
                 inventory_clearance, status, notes, created_by, last_activity_at)
            VALUES (%s, %s, 0, 0, 0, 0, 0, 'draft', 'manual', %s, now())
            RETURNING id
        """, (req.batch_id, req.shipping_week,
              user.get("email") if isinstance(user, dict) else None))
        run_id = cur.fetchone()["id"]
    return {"run_id": run_id, "batch_id": req.batch_id, "shipping_week": req.shipping_week, "manual": True}


@router.post("/runs/{run_id}/add-stores")
def add_stores_to_run(run_id: str, req: AddStoresRequest,
                      user=Depends(require_role("order_writer", "manager", "admin"))):
    """Add stores to a manual plan as empty orders (skips any already in the run)."""
    ids = list({int(s) for s in req.store_ids if s})
    if not ids:
        raise HTTPException(400, "No store ids provided")
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("SELECT 1 FROM recommendation_runs WHERE id = %s", (run_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Run not found")
        cur.execute("SELECT store_id FROM orders WHERE run_id = %s AND store_id = ANY(%s)", (run_id, ids))
        existing = {r["store_id"] for r in cur.fetchall()}
        cur.execute("SELECT store_id FROM stores WHERE store_id = ANY(%s) AND active = true", (ids,))
        valid = {r["store_id"] for r in cur.fetchall()}
        added = 0
        for sid in ids:
            if sid not in valid or sid in existing:
                continue
            cur.execute("""
                INSERT INTO orders (id, run_id, store_id, status, priority_score,
                                    cart_count, total_units, is_one_cart_exception, is_due)
                VALUES (%s, %s, %s, 'draft', 0, 0, 0, false, true)
            """, (str(uuid.uuid4()), run_id, sid))
            added += 1
        cur.execute("UPDATE recommendation_runs SET stores_served = (SELECT COUNT(*) FROM orders WHERE run_id = %s) WHERE id = %s", (run_id, run_id))
        log_change(cur, run_id, "run", run_id, "add_stores",
                   user.get("email") if isinstance(user, dict) else None)
    return {"added": added, "skipped_existing": len(existing),
            "not_found": [s for s in ids if s not in valid]}


@router.delete("/{order_id}")
def remove_order(order_id: str, user=Depends(require_role("order_writer", "manager", "admin"))):
    """Remove a store from a (manual) plan: drop its carts (cascades the ledger), lines, order."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("SELECT run_id FROM orders WHERE id = %s", (order_id,))
        row = cur.fetchone()
        if not row:
            raise HTTPException(404, "Order not found")
        run_id = row["run_id"]
        cur.execute("DELETE FROM cart_shelves WHERE cart_id IN (SELECT id FROM order_carts WHERE order_id = %s)", (order_id,))
        cur.execute("DELETE FROM order_carts WHERE order_id = %s", (order_id,))
        cur.execute("DELETE FROM order_lines WHERE order_id = %s", (order_id,))
        cur.execute("DELETE FROM orders WHERE id = %s", (order_id,))
        cur.execute("UPDATE recommendation_runs SET stores_served = (SELECT COUNT(*) FROM orders WHERE run_id = %s) WHERE id = %s", (run_id, run_id))
        log_change(cur, run_id, "run", run_id, "remove_store",
                   user.get("email") if isinstance(user, dict) else None)
    return {"removed": True}

@router.get("/history")
def order_history(user=Depends(get_current_user)):
    """All finalized (exported) recommendation runs, newest first."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            SELECT rr.id, rr.shipping_week, rr.stores_served, rr.total_carts,
                   rr.total_units, rr.inventory_clearance, rr.finalized_at,
                   rr.status, ab.source_filename
            FROM recommendation_runs rr
            JOIN availability_batches ab ON ab.id = rr.batch_id
            WHERE rr.status = 'exported'
            ORDER BY rr.shipping_week DESC
        """)
        return cur.fetchall()


@router.get("/runs/{run_id}")
def list_orders(run_id: str, user=Depends(get_current_user)):
    """All orders for a recommendation run with summary data."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            SELECT o.*, s.store_name, s.city, s.state, s.merchant,
                   s.dynamic_velocity_tier, s.volume_code,
                   s.dynamic_velocity_score, s.store_status,
                   o.version,
                   l.load_name,
                   (SELECT array_agg(oc.config_code ORDER BY oc.cart_number)
                    FROM order_carts oc WHERE oc.order_id = o.id) AS cart_codes,
                   it.cart_count    AS in_transit_carts,
                   it.shipping_week AS in_transit_week,
                   (it.store_id IS NOT NULL) AS is_in_transit
            FROM orders o
            JOIN stores s ON s.store_id = o.store_id
            LEFT JOIN load_assignments la ON la.order_cart_id IN (
                SELECT id FROM order_carts WHERE order_id = o.id LIMIT 1
            )
            LEFT JOIN loads l ON l.id = la.load_id
            LEFT JOIN (
                SELECT DISTINCT ON (store_id) store_id, cart_count, shipping_week
                FROM in_transit_loads
                WHERE shipping_week >= CURRENT_DATE - INTERVAL '30 days'
                ORDER BY store_id, shipping_week DESC
            ) it ON it.store_id = o.store_id
            WHERE o.run_id = %s
            ORDER BY o.priority_score DESC
        """, (run_id,))
        return cur.fetchall()

@router.get("/{order_id}")
def order_detail(order_id: str, user=Depends(get_current_user)):
    """Full order detail: lines + carts + shelves."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("SELECT * FROM orders WHERE id = %s", (order_id,))
        order = cur.fetchone()
        if not order:
            raise HTTPException(404, "Order not found")

        cur.execute("""
            SELECT ol.*, k.description, k.family, k.legacy_product_group
            FROM order_lines ol JOIN skus k ON k.sku_id = ol.sku_id
            WHERE ol.order_id = %s ORDER BY ol.draft_qty DESC
        """, (order_id,))
        lines = cur.fetchall()

        cur.execute("""
            SELECT oc.*,
                   (SELECT json_agg(shelf_row ORDER BY shelf_row->>'pos' DESC)
                    FROM (
                        SELECT json_build_object(
                            'pos',          cs.shelf_position,
                            'profile',      cs.profile_id,
                            'profile_short', pp.short_name,
                            'total_trays',  SUM(cs.tray_count),
                            'total_units',  SUM(cs.unit_count),
                            'varieties',    json_agg(json_build_object(
                                'sku_id', cs.sku_id,
                                'description', k.description,
                                'family', k.family,
                                'trays', cs.tray_count,
                                'units', cs.unit_count,
                                'kit_type', cs.kit_type,
                                'aster_code', al.plant_id,
                                'variety_name', NULLIF(TRIM(CONCAT_WS(' ', vpr.parsed_genus, vpr.parsed_variety)), ''),
                                'code_level', al.code_level
                            ) ORDER BY cs.unit_count DESC)
                        ) AS shelf_row
                        FROM cart_shelves cs
                        JOIN skus k ON k.sku_id = cs.sku_id
                        LEFT JOIN packing_profiles pp ON pp.id = cs.profile_id
                        LEFT JOIN availability_lines al ON al.id = cs.availability_line_id
                        LEFT JOIN variety_parsed_reference vpr
                               ON vpr.aster_code = CASE WHEN al.plant_id ~ '^[0-9]+$'
                                                        THEN al.plant_id::bigint END
                        WHERE cs.cart_id = oc.id
                        GROUP BY cs.shelf_position, cs.profile_id, pp.short_name
                    ) AS shelves_grouped) AS shelves
            FROM order_carts oc WHERE order_id = %s ORDER BY cart_number
        """, (order_id,))
        carts = cur.fetchall()

        return {**order, "lines": lines, "carts": carts}

@router.patch("/{order_id}/approve")
def approve_order(
    order_id: str,
    version: int,
    user=Depends(require_role("manager", "admin"))
):
    """Approve an order. Locks draft_qty → approved_qty. Version check prevents silent overwrites."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            UPDATE orders SET status = 'approved', version = version + 1
            WHERE id = %s AND version = %s AND status = 'draft'
            RETURNING id
        """, (order_id, version))
        if not cur.fetchone():
            raise HTTPException(409, "Order was modified by another user or already approved. Refresh and retry.")

        cur.execute("""
            UPDATE order_lines SET approved_qty = COALESCE(draft_qty, recommended_qty)
            WHERE order_id = %s
        """, (order_id,))

        cur.execute("""
            UPDATE allocation_reservations SET reservation_type = 'approved'
            WHERE order_id = %s AND reservation_type = 'draft'
        """, (order_id,))

        cur.execute("SELECT run_id FROM orders WHERE id = %s", (order_id,))
        _r = cur.fetchone()
        log_change(cur, _r["run_id"] if _r else None, "order", order_id, "approve",
                   user.get("email") if isinstance(user, dict) else None)
        return {"approved": True}

@router.get("/runs/{run_id}/loads")
def list_loads(run_id: str, user=Depends(get_current_user)):
    """All loads for a recommendation run with their store lists."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            SELECT l.id, l.load_number, l.load_name, l.merchant, l.region,
                   l.cart_count, l.store_count, l.capacity,
                   l.utilization_pct, l.is_flagged, l.flag_reason,
                   array_agg(DISTINCT la.store_id) AS store_ids
            FROM loads l
            JOIN load_assignments la ON la.load_id = l.id
            WHERE l.run_id = %s
            GROUP BY l.id, l.load_number, l.load_name, l.merchant, l.region,
                     l.cart_count, l.store_count, l.capacity,
                     l.utilization_pct, l.is_flagged, l.flag_reason
            ORDER BY l.load_number
        """, (run_id,))
        return cur.fetchall()


@router.get("/runs/{run_id}/summary")
def run_summary(run_id: str, user=Depends(get_current_user)):
    """Summary metrics for a recommendation run."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            SELECT stores_served, total_carts, total_units,
                   inventory_clearance, status, shipping_week
            FROM recommendation_runs WHERE id = %s
        """, (run_id,))
        return cur.fetchone()


@router.get("/runs/{run_id}/cart-configs")
def cart_configs(run_id: str, user=Depends(get_current_user)):
    """
    Unique cart configurations for a run, grouped by canonical config_code
    (CC1, CC2 … CCN, where N ≤ 25).  The engine's consolidation step assigns
    the codes so similar carts share a code even if their shelf contents differ
    slightly due to inventory depletion.
    """
    from collections import defaultdict

    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            SELECT
                oc.id            AS cart_id,
                oc.cart_key,
                oc.config_code,
                oc.total_units,
                oc.shelves_used,
                o.store_id,
                json_agg(shelf_row ORDER BY (shelf_row->>'pos')::int DESC) AS shelves
            FROM order_carts oc
            JOIN orders o ON o.id = oc.order_id
            LEFT JOIN LATERAL (
                SELECT json_build_object(
                    'pos',          cs.shelf_position,
                    'profile',      cs.profile_id,
                    'profile_short', pp.short_name,
                    'total_trays',  SUM(cs.tray_count),
                    'total_units',  SUM(cs.unit_count),
                    'varieties',    json_agg(json_build_object(
                        'sku_id', cs.sku_id,
                        'desc',   k.description,
                        'family', k.family,
                        'trays',  cs.tray_count,
                        'units',  cs.unit_count,
                        'kit',    cs.kit_type
                    ) ORDER BY cs.unit_count DESC)
                ) AS shelf_row
                FROM cart_shelves cs
                JOIN skus k ON k.sku_id = cs.sku_id
                LEFT JOIN packing_profiles pp ON pp.id = cs.profile_id
                WHERE cs.cart_id = oc.id
                GROUP BY cs.shelf_position, cs.profile_id, pp.short_name
            ) shelves_grouped ON true
            WHERE o.run_id = %s
            GROUP BY oc.id, oc.cart_key, oc.config_code,
                     oc.total_units, oc.shelves_used, o.store_id
            ORDER BY oc.config_code, oc.total_units DESC
        """, (run_id,))
        carts = cur.fetchall()

    configs = defaultdict(lambda: {
        "shelves": None, "cart_count": 0, "store_ids": set(),
        "total_units": 0, "shelves_used": 0, "sample_cart_key": ""
    })

    for cart in carts:
        code = cart["config_code"] or "CC?"
        cfg  = configs[code]
        cfg["cart_count"] += 1
        cfg["total_units"]  = int(cart["total_units"] or 0)
        cfg["shelves_used"] = int(cart["shelves_used"] or 0)
        if cfg["shelves"] is None:
            cfg["shelves"]          = cart["shelves"] or []
            cfg["sample_cart_key"]  = cart["cart_key"] or ""
        cfg["store_ids"].add(int(cart["store_id"]))

    result = []
    for code, cfg in sorted(configs.items(),
                             key=lambda x: (
                                 int(x[0][2:]) if x[0][2:].isdigit() else 99,
                             )):
        result.append({
            "config_code":     code,
            "cart_count":      cfg["cart_count"],
            "store_count":     len(cfg["store_ids"]),
            "total_units":     cfg["total_units"],
            "shelves_used":    cfg["shelves_used"],
            "sample_cart_key": cfg["sample_cart_key"],
            "shelves":         cfg["shelves"],
            "store_ids":       list(cfg["store_ids"])[:10],
        })
    return result


@router.get("/runs/{run_id}/availability/{batch_id}")
def run_availability(run_id: str, batch_id: str, user=Depends(get_current_user)):
    """
    Inventory the order editor can actually use: batch availability minus
    units already committed in draft/approved order_lines for this run.
    """
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            SELECT
                al.id               AS availability_line_id,
                al.sku_id,
                al.units_available,
                al.hard_good_type,
                al.code_level,
                al.kit_selection_required,
                k.description,
                k.family,
                k.legacy_product_group,
                al.units_available - COALESCE(
                    (SELECT SUM(ol.draft_qty)
                     FROM order_lines ol
                     JOIN orders o ON o.id = ol.order_id
                     WHERE o.run_id = %s
                       AND ol.sku_id = al.sku_id),
                    0
                ) AS remaining
            FROM availability_lines al
            JOIN skus k ON k.sku_id = al.sku_id
            WHERE al.batch_id = %s
            ORDER BY remaining DESC
        """, (run_id, batch_id))
        return cur.fetchall()


@router.post("/runs/{run_id}/finalize")
def finalize_run(run_id: str, bg: BackgroundTasks,
                 user=Depends(require_role("manager", "admin", "order_writer"))):
    """
    Approve all remaining draft orders and lock the run for archiving.
    Sets run status → exported, records finalized_at timestamp.
    """
    with get_db() as conn:
        cur = cursor(conn)
        # RECONCILIATION GATE (Jason's review point 5, Josh 2026-11-24): every unit saved for a
        # store x SKU must match the carts, the pack plan, Stores & Carts and the Aster file, and
        # every line needs an Aster code. Any mismatch blocks release until it is fixed.
        cur.execute("SELECT engine_version FROM recommendation_runs WHERE id = %s", (run_id,))
        _r = cur.fetchone()
        if _r and _r["engine_version"] == "v2":
            from services.export_reconcile import reconcile_run
            rec = reconcile_run(cur, run_id)
            if rec["status"] != "PASS":
                log_change(cur, run_id, "run", run_id,
                           f"release BLOCKED by reconciliation: {rec.get('counts')}", user.get("email"))
                raise HTTPException(409, {"message": "Release blocked: the order, carts, pack plan, "
                                                     "Stores & Carts and Aster file do not reconcile.",
                                          "reconciliation": rec})
        # Lock the run row first: a release serializes against any in-flight cart-config
        # consolidation (services/ipr_reviewer.py takes the same lock before mutating carts).
        cur.execute("SELECT status FROM recommendation_runs WHERE id = %s FOR UPDATE", (run_id,))
        if not cur.fetchone():
            raise HTTPException(404, "Run not found")
        # Approve all draft orders in one shot
        cur.execute("""
            UPDATE orders SET status = 'approved', version = version + 1
            WHERE run_id = %s AND status = 'draft'
        """, (run_id,))
        # Fill approved_qty for any order lines that don't have it yet
        cur.execute("""
            UPDATE order_lines SET approved_qty = COALESCE(draft_qty, recommended_qty)
            WHERE order_id IN (SELECT id FROM orders WHERE run_id = %s)
              AND approved_qty IS NULL
        """, (run_id,))
        # Lock the run
        cur.execute("""
            UPDATE recommendation_runs
            SET status = 'exported', finalized_at = NOW(),
                pipeline_status = CASE WHEN engine_version = 'v2' THEN 'Released' ELSE pipeline_status END
            WHERE id = %s
            RETURNING id
        """, (run_id,))
        if not cur.fetchone():
            from fastapi import HTTPException
            raise HTTPException(404, "Run not found")
        from routers.concurrency import log_change
        log_change(cur, run_id, "run", run_id, "released (finalized)", user.get("email"))
        # Release emails (routing, operations, leadership, production) go after this commits,
        # outside the request. A mail problem never undoes or fails a release.
        from services import notify
        bg.add_task(notify.on_release, run_id)
        return {"finalized": True}


@router.post("/runs/{run_id}/reopen")
def reopen_run(run_id: str, user=Depends(require_role("manager", "admin"))):
    """Reopen a finalized run so orders can be edited and re-exported. Undoing a release
    is manager-only (matching the manager-only discard of a released run) and is logged."""
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            UPDATE recommendation_runs
            SET status = 'draft', finalized_at = NULL, last_activity_at = now()
            WHERE id = %s AND status = 'exported'
            RETURNING id
        """, (run_id,))
        if not cur.fetchone():
            from fastapi import HTTPException
            raise HTTPException(404, "Run not found or not in exported status")
        from routers.concurrency import log_change
        log_change(cur, run_id, "run", run_id, "reopened (release undone)", user.get("email"))
        return {"reopened": True}


@router.patch("/{order_id}/review")
def mark_reviewed(order_id: str, user=Depends(require_role("order_writer","manager","admin"))):
    with get_db() as conn:
        cur = cursor(conn)
        cur.execute("""
            UPDATE orders SET is_reviewed = true, reviewed_at = now(), reviewed_by = %s
            WHERE id = %s RETURNING id
        """, (user["email"], order_id))
        if not cur.fetchone():
            from fastapi import HTTPException
            raise HTTPException(404, "Order not found")
        return {"reviewed": True}


@router.get("/runs/{run_id}/inventory-draw")
def inventory_draw(run_id: str, user=Depends(get_current_user)):
    """
    Per-SKU allocation status for a run.
    Returns units_available, units_allocated, units_remaining, pct_consumed,
    store_count, and the full Aster variety pool for each SKU.
    """
    with get_db() as conn:
        cur = cursor(conn)
        # Flat subqueries — avoids CTE chaining issues that caused row multiplication.
        # Three independent subqueries: avail (pivot on HD SKU), alloc, aster.
        cur.execute("""
            SELECT
                a.sku_id,
                sk.description,
                sk.family,
                sk.legacy_product_group,
                a.units_available,
                COALESCE(alloc.units_allocated, 0)                              AS units_allocated,
                a.units_available - COALESCE(alloc.units_allocated, 0)          AS units_remaining,
                CASE WHEN a.units_available > 0
                     THEN ROUND(COALESCE(alloc.units_allocated, 0)::numeric
                                / a.units_available * 100, 1)
                     ELSE 0 END                                                 AS pct_consumed,
                COALESCE(alloc.store_count, 0)                                  AS store_count,
                COALESCE(aster.codes, '[]'::json)                               AS aster_codes
            FROM (
                -- Pivot: one row per HD SKU, total units from all Aster code rows
                SELECT sku_id, SUM(units_available) AS units_available
                FROM availability_lines
                WHERE batch_id = (
                    SELECT batch_id FROM recommendation_runs WHERE id = %s
                )
                GROUP BY sku_id
            ) a
            JOIN skus sk ON sk.sku_id = a.sku_id
            LEFT JOIN (
                -- Allocated units and store count per SKU for this run
                SELECT ol.sku_id,
                       SUM(COALESCE(ol.approved_qty, ol.draft_qty, ol.recommended_qty, 0))
                           AS units_allocated,
                       COUNT(DISTINCT o.store_id) AS store_count
                FROM order_lines ol
                JOIN orders o ON o.id = ol.order_id
                WHERE o.run_id = %s
                GROUP BY ol.sku_id
            ) alloc ON alloc.sku_id = a.sku_id
            LEFT JOIN (
                -- Aster dropdown: one JSON array per HD SKU, deduplicated.
                -- Includes units_available per variety so the UI can show
                -- "Alocasia has 15 units left — Variety A: 8, Variety B: 7"
                SELECT sku_id,
                       json_agg(
                           json_build_object(
                               'aster_code',      aster_code,
                               'aster_name',      aster_name,
                               'code_level',      code_level,
                               'hard_good_type',  hard_good_type,
                               'units_available', units_available
                           ) ORDER BY code_level DESC, units_available DESC, aster_code
                       ) AS codes
                FROM (
                    SELECT DISTINCT ON (al.sku_id, al.plant_id)
                        al.sku_id,
                        al.plant_id::text                               AS aster_code,
                        COALESCE(apm.aster_name, al.plant_id::text)     AS aster_name,
                        al.code_level,
                        al.hard_good_type,
                        al.units_available
                    FROM availability_lines al
                    LEFT JOIN aster_product_mapping apm
                           ON apm.aster_code = al.plant_id::text
                          AND apm.active = true
                    WHERE al.batch_id = (
                        SELECT batch_id FROM recommendation_runs WHERE id = %s
                    )
                      AND al.plant_id IS NOT NULL
                    ORDER BY al.sku_id, al.plant_id, apm.aster_name NULLS LAST
                ) deduped
                GROUP BY sku_id
            ) aster ON aster.sku_id = a.sku_id
            ORDER BY pct_consumed DESC, a.units_available DESC
        """, (run_id, run_id, run_id))
        rows = cur.fetchall()

    # Summary totals
    total_avail = sum(r["units_available"] or 0 for r in rows)
    total_alloc = sum(r["units_allocated"] or 0 for r in rows)
    low_count   = sum(1 for r in rows if float(r["pct_consumed"] or 0) >= 90
                      and float(r["units_remaining"] or 0) > 0)
    dep_count   = sum(1 for r in rows if float(r["units_remaining"] or 0) <= 0)

    return {
        "summary": {
            "total_available":  total_avail,
            "total_allocated":  total_alloc,
            "total_remaining":  total_avail - total_alloc,
            "pct_consumed":     round(total_alloc / total_avail * 100, 1) if total_avail else 0,
            "low_count":        low_count,
            "depleted_count":   dep_count,
        },
        "skus": rows,
    }
