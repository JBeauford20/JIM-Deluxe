"""Slider demand and the 12/16 review settings. Pure, no DB.
Run: python -m pytest tests/test_slider_review.py -q"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
from services import settings_catalog as C  # noqa: E402
from workers import demand_ledger as DL  # noqa: E402
from workers import slider_estimate as SE  # noqa: E402


def test_unset_slider_is_the_measured_default():
    key = next(iter(DL.DEFAULT_SLIDERS))
    region, group = key.split("|")
    assert DL.slider({}, region, group) == DL.DEFAULT_SLIDERS[key]
    assert DL.slider(None, "Nowhere", "9cm") == 1.0


def test_hand_set_slider_stays_in_range():
    region, group = "Northern", "9cm"
    top = max(DL.SLIDER_MAX_BY.get(group, DL.SLIDER_MAX), DL.DEFAULT_SLIDERS.get(f"{region}|{group}", 1.0))
    assert DL.slider({f"{region}|{group}": 99}, region, group) == top
    assert DL.slider({f"{region}|{group}": 0.01}, region, group) == DL.SLIDER_MIN
    assert DL.slider({f"{region}|{group}": 1.5}, region, group) == 1.5


def test_demand_is_pace_times_slider():
    pace = {(1, "9cm"): {"pace": 10.0}, (2, "9cm"): {"pace": 4.0}}
    d = DL.demand(pace, {"Northern|9cm": 2.0, "Southern|9cm": 0.5}, {1: "Northern", 2: "Southern"})
    assert d == {(1, "9cm"): 20.0, (2, "9cm"): 2.0}


def test_family_root():
    assert DL.family_root("12cm Canopy") == "12cm" and DL.family_root("H2O") == "H2O"


def test_estimate_rounds_soil_to_nearest_tray_and_h2o_down():
    base = {"skus": {1: {"upt": 10}, 2: {"upt": 10}}}
    p = {"items": {"9cm": [(1, 1.0, None)], "H2O": [(2, 1.0, None)]}}
    assert SE._trays(p, {"9cm": 15, "H2O": 19}, base) == {1: 2, 2: 1}
    assert SE._trays(p, {"9cm": 14, "H2O": 9}, base) == {1: 1}


@pytest.mark.parametrize("key,value", [
    ("family_ceiling_weeks_by_grade", {"D": 16}),
    ("family_ceiling_cart_weeks_plus", 3),
    ("max_carts_by_grade", {"D": 1}),
    ("freshness_never_expires_families", ["Terrarium"]),
    ("fill_to_cart_extension", False),
    ("h2o_terrarium_strict_limit", True),
    ("h2o_terrarium_window_weeks_by_family", {"H2O": 10, "Terrarium": 12}),
    ("report_freight_from_floor_rates", True),
    ("due_trigger", "need"),
])
def test_review_settings_validate(key, value):
    C.validate(key, value)


@pytest.mark.parametrize("key", ["family_ceiling_weeks_by_grade", "max_carts_by_grade", "freshness_never_expires_families",
                                 "h2o_terrarium_window_weeks_by_family"])
def test_review_settings_default_to_blank(key):
    assert not C.BY_KEY[key]["default"]


def test_review_switches_default_to_todays_behaviour():
    assert C.BY_KEY["fill_to_cart_extension"]["default"] is True
    assert C.BY_KEY["h2o_terrarium_strict_limit"]["default"] is False
    assert C.BY_KEY["due_trigger"]["default"] == "cadence"
    assert C.BY_KEY["family_ceiling_cart_weeks_plus"]["default"] == 0


def test_due_trigger_rejects_unknown_value():
    with pytest.raises(Exception):
        C.validate("due_trigger", "sometimes")
