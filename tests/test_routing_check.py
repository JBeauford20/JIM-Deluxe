"""Routing check (In Limbo): paste parsing and the drops-per-truck rules. Pure, no database."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from services import routing_check as R  # noqa: E402


def _stores(n, carts=1, grade="C", value=2000):
    return {i: {"carts": carts, "grade": grade, "value": value, "name": f"Store {i}"} for i in range(1, n + 1)}


def test_paste_with_header_from_excel():
    p = R.parse_paste("Store\tLoad\tDrop\tShip Date\tDelivery Date\n4186\t50-W5\t1\t12/10/2026\t12/11/2026\n"
                      "0416-KINGMAN\t50-W5\t2\t12/10/2026\t\nTotal\t\t\t\t\n")
    assert p["header"] and [e["store_id"] for e in p["entries"]] == [4186, 416]
    assert p["entries"][0] == {"store_id": 4186, "route": "50-W5", "drop": 1, "carts": None,
                               "ship": "12/10/2026", "deliv": "12/11/2026"}
    assert p["rows_bad"] == 1 and p["bad_examples"]


def test_paste_without_header_is_store_load_drop():
    p = R.parse_paste("4186, 50-S3, 4\n1513.0, 50-S3, 5\n")
    assert not p["header"]
    assert [(e["store_id"], e["route"], e["drop"]) for e in p["entries"]] == [(4186, "50-S3", 4), (1513, "50-S3", 5)]


def test_paste_columns_in_any_order_and_bad_route_names_dropped():
    p = R.parse_paste("Drop\tCarts\tRoute\tStore #\n3\t2\t50-N1\t123\n1\t1\t=cmd()\t124\n")
    assert p["entries"] == [{"store_id": 123, "route": "50-N1", "drop": 3, "carts": 2, "ship": None, "deliv": None}]
    assert p["rows_bad"] == 1


def test_paste_repeated_row_counted_once_and_empty_paste():
    assert len(R.parse_paste("1 50-W1 1\n1 50-W1 1\n")["entries"]) == 1
    assert R.parse_paste("  \n")["entries"] == []


def test_truck_at_the_limit_is_not_over():
    st = _stores(28)
    a = R.analyze([{"store_id": i, "route": "50-W1", "drop": i} for i in st], st)
    t = a["trucks"][0]
    assert t["drops"] == 28 and t["over_drops"] == 0 and "fix" not in t
    assert a["summary"]["over_drops"] == 0 and a["summary"]["at_limit"] == 1 and a["summary"]["ok"]


def test_cross_dock_stores_sharing_a_drop_are_one_drop():
    st = _stores(37)
    ents = [{"store_id": i, "route": "50-N1", "drop": (i % 16) + 1} for i in st]
    t = R.analyze(ents, st)["trucks"][0]
    assert t["stores"] == 37 and t["drops"] == 16 and t["over_drops"] == 0 and t["cross_dock_groups"] > 0


def test_rows_without_drop_numbers_count_one_drop_per_store():
    st = _stores(30)
    a = R.analyze([{"store_id": i, "route": "50-S3", "drop": None} for i in st], st)
    assert a["trucks"][0]["drops"] == 30 and a["summary"]["no_drop_numbers"] == ["50-S3"]


def test_over_limit_truck_holds_weakest_one_cart_stops_and_names_refills():
    st = _stores(30)
    st[1].update(grade="AA", value=9000, carts=3)
    st[2].update(grade="A", value=7000, carts=2)
    st[29].update(grade="D", value=900)          # weakest
    st[30].update(grade="D", value=1200)
    st[28].update(grade="D", value=5000, carts=2)  # two carts: held after every one-cart stop
    a = R.analyze([{"store_id": i, "route": "50-W5", "drop": i} for i in st], st)
    t = a["trucks"][0]
    assert t["over_drops"] == 2
    f = t["fix"]
    assert [s["store_id"] for s in f["hold"]] == [29, 30]
    assert f["carts_freed"] == 2 and f["value_held"] == 2100 and f["drops_after"] == 28 and f["short_by"] == 0
    assert [s["store_id"] for s in f["refill"]][:2] == [1, 2]
    assert a["summary"]["stores_to_hold"] == 2 and not a["summary"]["ok"]


def test_cross_dock_group_is_never_proposed_as_a_hold():
    st = _stores(31)
    ents = [{"store_id": i, "route": "50-W5", "drop": i} for i in range(1, 30)]
    ents += [{"store_id": 30, "route": "50-W5", "drop": 29}, {"store_id": 31, "route": "50-W5", "drop": 30}]
    f = R.analyze(ents, st)["trucks"][0]["fix"]      # 30 drops; store 29 and 30 share drop 29
    assert not {29, 30} & {s["store_id"] for s in f["hold"]} and len(f["hold"]) == 2


def test_trucks_with_room_are_same_region_only():
    st = _stores(50)
    ents = [{"store_id": i, "route": "50-W5", "drop": i} for i in range(1, 31)]
    ents += [{"store_id": i, "route": "50-W2", "drop": i} for i in range(31, 41)]
    ents += [{"store_id": i, "route": "50-S1", "drop": i} for i in range(41, 51)]
    a = R.analyze(ents, st)
    w5 = [t for t in a["trucks"] if t["load"] == "50-W5"][0]
    assert [o["load"] for o in w5["fix"]["trucks_with_room"]] == ["50-W2"]
    assert w5["fix"]["trucks_with_room"][0]["spare_drops"] == 18


def test_stores_missing_from_either_side_and_split_stops_and_cart_overload():
    st = _stores(3, carts=20)
    ents = [{"store_id": 1, "route": "50-W1", "drop": 1}, {"store_id": 2, "route": "50-W1", "drop": 2},
            {"store_id": 2, "route": "50-W2", "drop": 1}, {"store_id": 99, "route": "50-W1", "drop": 3},
            {"store_id": 1, "route": "50-W3", "drop": 1, "carts": 46}]
    a = R.analyze(ents, st)
    assert a["not_in_order"] == [99] and [s["store_id"] for s in a["not_routed"]] == [3]
    assert a["split_stops"] == [1, 2]
    by = {t["load"]: t for t in a["trucks"]}
    assert by["50-W1"]["carts"] == 20 and by["50-W2"]["carts"] == 10      # store 2's 20 carts shared over 2 loads
    assert by["50-W3"]["over_carts"] == 1 and a["summary"]["over_carts"] == 1 and not a["summary"]["ok"]


def test_limit_is_a_parameter():
    st = _stores(21)
    a = R.analyze([{"store_id": i, "route": "50-W1", "drop": i} for i in st], st, max_drops=20)
    assert a["trucks"][0]["over_drops"] == 1 and a["max_drops"] == 20
