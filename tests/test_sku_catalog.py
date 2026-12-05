"""SKUs tab rules (services/sku_catalog.py). Pure, no DB.
Run: python -m pytest tests/test_sku_catalog.py -q"""
import os
import sys
from datetime import date

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
from services import sku_catalog as C  # noqa: E402

PACK = {"units_per_tray": 12, "trays_per_shelf": 4}
TODAY = date(2026, 12, 3)


# ── engine status mirrors the engine's plannable gate ────────────────────────
def test_routine_sku():
    s = C.engine_status({"sku_id": 1, "ipr_family": "12cm Standard", "approved": True}, PACK)
    assert s["code"] == "routine" and s["tone"] == "ok"


def test_family_not_approved_still_orders_with_a_warning():
    s = C.engine_status({"sku_id": 1, "ipr_family": "12cm Standard", "approved": False}, PACK)
    assert s["code"] == "routine_unapproved" and s["tone"] == "warn"


def test_excluded_sku_wins_over_everything():
    s = C.engine_status({"sku_id": 77, "ipr_family": "Holiday", "approved": True}, None,
                        excluded_skus=["77"], excluded_families=["Holiday"])
    assert s["code"] == "excluded_sku"


def test_excluded_family_is_program_only():
    s = C.engine_status({"sku_id": 5, "ipr_family": "Holiday", "approved": True}, PACK, [], ["Holiday"])
    assert s["code"] == "excluded_family" and s["tone"] == "warn"


def test_no_packing_blocks_before_unmapped():
    assert C.engine_status({"sku_id": 5, "ipr_family": None}, None)["code"] == "no_packing"
    assert C.engine_status({"sku_id": 5, "ipr_family": "9cm Standard"},
                           {"units_per_tray": 12, "trays_per_shelf": None})["code"] == "no_packing"
    assert C.engine_status({"sku_id": 5, "ipr_family": None}, PACK)["code"] == "unmapped"


# ── promo state ──────────────────────────────────────────────────────────────
def ad(**k):
    base = {"id": 1, "item": "Pothos", "ad_description": "Black Friday", "ad_type": "Ad", "ad_retail": 9.98,
            "sku_id": 100, "family": None, "start_date": date(2026, 11, 26), "end_date": date(2026, 12, 6),
            "status": "confirmed", "region_label": "All"}
    base.update(k)
    return base


def test_on_ad_now_by_sku():
    p = C.promo_state(100, "12cm", [ad()], [], TODAY)
    assert p["state"] == "on_ad" and p["ads_now"][0]["ad_retail"] == 9.98 and p["ads_now"][0]["confirmed"]
    assert C.promo_state(101, "12cm", [ad()], [], TODAY)["state"] == "none"


def test_family_ad_applies_only_when_the_ad_names_no_sku():
    fam_ad = ad(sku_id=None, family="12cm")
    assert C.promo_state(101, "12cm", [fam_ad], [], TODAY)["ads_now"][0]["by"] == "family"
    assert C.promo_state(101, "17cm", [fam_ad], [], TODAY)["state"] == "none"


def test_ad_coming_inside_eight_weeks_only():
    soon = ad(start_date=date(2027, 1, 10), end_date=date(2027, 1, 20))
    far = ad(start_date=date(2027, 3, 1), end_date=date(2027, 3, 8))
    over = ad(start_date=date(2026, 11, 1), end_date=date(2026, 11, 8))
    p = C.promo_state(100, "12cm", [far, soon, over], [], TODAY)
    assert p["state"] == "coming" and [a["start"] for a in p["ads_coming"]] == ["2027-01-10"]


def test_single_day_ad_without_end_date():
    assert C.promo_state(100, "x", [ad(start_date=TODAY, end_date=None)], [], TODAY)["state"] == "on_ad"


def test_unconfirmed_ad_is_flagged_not_hidden():
    p = C.promo_state(100, "x", [ad(status="needs_review")], [], TODAY)
    assert p["state"] == "on_ad" and p["ads_now"][0]["confirmed"] is False


def test_promotion_needs_active_flag_and_dates():
    live = {"id": 3, "name": "Valentine's", "is_active": True, "start_date": None, "end_date": None,
            "regions": ["ALL"], "sku_ids": {100}}
    assert C.promo_state(100, "x", [], [live], TODAY)["state"] == "promotion"
    assert C.promo_state(100, "x", [], [dict(live, is_active=False)], TODAY)["state"] == "none"
    assert C.promo_state(100, "x", [], [dict(live, end_date=date(2026, 11, 30))], TODAY)["state"] == "none"
    assert C.promo_state(100, "x", [], [dict(live, start_date=date(2026, 12, 20))], TODAY)["state"] == "coming"
    assert C.promo_state(200, "x", [], [live], TODAY)["state"] == "none"


