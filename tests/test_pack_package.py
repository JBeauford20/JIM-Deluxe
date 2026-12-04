"""Unit tests for backend/services/pack_package.py (store-named builds; pure, no DB).
Run: python -m pytest tests/test_pack_package.py -q"""
import io
import os
import sys
import zipfile
from collections import Counter

import openpyxl

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))
sys.path.insert(0, os.path.dirname(__file__))
from services import pack_package as PP, v2_exports as X  # noqa: E402
from test_v2_exports import _master_model, _ref  # noqa: E402


def _ref_units():
    ref = _ref()
    for a in ref["avail"].values():
        a["units_available"] = 1000
        a["shipping_origin"] = "TPC"
    return ref


def _plants(m):
    c = Counter()
    for s in m["shelves"]:
        c[(s["cart_id"], int(s["shelf_position"]), int(s["sku_id"]))] += int(s["unit_count"])
    return c


def test_applies_only_to_routed_master_runs():
    assert PP.applies(_master_model())
    assert not PP.applies(_master_model(with_master=False))
    unrouted = _master_model()
    unrouted["loads"], unrouted["assignments"] = [], []
    assert not PP.applies(unrouted)
    wb, rep, layout = PP.ops_pack_plan(unrouted, _ref_units())
    assert layout == "plain" and "Store Index" not in wb.sheetnames


def test_every_build_in_a_load_gets_a_store_named_cart():
    m, ref = _master_model(), _ref_units()
    before = _plants(m)
    pkg = PP.prepare(m, ref)
    assert _plants(m) == before                          # the saved order is not touched
    assert _plants(pkg["model"]) == before               # content per shelf unchanged
    names = set(pkg["names"].values())
    # carts a (903) and c (111) are the same build; b (903) differs on its flex shelf
    assert names == {"CC 1 (Stores 111, 903)", "CC 1 (Store 903)"}
    assert all(r["Flex"] is False for r in pkg["rows"])
    assert sum(r["Total Used"] for r in pkg["rows"]) == sum(before.values())
    notes = {(r["KitDescription"], r["Layer"]): r["Notes"] for r in pkg["rows"]}
    assert notes[("CC 1 (Store 903)", 1)].startswith("Store-specific shelf")
    assert notes[("CC 1 (Store 903)", 2)].startswith("Base shelf")


def test_pack_plan_tabs_and_floor_sheets():
    m, ref = _master_model(), _ref_units()
    wb, rep, layout = PP.ops_pack_plan(m, ref)
    assert layout == "store_builds"
    assert wb.sheetnames == ["Store Index", "Base Shelf Standards", "Totals Used", "Routing Report",
                             "Deductions", "Sheet", "Cart Layouts", "Checks"]
    idx = [[c.value for c in r] for r in wb["Store Index"].iter_rows(min_row=2)]
    assert sorted((r[0], r[2], r[5], r[6]) for r in idx) == [
        ("49-N1", 111, "CC 1 (Stores 111, 903)", "CC 1"), ("49-N1", 903, "CC 1 (Store 903)", "CC 1"),
        ("49-N1", 903, "CC 1 (Stores 111, 903)", "CC 1")]
    assert rep["total_used"] == sum(s["unit_count"] for s in m["shelves"])
    data, frep, layout = PP.ops_floor_sheets(m, ref, 49)
    z = zipfile.ZipFile(io.BytesIO(data))
    assert z.namelist() == ["Week 49 Floor Sheets 49-N1.xlsx"]
    wbf = openpyxl.load_workbook(io.BytesIO(z.read(z.namelist()[0])))
    assert wbf.sheetnames[:2] == ["Store Index", "Base Shelf Standards"]
    assert set(wbf.sheetnames[2:]) == {"CC 1 (Store 903)", "CC 1 (Stores 111, 903)"}
    assert 2 in [c.value for c in wbf["CC 1 (Stores 111, 903)"]["B"]]      # "# OF CARTS" = 2
    assert not any("FLEX VARIANT" in str(c.value) for ws in wbf for row in ws.iter_rows() for c in row)


def test_paperwork_tray_size_and_floor_names():
    m, ref = _master_model(), _ref_units()
    ref["skus"][PP.MICHELLE_SKU] = {"sku_id": PP.MICHELLE_SKU, "description": "PW Anthurium Michelle 12cm",
                                    "family": "12cm", "ipr_family": "12cm Standard", "program": "12cm"}
    ref["avail"]["L9"] = {"plant_id": "1009999", "code_level": "1M", "hard_good_type": "grower_pot",
                          "sku_id": PP.MICHELLE_SKU, "units_available": 500, "shipping_origin": "TPC"}
    m["shelves"].append({"cart_id": "a", "shelf_position": 2, "sku_id": PP.MICHELLE_SKU, "profile_id": "box17",
                         "kit_type": None, "tray_count": 2, "unit_count": 12, "availability_line_id": "L9"})
    wb, rep, _ = PP.ops_pack_plan(m, ref)
    assert "Michelle 3 per tray" in wb.sheetnames
    row = [r for r in PP.prepare(m, ref)["rows"] if r["SKU"] == str(PP.MICHELLE_SKU)][0]
    assert row["Eaches"] == 6 and row["ItemDescription"] == "12cm Michelle (3 per tray)"
    assert m["shelves"][-1]["unit_count"] == 12           # the order itself is unchanged
    assert "pack_item" not in ref["skus"][PP.MICHELLE_SKU]


def test_dish_garden_tray_label_follows_the_tray():
    from services import floor_sheets as FS
    assert FS.tray_label(1014045331, "Dish Garden", 4, 24) == "6 pack tray"      # 6in promo garden
    assert FS.tray_label(1014503463, "Dish Garden", 3, 6) == "2 pack tray"       # 8in
    assert FS.tray_label(1014503463, "Dish Garden", 0, 0) == "2 pack tray"
    assert FS.product_items("3001179", {"code_names": PP.CODE_NAMES}, set()) == ("Dish Garden", "6 Inch Kit")
