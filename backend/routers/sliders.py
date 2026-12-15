"""Lift sliders: read the sliders, estimate what they would ship, and (through the Policies endpoint)
save them. Leadership design 2026-12-15: demand per week = in-stock pace x the slider for the region
and product group.

GET  /api/ipr/sliders            sliders, defaults, limits, change history, estimate base status
POST /api/ipr/sliders/estimate   fast estimate for a set of slider values (nothing is saved)

Saving is PUT /api/ipr/settings/lift_sliders with a reason: manager / admin only, and every change is
written to the change log (who, when, old, new, why).
"""
import json
import os
import sys
import threading
import traceback

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from db import get_db, cursor
from routers.auth import get_current_user

sys.path.insert(0, str(os.path.join(os.path.dirname(__file__), '..', 'workers')))
import demand_ledger as DL          # noqa: E402
import slider_estimate as SE        # noqa: E402

router = APIRouter()

_lock = threading.Lock()
_state = {"base": None, "building": False, "error": None}
REGIONS = ["Northern", "Southern", "Western"]


def _settings(cur):
    cur.execute("""SELECT key, value FROM ipr_settings
                   WHERE key IN ('lift_sliders', 'demand_mode', 'selldown_ramp')""")
    return {r["key"]: r["value"] for r in cur.fetchall()}


def _build():
    try:
        with get_db() as conn:
            cur = cursor(conn)
            base = SE.build_base(cur, selldown_ramp=_settings(cur).get("selldown_ramp") or [])
        with _lock:
            _state.update(base=base, error=None)
    except Exception as e:                                  # surfaced to the screen, never swallowed
        traceback.print_exc()
        with _lock:
            _state["error"] = str(e)[:300]
    finally:
        with _lock:
            _state["building"] = False


def _ensure(force=False):
    """Start building the estimate base when there is none (or on request). Returns the status."""
    with _lock:
        if _state["building"]:
            return "building"
        if _state["base"] is not None and not force:
            return "ready"
        _state.update(building=True, error=None)
    threading.Thread(target=_build, daemon=True).start()
    return "building"


def _clean(sliders):
    out = {}
    for k, v in (sliders or {}).items():
        if v is None or v == "":
            continue
        try:
            reg, grp = str(k).split("|", 1)
            out[f"{reg}|{grp}"] = float(v)
        except (TypeError, ValueError):
            raise HTTPException(422, f"Slider {k!r} needs a number.")
    return out


@router.get("")
@router.get("/")
def get_sliders(refresh: bool = False, user=Depends(get_current_user)):
    status = _ensure(force=refresh)
    with get_db() as conn:
        cur = cursor(conn)
        s = _settings(cur)
        cur.execute("""SELECT action, user_email, created_at FROM change_log
                       WHERE entity = 'ipr_setting' AND entity_id = 'lift_sliders'
                       ORDER BY created_at DESC LIMIT 40""")
        hist = []
        for r in cur.fetchall():
            try:
                a = json.loads(r["action"])
            except Exception:
                a = {}
            old, new = a.get("old") or {}, a.get("new") or {}
            moves = [{"slider": k, "old": old.get(k), "new": new.get(k)}
                     for k in sorted(set(old) | set(new)) if old.get(k) != new.get(k)]
            hist.append({"by": r["user_email"], "at": r["created_at"], "reason": a.get("reason"), "moves": moves})
    saved = s.get("lift_sliders") or {}
    grid = []
    for g in SE.SLIDER_GROUPS:
        row = {"group": g, "label": SE.SLIDER_LABEL[g], "cells": {}}
        for reg in REGIONS:
            d = DL.DEFAULT_SLIDERS.get(f"{reg}|{g}", 1.0)
            hi = max(DL.SLIDER_MAX_BY.get(g, DL.SLIDER_MAX), d)
            row["cells"][reg] = {"default": d, "value": DL.slider(saved, reg, g), "hand_set": f"{reg}|{g}" in saved,
                                 "min": DL.SLIDER_MIN, "max": hi}
        grid.append(row)
    with _lock:
        b, err = _state["base"], _state["error"]
    role = (user.get("role") if isinstance(user, dict) else None) or ""
    return {"regions": REGIONS, "grid": grid, "demand_mode": s.get("demand_mode") or "engine",
            "can_edit": role in ("manager", "admin"), "history": hist,
            "estimate": {"status": "error" if err else status, "error": err,
                         "ship_week": b and str(b["ship_week"]), "landing": b and str(b["landing"]),
                         "sales_through": b and str(b["anchor"]),
                         "pace_window": b and [str(x) for x in b["window"]],
                         "sources": b and b["sources"], "built_at": b and b["built_at"]}}


class EstimateReq(BaseModel):
    sliders: dict = {}
    one_cart_limit: bool = True
    north_south_exempt: bool = False


@router.post("/estimate")
def post_estimate(body: EstimateReq, user=Depends(get_current_user)):
    status = _ensure()
    with _lock:
        b, err = _state["base"], _state["error"]
    if b is None:
        if err:
            raise HTTPException(500, f"The estimate could not be prepared: {err}")
        return {"status": status}
    share = None
    if not body.one_cart_limit:
        share = {}
    elif body.north_south_exempt:
        share = {"Western": 0.15}
    out = SE.estimate(b, _clean(body.sliders), one_cart_share=share)
    out["status"] = "ready"
    return out