def test_ad_outranks_promotion_in_the_label():
    live = {"id": 3, "name": "P", "is_active": True, "sku_ids": {100}}
    p = C.promo_state(100, "x", [ad()], [live], TODAY)
    assert p["state"] == "on_ad" and len(p["promotions"]) == 1


# ── numbers ──────────────────────────────────────────────────────────────────
def test_trend_efficiency_margin_realized():
    assert C.trend_pct(120, 100) == 20.0 and C.trend_pct(50, 100) == -50.0
    assert C.trend_pct(10, 0) is None
    assert C.shipping_efficiency(60, 100) == 0.6 and C.shipping_efficiency(5, 0) is None
    assert C.margin_pct(5, 10) == 50.0 and C.margin_pct(None, 10) is None and C.margin_pct(5, 0) is None
    assert C.realized_price(998, 100) == 9.98 and C.realized_price(0, 0) is None


def test_ranks_overall_and_in_family_with_ties():
    rows = [{"sku_id": 1, "ipr_family": "A", "u13": 50}, {"sku_id": 2, "ipr_family": "A", "u13": 90},
            {"sku_id": 3, "ipr_family": "B", "u13": 90}, {"sku_id": 4, "ipr_family": "B", "u13": 0},
            {"sku_id": 5, "ipr_family": "B", "u13": 10}]
    by = {r["sku_id"]: r for r in C.add_ranks(rows)}
    assert (by[2]["rank"], by[3]["rank"], by[1]["rank"], by[5]["rank"]) == (1, 1, 3, 4)
    assert by[4]["rank"] is None and by[4]["family_rank"] is None      # nothing sold = not ranked
    assert by[1]["rank_of"] == 4
    assert (by[2]["family_rank"], by[1]["family_rank"], by[1]["family_rank_of"]) == (1, 2, 2)
    assert (by[3]["family_rank"], by[5]["family_rank"]) == (1, 2)


# ── edits ────────────────────────────────────────────────────────────────────
CUR = {"active": True, "upc": "012345678905", "wholesale_price_whl": 4.5, "retail_price": 9.98,
       "ipr_family": "12cm Standard"}
FAMS = ["12cm Standard", "17cm Standard"]


def edit(role="manager", **k):
    body = {"active": None, "upc": None, "wholesale_price_whl": None, "retail_price": None, "ipr_family": None}
    body.update(k)
    return C.plan_edit(body, role, CUR, FAMS)


def test_only_real_changes_are_returned():
    assert edit(active=True, upc="012345678905", wholesale_price_whl=4.50) == {}
    assert edit(wholesale_price_whl=4.75) == {"wholesale_price_whl": (4.5, 4.75)}


def test_order_writer_can_change_active_and_upc_but_not_prices_or_family():
    assert edit("order_writer", active=False, upc="0 1234 5678 912") == {
        "active": (True, False), "upc": ("012345678905", "012345678912")}
    for bad in ({"wholesale_price_whl": 5}, {"retail_price": 12}, {"ipr_family": "17cm Standard"}):
        with pytest.raises(PermissionError):
            edit("order_writer", **bad)
    with pytest.raises(PermissionError):
        edit("viewer", active=False)
    assert edit("order_writer", wholesale_price_whl=4.5) == {}       # unchanged price is not a price change


def test_price_and_upc_validation():
    for bad in (0, -1, 5000):
        with pytest.raises(ValueError):
            edit(wholesale_price_whl=bad)
    with pytest.raises(ValueError):
        edit(wholesale_price_whl=9.98)                 # wholesale must stay below retail
    with pytest.raises(ValueError):
        edit(retail_price=4.0)
    with pytest.raises(ValueError):
        edit(upc="12AB")
    assert edit(wholesale_price_whl=5, retail_price=12) == {
        "wholesale_price_whl": (4.5, 5.0), "retail_price": (9.98, 12.0)}


def test_family_must_be_an_existing_one():
    assert edit(ipr_family="17cm Standard") == {"ipr_family": ("12cm Standard", "17cm Standard")}
    with pytest.raises(ValueError):
        edit(ipr_family="Made Up")
