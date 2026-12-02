import os, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend", "workers"))
import ad_calendar as ADS

STORES = [
    dict(store_id=1, division="West", merchant="A", region_name="Pac North", market_number=21, active=True),
    dict(store_id=2, division="West", merchant="B", region_name="PAC NORTH", market_number=29, active=True),
    dict(store_id=3, division="North", merchant="C", region_name="Midwest", market_number=5, active=True),
    dict(store_id=4, division="West", merchant="A", region_name="Pac North", market_number=21, active=False),
]


def test_markets_win_over_everything_else():
    ad = dict(division="West", merchants=["B"], region_names=[], market_numbers=[21])
    assert ADS.scope_stores(ad, STORES) == {1}


def test_region_names_ignore_case_and_spelling():
    assert ADS.scope_stores(dict(region_names=["Pac North"]), STORES) == {1, 2}
    assert ADS.scope_stores(dict(region_names=["Mid-West"]), STORES) == {3}


def test_division_when_nothing_narrower_and_all_merchants():
    assert ADS.scope_stores(dict(division="West", merchants=["All"]), STORES) == {1, 2}
    assert ADS.scope_stores(dict(division="All"), STORES) == {1, 2, 3}
