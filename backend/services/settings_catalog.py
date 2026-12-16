"""Editable engine policies — the catalog behind the Policies screen.

Every entry is one ipr_settings key the engine reads (workers/ipr_engine.py), with a plain
label, what it does, its type and safe bounds. `default` mirrors the engine's own fallback, so
a key with no database row shows the value the engine is actually using. Keys not listed
here stay read-only on the screen (structural settings: scoring weights, lot-age curve,
per-SKU freshness, store rule definitions).

Pure: validate() has no DB access and is unit-tested. Writes happen in routers/ipr.py
(manager / admin only, every change logged with who, when, old value, new value and why).
"""
from __future__ import annotations

GRADES = ["AA", "A", "B", "C+", "C", "C-", "D"]

# kind: int | number | money | pct | bool | choice | grade_int | grade_pct | map_int | map_pct | list
# Seasonal index vs a June-July typical week (measured 2026-11-24, same store x SKU, Jun-Jul
# normalized to 1.00, May without Mother's Day week). Oct/Nov stay at the prior 0.65 pending Josh.
PEAK_SEASONAL_INDEX = {"1": 0.79, "2": 1.01, "3": 1.28, "4": 1.39, "5": 1.33, "6": 1.0, "7": 1.0, "8": 1.14, "9": 0.91, "10": 0.65, "11": 0.65, "12": 0.56}

CATALOG = [
    # ── Minimum order and cart economics ────────────────────────────────────
    dict(key="min_order_full_carts", group="Minimum order and carts", label="Minimum full carts per order",
         kind="int", default=1, min=0, max=3,
         help="A store's order must fill at least this many full carts or the whole order waits a "
              "week. 0 turns the minimum off (every store with need ships)."),
    dict(key="min_cart_fill_pct", group="Minimum order and carts", label="How full a cart must be to count as full",
         kind="pct", default=0.9, min=0.3, max=1.0,
         help="Share of the cart's tray space that must be filled. Lowering it lets more stores "
              "ship, with lighter carts."),
    dict(key="min_cart_review_after_pushes", group="Minimum order and carts",
         label="Pushes in a row before a store is flagged for review", kind="int", default=4, min=1, max=12,
         help="A store pushed this many due cycles in a row under the cart minimum is flagged as "
              "an effective service stop for a DSM decision."),
    dict(key="cart_delivered_cost", group="Minimum order and carts", label="Delivered cost per cart",
         kind="money", default=240, min=50, max=1000,
         help="Freight assumption used for the freight % and the low-value cart test "
              "(leadership range $180 to $300)."),
    dict(key="cart_wholesale_low", group="Minimum order and carts", label="Low-value cart threshold (wholesale)",
         kind="money", default=1700, min=100, max=10000,
         help="A cart below this wholesale value is flagged low-value (leadership range $1,700 to $3,000)."),
    dict(key="accessory_round_up_min_share", group="Sell-through gates",
         label="Climb-itt accessories: smallest need (share of a box) that earns a box", kind="pct",
         default=0.5, min=0.0, max=1.0,
         help="At 50% a store needing half a box or more gets whole boxes (up to the limit). Lower = more "
              "stores get a box; on the Week 49 inputs 50% gave ~580 boxes vs Jason's 384, 25% ~990."),
    dict(key="sell_down_weeks_by_grade", group="Minimum order and carts",
         label="Weeks a store grade may take to sell a delivery", kind="grade_int",
         default={"AA": 0, "A": 0, "B": 0, "C+": 0, "C": 0, "C-": 0, "D": 10}, min=0, max=13,
         help="Jason's Week 49 brief (item 10), Josh 11/25: D stores get 70 days (10 weeks) to sell a "
              "delivery, so they build one full cart and are serviced less often. 0 = the normal "
              "cadence. Never applies to H2O/Terrarium, and never past a product's freshness window."),
    dict(key="fill_open_positions", group="Minimum order and carts",
         label="Fill empty tray positions on carts already shipping", kind="bool", default=True,
         help="Jason's Week 49 brief item 9: fill all shelf positions, not just a percentage of the cart. "
              "Empty positions on a store's carts are filled with products it has proven it sells, within "
              "weeks of supply, tray limits and supply. Never adds a cart; H2O/Terrarium are never filler."),
    dict(key="demand_mode", group="Demand and goal", label="Where weekly demand comes from", kind="choice",
         default="engine", choices=["engine", "slider"],
         choice_labels={"engine": "The engine's own estimate (today's method)",
                        "slider": "In-stock pace x the lift slider for the region and product group"},
         help="Leadership proposal 12/15: one number drives the order. Slider = units per week in the weeks "
              "the group was in stock at the store, times the lift set for its region and group."),
    dict(key="lift_sliders", group="Demand and goal", label="Lift sliders (region|group: multiple)", kind="map_pct", min=0.5, max=5, allow_blank=True,
         default={}, help="Only used when demand comes from the sliders. Blank = last January's in-stock lift. "
                          "Range 0.5 to 3.0 (H2O at most 2.0)."),
    dict(key="instock_pace_fallback", group="Demand and goal", kind="bool", default=True,
         label="Out-of-stock stores use their own history before the trial shelf",
         help="A store with no in-stock week for a group uses its own in-stock rate last January, else its last "
              "in-stock pace from the 13 weeks before; only a store with neither gets the one-shelf trial."),
    dict(key="selldown_ramp", group="Demand and goal", kind="list", default=[],
         label="Sell-down to landing: weekly multiples on today's pace",
         help="Slider demand only. What a store sells before the order lands = today's pace x these multiples, "
              "one per week from the latest sales day (e.g. 1.23, 1.88, 1.32 for late December). Blank = today's pace."),
    dict(key="near_out_needs_supply", group="Sell-through gates", kind="bool", default=False,
         label="A running-out family makes a store due only if the DC can supply it",
         help="Review 12/15: a store short only in a family the DC cannot ship this week is not due."),
    dict(key="instock_pace_weeks", group="Demand and goal", label="In-stock pace: full weeks looked at", kind="number",
         default=6, min=3, max=13, help="The latest full Monday-Sunday weeks of sales the in-stock pace is measured on."),
    dict(key="demand_estimator", group="Demand and goal", label="Store x SKU demand estimate", kind="choice",
         default="recovery", choices=["recovery", "compare", "engine"],
         choice_labels={"recovery": "Jason's demand-recovery method sets demand and stock at receipt",
                        "compare": "Engine blend sets demand; the recovery estimate is shown on each line",
                        "engine": "Engine blend only"},
         help="Recovery (Jason's Week 49 method): recent, November, summer, prior-December and successful-"
              "delivery paces, price-screened; supply-light weighting; AA/A/B recovery toward the strongest "
              "qualified pace; stock at receipt from recent receipts depleted to the delivery date."),
    dict(key="receipt_lag_days", group="Demand and goal", label="Days from dispatch to store receipt",
         kind="number", default=10, min=0, max=30,
         help="Used by the demand-recovery estimate for receipts and the new shipment's arrival "
              "(Jason's model: dispatch + 10 days)."),
    dict(key="marginal_allocation", group="Demand and goal",
         label="Only send a tray or box while it adds projected sales", kind="bool", default=True,
         help="Jason's Week 49 agent direction (11/25). Projected units sold = min(shipped x sellable share, "
              "weeks x pace x stocked weekly rate - stock at receipt), over 35 days (D stores 70, never "
              "H2O/Terrarium). Every sizing and top-up step stops when the next pack would add too little."),
    dict(key="cart_min_sellthrough", group="Demand and goal",
         label="A completed cart must project at least this blended sell-through", kind="pct",
         default=0.68, min=0.0, max=1.0,
         help="Jason's direction: 68%+ blended sell-through for the cart over the store's selling window "
              "(35 days; D 70), not a hard 68% gate per SKU. Applied when cart completion finishes a store's cart."),
    dict(key="marginal_pack_min_share", group="Demand and goal",
         label="Next pack must sell at least this share of its units in the window", kind="pct",
         default=0.5, min=0.05, max=1.0,
         help="50% = a tray is sent only if at least half of its sellable units are projected to sell "
              "within the selling window."),
    dict(key="forecast_pace_factor", group="Demand and goal", label="Forecast pace factor", kind="pct",
         default=0.9, min=0.5, max=1.2, help="Share of the stocked weekly pace used in the shipment forecast."),
    dict(key="plant_sellable_fraction", group="Demand and goal",
         label="Sellable share of shipped plants (after loss / shelf allowance)", kind="pct",
         default=0.83, min=0.5, max=1.0, help="0.83 = 17% plant loss / shelf allowance. Hard goods use 1.0."),
    dict(key="second_chance_carts", group="Minimum order and carts",
         label="Retry pushed stores with stock freed later in the run", kind="bool", default=True,
         help="Jason 11/25: build carts iteratively. After trims, shelf cuts and pushes free stock, each due "
              "store without a routine cart gets a second build from its proven sellers (AA/A/B first); it "
              "ships only with a full cart, every shelf full, and the blended sell-through target met."),
    dict(key="stop_rule", group="Minimum order and carts", label="Routing rule for delivery stops", kind="choice",
         default="off", choices=["budget", "minimum", "off"],
         choice_labels={"budget": "Stop budget per region: stops <= trucks x most stops per truck (an average)",
                        "minimum": "Every stop gets at least the minimum carts per stop",
                        "off": "No routing rule (report only)"},
         help="Routing 11/25: a truck carries about 45 carts and at most 20 stops. Off (default since 12/01: routing is outside the order writer). Budget: per region, "
              "while stops exceed trucks x the stop cap, the lowest-ranked single-cart stop (D first, lowest "
              "wholesale first) waits a week; the freed stock adds full, selling carts to the stops that stay, "
              "and held stops come back best first when the budget has room. Directed / pre-built-only stops "
              "always ship and always count."),
    dict(key="cart_fill_basis", group="Minimum order and carts", label="How cart fill is measured",
         kind="choice", default="slots", choices=["slots", "height"],
         help="Josh 12/14: 'height' = a cart is full when its filled shelves use at least the minimum fill "
              "share of the cart's 95 in (each shelf counts its height x how full it is); 'slots' = trays "
              "over the shelves the cart can hold (earlier rule)."),
    dict(key="shelf_count_cap", group="Minimum order and carts", label="Cap carts at 5 shelves (4 with 17cm)",
         kind="bool", default=True,
         help="Josh 12/14: off = no shelf-count rule; the 95 in cart height and each tray type's max shelves "
              "on file decide (e.g. six 15 in Littles shelves)."),
    dict(key="one_cart_max_share", group="Minimum order and carts", label="Most single-cart stops (share of stops)",
         kind="pct", default=0.0, min=0.0, max=1.0,
         help="Jason's 2027 memo / Josh 12/14: keep one-cart stops under this share. Single-cart stores are "
              "offered a second full cart first, best stores first; only if still over, the lowest-ranked "
              "are held. 0 = off."),
    dict(key="second_cart_min_fill_pct", group="Minimum order and carts",
         label="How full a second cart must be (one-cart share pass)", kind="pct", default=0.0, min=0.0, max=1.0,
         help="Josh 12/14 (rule 2): a single-cart store's second cart may be this light; its fullest cart "
              "still meets the normal minimum. 0 = same as the normal minimum."),
    dict(key="store_allowlist", group="Minimum order and carts", label="This week's store list (blank = all stores)",
         kind="list", default=[], max_items=3000,
         help="Josh 12/14: when set, only these store numbers get routine product this week. Clear it after the run."),
    dict(key="one_cart_cap_hold", group="Minimum order and carts",
         label="Hold single-cart stores to meet the one-cart share", kind="bool", default=True,
         help="Off = single-cart stores are only offered a second cart; none is held to meet the share "
              "(Jason's memo: a needy store gets a second cart, never held)."),
    dict(key="max_carts_per_store", group="Minimum order and carts", label="Most carts per store",
         kind="int", default=0, min=0, max=10,
         help="Josh 12/14: keep every store at or under this many carts (the lowest-value carts are cut and "
              "their stock goes to other stores; the store's need comes back next week). 0 = no limit. "
              "A store's own capacity in the store master, when lower, still wins."),
    dict(key="fourth_cart_min_weekly_units", group="Minimum order and carts",
         label="One cart over the limit only for stores selling at least this many units a week", kind="number",
         default=120, min=0, max=1000,
         help="Josh 12/14: 'under 4 max, only if they REALLY need it'. Measured on the store's actual last "
              "4 weeks of sales (before any holiday lift). 0 = never allow the extra cart."),
    dict(key="min_carts_per_stop_by_grade", group="Minimum order and carts",
         label="Minimum carts per delivery stop, by store grade", kind="grade_int", min=0, max=4, allow_blank=True,
         default={"AA": 2, "A": 2, "B": 2, "C+": 1, "C": 1, "C-": 1, "D": 1},
         help="Leadership rule 11/27 (Jason's Week 50 handoff): a stop with routine product needs two full "
              "carts at AA, A and B stores and one at C+, C, C- and D stores. Directed and pre-built carts on "
              "the same stop count. A store under its minimum is rebuilt from free stock with full, "
              "demand-backed carts; if that fails its routine order waits a week and the sales at risk are "
              "reported. Used when the routing rule is 'minimum'. A blank grade uses the single value below."),
    dict(key="min_carts_per_stop_strict", group="Minimum order and carts",
         label="Hold a store that cannot reach its minimum carts", kind="bool", default=False,
         help="Off (Josh 12/01, as in Jason's Week 50 order): the engine tries to build the minimum for the "
              "grade; a store that cannot reach it still ships the full carts it can fill and is listed as "
              "under its minimum. On: its routine order waits a week."),
    dict(key="min_carts_per_stop_strict_grades", group="Minimum order and carts",
         label="Grades that wait when they cannot reach their minimum carts", kind="list", default=[],
         help="Josh 12/02: stores of these grades (first use: AA, A) never ship under their minimum. When "
              "demand does not fill the minimum, the routine order waits until it does. Other grades follow "
              "the setting above. Comma separated; empty = none."),
    dict(key="strict_substitute_share", group="Minimum order and carts",
         label="Substitutes before a hold: share of unmet demand moved", kind="number", default=0, min=0, max=1,
         help="Jason 12/03: before a store of a hard-minimum grade is held, the demand it has for product that "
              "is gone moves onto the in-stock plants it already sells, and the build is tried again. This is "
              "the share of that unmet demand (in dollars) that moves. Tray limits, full shelves and the cart "
              "sell-through test still decide. 0 = off."),
    dict(key="strict_substitute_max_multiplier", group="Minimum order and carts",
         label="Substitutes before a hold: most a plant's rate may be lifted", kind="number", default=2.0,
         min=1, max=3,
         help="A substitute plant is sized on at most this multiple of the store's own rate for it."),
    dict(key="strict_grades_served_first", group="Minimum order and carts",
         label="Serve the waiting grades first", kind="bool", default=False,
         help="Josh 12/02: when a grade listed above is under its minimum, single-cart stores of the other "
              "grades hand their product back, the listed grades build their demand-backed minimum first, and "
              "the others rebuild from what is left. Off: the listed grades build only from stock nobody took."),
    dict(key="test_item_cart_share_by_grade", group="Minimum order and carts",
         label="Share of a cart that may be products new to the store, by grade", kind="grade_pct",
         default={"AA": .40, "A": .40, "B": .30}, min=0, max=1, allow_blank=True,
         help="When a store's own sellers cannot finish a cart, products it has not sold but comparable "
              "stores (same grade and region) sell may complete it, one tray per product. This is the "
              "most of one cart they may take. Blank or 0 = none for that grade. Was 20% AA/A, 10% B."),
    dict(key="test_item_max_products", group="Minimum order and carts",
         label="Most products new to the store per order", kind="int", default=6, min=0, max=12,
         help="One tray each. Was 3."),
    dict(key="test_item_min_comparable_stores", group="Minimum order and carts",
         label="Comparable stores that must sell a product before it is tried", kind="int", default=5, min=1, max=50,
         help="Stores of the same grade and region with sales of the product. Was 10."),
    dict(key="focus_merchant_stores", group="Demand and goal", label="Merchant focus: best stores to push, by merchant",
         kind="map_int", default={}, min=0, max=500, allow_blank=True,
         help="Josh 12/01 (Arnie Sherman asked for inventory). Merchant name = how many of that merchant's "
              "best stores (most forecast weekly sales) to push this order. Their demand is scaled up until "
              "the order sizes to the carts below, they are served first, and their cart minimum is that many "
              "carts. This ships more than the stores' own history supports. Remove the merchant to stop."),
    dict(key="focus_store_ids", group="Demand and goal", label="Focus stores by store number", kind="list", default=[],
         help="Josh 12/01: store numbers that, when they are on the order with fewer carts than the number "
              "below, get more carts built only from stock no other store took, even when their own demand "
              "does not call for it (first use: the AA and A stores on the Week 50 order). Nothing is taken "
              "from other stores and tray limits still hold. Comma separated; empty = none. Clear it when the "
              "push is over."),
    dict(key="focus_topup_families", group="Demand and goal", label="Families a top-up cart may carry a full shelf of",
         kind="list", default=["Dish Garden"],
         help="Josh 12/01: the second cart of a named focus store should carry dish gardens. A product of these "
              "families may take up to one full shelf of free stock on a top-up, also where it is new to the store."),
    dict(key="best_weeks_rate_grades", group="Demand and goal", label="Grades sized on their best selling weeks",
         kind="list", default=[],
         help="Josh 12/02: stores of these grades (first use: AA, A) are sized on the average of their best "
              "weeks of the last 56 (Mother's Day week and the week before left out) when that is above "
              "their forecast. Every cart still has to pass the sell-through test. Comma separated; empty = off."),
    dict(key="best_weeks_rate_weeks", group="Demand and goal", label="Best selling weeks: how many weeks",
         kind="number", default=8, min=4, max=26,
         help="The average of this many of the store's best weeks is its sizing rate."),
    dict(key="best_weeks_rate_max_multiplier", group="Demand and goal",
         label="Best selling weeks: most a store's demand may be scaled up", kind="number", default=2.5, min=1, max=5,
         help="A store whose best weeks are further above its forecast than this is capped here."),
    dict(key="forecast_rate_basis", group="Demand and goal", label="Rate used for reported sales and demand",
         kind="choice", default="own", choices=["own", "sizing"],
         choice_labels={"own": "Each store's recent selling rate",
                        "sizing": "The sold-when-stocked rate the order was sized on"},
         help="Jason 12/03: use the same demand estimate to build the order and to forecast its sales. "
              "Merchant focus, top-up and substitute lifts are never counted."),
    dict(key="stocked_rate_grades", group="Demand and goal", label="Grades sized on what they sold when stocked",
         kind="list", default=[],
         help="Jason 12/02: for stores of these grades each product is sized on the average of its best "
              "weeks at that store in the last 56 (Mother's Day week and the week before left out). Products "
              "the store sold when stocked but has not sold in the last 13 weeks get a line too. Tray limits, "
              "store rules and the cart sell-through test still apply. Comma separated; empty = off."),
    dict(key="first_tray_skus", group="Demand and goal", label="First tray: SKUs that ship one tray to past sellers",
         kind="list", default=[],
         help="Jason 12/02: for the grades above, each SKU listed ships exactly one tray (or box) to a store "
              "that has sold that exact SKU at any time and has none now. Used for medium terrariums, dish "
              "gardens, Climb-itt Support Wire and Stakes. Comma separated SKU numbers; empty = off."),
    dict(key="stocked_rate_weeks", group="Demand and goal", label="Sold when stocked: how many best weeks",
         kind="number", default=8, min=4, max=26,
         help="The average of this many of the product's best weeks at the store is its rate."),
    dict(key="stocked_rate_min_selling_weeks", group="Demand and goal",
         label="Sold when stocked: selling weeks needed", kind="number", default=4, min=1, max=26,
         help="A product needs at least this many selling weeks at the store in the last 56 to count."),
    dict(key="stocked_rate_max_multiplier", group="Demand and goal",
         label="Sold when stocked: most a product's rate may be lifted", kind="number", default=2.5, min=1, max=5,
         help="A product that already has a forecast is lifted to its stocked rate, capped at this multiple."),
    dict(key="seasonal_push_skus", group="Demand and goal", label="Seasonal push: SKUs and trays per store",
         kind="map_int", default={},
         help="Josh 12/02 (holiday Snowman, SKU 1014628066): each SKU listed is a filler. When a store's "
              "shelf is part-filled and its own products cannot finish it, up to this many trays of the SKU "
              "finish the shelf instead of the shelf being cut, until the stock is gone. Works even when the "
              "family is left out of routine orders. Empty = off."),
    dict(key="focus_carts_per_store", group="Demand and goal", label="Merchant focus: carts per focus store",
         kind="int", default=2, min=1, max=4, help="Carts each focus store is sized toward."),
    dict(key="focus_max_demand_multiplier", group="Demand and goal",
         label="Merchant focus: most a store's demand may be scaled up", kind="number", default=4, min=1, max=10,
         help="A focus store whose own demand cannot reach the carts above even at this multiple ships what "
              "it can fill."),
    dict(key="new_placement_grades", group="Demand and goal", label="Store grades that get new placements",
         kind="list", default=["AA", "A", "B"],
         help="Josh 12/01: size on what a store can sell, not only what it has sold. A store of these grades "
              "gets a starting tray of products it has not carried (Climb-itt accessories, hanging baskets, "
              "Climb-itt plants, dish gardens ...) when comparable stores sell them and stock is beyond proven "
              "need. Empty = off."),
    dict(key="new_placement_max_products", group="Demand and goal", label="Most new placements per store per order",
         kind="int", default=8, min=0, max=30, help="Highest comparable-store sales first. 0 = off."),
    dict(key="new_placement_max_trays", group="Demand and goal", label="Trays (or boxes) per new placement",
         kind="int", default=1, min=1, max=4, help="A product new to a store starts with this many trays at most."),
    dict(key="new_placement_min_surplus_share", group="Demand and goal",
         label="Stock that must be beyond proven need before a product is used for new placements", kind="pct",
         default=0.25, min=0, max=1,
         help="Share of the product's availability left after every proven seller's need. Keeps scarce "
              "products with the stores that already sell them."),
    dict(key="min_carts_per_stop", group="Minimum order and carts",
         label="Minimum carts per delivery stop (routing rule: minimum)", kind="int", default=2, min=0, max=4,
         help="Routing 11/25: a truck carries about 45 carts and at most 20 stops, so one-cart stops make "
              "the order unroutable. Every store must get at least this many carts (routine, directed and "
              "pre-built all count). A store under it is rebuilt from free stock, best stores first, with "
              "full, demand-backed carts that meet the sell-through target; if it cannot reach the minimum "
              "its routine order waits a week. Stores with only directed / pre-built carts ship as approved. "
              "0 or 1 turns the rule off."),
    dict(key="stop_minimum_keep_original_order", group="Minimum order and carts",
         label="Stop minimum: rebuild starts from the store's own order", kind="bool", default=False,
         help="Off (default): a store under the stop minimum is rebuilt only from demand-backed packs, each "
              "product up to what still sells the cart sell-through target of itself. On: its own order as the "
              "engine first built it is the starting point (as far as stock still allows) and the second cart "
              "is added on top with the same rules; every cart must still be full and the blend sell through."),
    dict(key="cart_menu_mode", group="Minimum order and carts", label="How the weekly cart-configuration cap works",
         kind="choice", default="master_flex", choices=["master_flex", "match", "off"],
         choice_labels={"master_flex": "Master + flex: the cap counts master carts (base shelves); each cart may "
                                       "carry two store-specific flex shelves",
                        "match": "Every whole cart must be one of the weekly menu carts",
                        "off": "No cap (report only)"},
         help="Josh 11/25 with the pack team: a cart is a master (identical base shelves) plus up to two flex "
              "shelves (5 shelves: 3 base + 2 flex; 4: 2 + 2; 3: 1 + 2). Stores' shelves are regrouped first "
              "with no quantity change; base shelves are standardised only if still over the cap."),
    dict(key="max_flex_combos_per_master", group="Minimum order and carts",
         label="Most flex-shelf combinations per master (0 = no limit, reported at 4)", kind="int", default=0,
         min=0, max=50, help="Jason's recommendation is 4. Reported on the release scorecard; enforced as a "
                             "scorecard check only when set above 0."),
    dict(key="flex_cap_per_master", group="Minimum order and carts",
         label="Flex-shelf combinations kept per master (0 = no cap)", kind="int", default=0, min=0, max=50,
         help="Josh 12/02: fewer unique carts for the build team. Each master keeps at most this many "
              "flex-shelf combinations where the stores can take it; a cart on another combination moves to "
              "the kept one that sells best at its store (the store must sell every product, tray limits, "
              "supply and the cart sell-through target all hold). No cart is dropped: a cart nothing fits "
              "keeps its own flex shelves and is reported."),
    dict(key="max_cart_configs", group="Minimum order and carts",
         label="Most cart configurations per week (masters in master + flex mode)", kind="int", default=50, min=0, max=500,
         help="Leadership 11/25: the pack team builds carts from named kits. The engine picks a weekly menu of "
              "routine cart builds from this week's own full carts (directed and pre-built configs count toward "
              "the limit) and gives every store the menu carts that best fit its demand, within its rules, tray "
              "limits, supply and the cart sell-through target. A cart no menu build qualifies for is dropped. "
              "0 turns the menu off (configs are then only matched by the config-merge step)."),
    dict(key="truck_cart_capacity", group="Minimum order and carts",
         label="Carts per truck (routing check)", kind="int", default=45, min=1, max=100,
         help="Used for the routing feasibility check and release scorecard: trucks = carts / this, rounded up."),
    dict(key="max_stops_per_truck", group="Minimum order and carts",
         label="Most stops per truck (routing check)", kind="int", default=20, min=1, max=60,
         help="The release scorecard fails when stops per truck (stops / trucks) is above this."),
    dict(key="scorecard_min_sellthrough35", group="Release scorecard",
         label="Projected 35-day routine sell-through must be at least", kind="pct", default=0.68, min=0.0,
         max=1.0, help="Release scorecard check (demand / sell-through reviewer). Reported, never blocks the run."),
    dict(key="scorecard_max_freight_pct", group="Release scorecard",
         label="Freight (cart cost / wholesale) must be at most", kind="pct", default=0.10, min=0.01, max=1.0,
         help="Release scorecard check: carts x delivered cost per cart / wholesale of all shipped carts."),
    dict(key="scorecard_min_aab_share", group="Release scorecard",
         label="AA, A and B stores' share of routine wholesale must be at least", kind="pct", default=0.75,
         min=0.0, max=1.0, help="Release scorecard check: routine wholesale going to AA/A/B stores (store grade "
                                "from the delivery cadence) over all routine wholesale."),
    dict(key="split_shelves", group="Minimum order and carts",
         label="Two different products may share one shelf", kind="bool", default=True,
         help="Josh 11/25. Two part-filled shelves of different products are combined onto one shelf when "
              "they fit together (shelf height = the taller product). Never more than two products per shelf."),
    dict(key="family_ceiling_weeks", group="Sell-through gates",
         label="Most weeks of a plant family a store may hold after delivery (0 = off)", kind="number",
         default=0, min=0, max=99,
         help="Jason 12/14: never ship a family to a store that would land over this many weeks of it "
              "(stock at arrival + this order, at the demand estimate before the holiday lift)."),
    dict(key="family_floor_weeks", group="Sell-through gates",
         label="Ship a family only when it is under this many weeks at landing (0 = off)", kind="number",
         default=0, min=0, max=99,
         help="Jason's 2027 memo floor (~5 weeks): a store family above it waits."),
    dict(key="recent_delivery_hold_weeks", group="Sell-through gates",
         label="Recent-delivery hold: weeks of stock at actual pace that stop a family (0 = off)", kind="number",
         default=0, min=0, max=52,
         help="Leadership review 12/15: a store family that just got a delivery, or has product on the road, "
              "and still holds this many weeks at its actual sales pace when the order lands gets nothing this week."),
    dict(key="recent_delivery_hold_rate", group="Sell-through gates",
         label="Recent-delivery hold: selling rate it is measured at", kind="choice",
         choices=["pace", "forecast"], default="pace",
         help="pace = what the family is actually selling now; forecast = the demand the order is sized to "
              "(includes any seasonal lift), so a store is not held on today's slower pace."),
    dict(key="recent_delivery_days", group="Sell-through gates",
         label="Recent-delivery hold: days a delivery counts as recent", kind="number", default=14, min=1, max=60,
         help="A family delivered within this many days of the latest sales day is judged on actual pace."),
    dict(key="post_delivery_pace_divisor", group="Sell-through gates",
         label="Fresh-shelf bump taken out of sales right after a delivery", kind="number", default=1.37, min=1, max=3,
         help="Sales in the two weeks after a delivery run about 1.37x the store's normal pace."),
    dict(key="near_out_fill_weeks", group="Minimum order and carts",
         label="Fill a family that is running out to this many weeks at landing (0 = off)", kind="number", default=0, min=0, max=26,
         help="Leadership review 12/15: a whole family (9cm, all 12cm, all 17cm) landing under the running-out line "
              "is sized to this many weeks instead of the delivery-cadence coverage, never past the family ceiling, "
              "and its store is due this week."),
    dict(key="full_cart_fill_weeks", group="Minimum order and carts",
         label="Fill to one full cart: most weeks at landing by family", kind="map_int", default={}, min=1, max=26, allow_blank=True,
         help="Reply 12/15: when a running-out store's order is under one full cart, the listed families (for example "
              "9cm: 13) are raised a week at a time up to this many weeks at landing until the cart fills. If it "
              "still cannot fill, the store is held. Empty = off."),
    dict(key="full_cart_fill_scope", group="Minimum order and carts", kind="choice", default="near_out",
         choices=["near_out", "due"], label="Fill to one full cart: which stores",
         help="near_out = only stores that are running out. due = every due store with an order (review 12/15)."),
    dict(key="full_cart_fill_freight", group="Minimum order and carts", kind="bool", default=False,
         label="Fill to one full cart: also raise an order that is under its freight minimum",
         help="Review 12/15: an order under the freight minimum is raised a week at a time, up to the same "
              "weeks at landing, before the store is held."),
    dict(key="full_cart_fill_second_cart", group="Minimum order and carts", kind="bool", default=False,
         label="Fill to one full cart: then try two full carts for a one-cart order",
         help="Review 12/15: a one-cart order is tried at two full carts inside the same weeks at landing."),
    dict(key="recent_delivery_hold_lift", group="Sell-through gates", kind="map_pct", default={}, min=0.5, max=5, allow_blank=True,
         label="Recent-delivery hold: lift on today's pace (region|family: multiple)",
         help="Only used when the hold is measured at pace. Today's pace is multiplied by this before the "
              "weeks at landing are worked out, for example Western|9cm: 1.57. Empty = no lift."),
    dict(key="sku_max_units_per_store", group="Sell-through gates",
         label="Most units of a product per store per order", kind="map_int", default={}, min=0, max=5000, allow_blank=True,
         help="Jason 12/15: at most 63 Bulbasaur (1015519882) per store per order. Keyed by SKU number; applies to "
              "routine and directed shipments. Empty = off."),
    dict(key="one_cart_max_share_by_region", group="Minimum order and carts",
         label="Most single-cart stops by region", kind="map_pct", default={}, min=0, max=1, allow_blank=True,
         help="Jason 12/15: Western 0.15, Northern 0.20, Southern 0.20. A region not listed uses the single share above."),
    dict(key="one_cart_cap_basis", group="Minimum order and carts", label="Single-cart share is counted against",
         kind="choice", default="stops", choices=["stops", "carts"],
         help="carts (Ryan's cap as written 12/15): single-cart stops as a share of the region's carts. "
              "stops: as a share of its stops (stricter)."),
    dict(key="one_cart_cap_exempt_regions", group="Minimum order and carts",
         label="Regions where a running-out store is exempt from the single-cart share", kind="list", default=[], max_items=5,
         help="Option pending Ryan (12/15): Northern, Southern. Leave empty unless approved."),
    dict(key="freight_floor_directed", group="Minimum order and carts",
         label="Hold a directed shipment when the store's order is under its freight floor", kind="bool", default=False,
         help="Reviewer 12/15: a single directed shelf shipped at $576 against a $1,170 floor."),
    dict(key="priority_basis", group="Minimum order and carts", label="Which stores are served first",
         kind="choice", default="score", choices=["score", "lost_sales"],
         help="lost_sales (leadership review 12/15): the store that loses the most sales dollars if skipped is "
              "served first, whatever its grade. score: the weighted score with the grade boost."),
    dict(key="near_out_weeks", group="Minimum order and carts",
         label="Weeks of supply at landing under which a family is running out", kind="number", default=3, min=1, max=12,
         help="Used by the lost-sales ranking: lost $ = weekly $ demand x weeks short of this line."),
    dict(key="freight_floor_pct", group="Minimum order and carts",
         label="Most freight as a share of an order's wholesale value (0 = off)", kind="number", default=0, min=0, max=1,
         help="Leadership review 12/15: 0.15 holds any order whose freight (the store's first-cart cost plus the "
              "extra-cart cost for each further cart) is over 15% of what it ships."),
    dict(key="freight_extra_cart_cost", group="Minimum order and carts",
         label="Freight for each cart after the first at a stop", kind="number", default=150, min=0, max=1000,
         help="Ryan: once the truck stops at a store, a second cart costs about $150 more."),
    dict(key="onhand_method", group="Demand and goal", kind="choice", default="freshness",
         choices=["freshness", "ledger"], label="How store on-hand is estimated",
         help="freshness = deliveries in the freshness window less shrink and sales, cut again by the age "
              "curve, capped by the DTS balance. ledger = deliveries in the window less sales, no shrink "
              "or age curve, capped by the DTS balance. The 12/15 check against the July West and "
              "September North physical counts found freshness 2 to 5 times too low and ledger close."),
    dict(key="family_ceiling_weeks_by_grade", group="Sell-through gates", kind="grade_int", min=1, max=26, allow_blank=True,
         default={}, label="Family ceiling by store grade (weeks; blank = the ceiling above)",
         help="Review 12/16: a low-volume D store may fill up to 16 weeks to finish its one cart. A grade listed "
              "here uses its own weeks for the family ceiling and for the fill to one full cart."),
    dict(key="family_ceiling_cart_weeks_plus", group="Sell-through gates", kind="number", min=0, max=8, default=0,
         label="Grade ceiling = weeks one cart lasts + this many (0 = use the grade's weeks as written)",
         help="Review 12/16, low-volume D stores: with 3 here and D at 16 above, a D store's ceiling is the weeks "
              "one full cart lasts there plus 3, never under the family ceiling and never over 16."),
    dict(key="fill_to_cart_extension", group="Minimum order and carts", kind="bool", default=True,
         label="Old fill-to-one-cart step (uses max cover after delivery)",
         help="Review 12/16: turn off. The full-cart fill (fill weeks by family) does this job with the agreed weeks."),
    dict(key="h2o_terrarium_strict_limit", group="Sell-through gates", kind="bool", default=False,
         label="H2O / Terrarium tray limit holds even with full-price sales",
         help="Review 12/16: keep 2 trays. Off = a store with full-price sales may get more and skips the store limit."),
    dict(key="h2o_terrarium_window_weeks_by_family", group="Sell-through gates", kind="map_int", min=1, max=26, allow_blank=True, default={},
         label="H2O / Terrarium demand window by family (weeks; blank = the single window)",
         help="Review 12/16: H2O 10, Terrarium 12."),
    dict(key="report_freight_from_floor_rates", group="Minimum order and carts", kind="bool", default=False,
         label="Reports cost freight at the freight minimum's rates",
         help="Review 12/16: off = every cart is costed at the flat cart cost. On = the store's own rate, else the "
              "regional rate, plus the extra-cart cost, the same figures the freight minimum uses. Reports only."),
    dict(key="one_cart_cap_base", group="Minimum order and carts", kind="choice", choices=["before", "current"], default="before",
         label="One-cart limit: share is counted on",
         help="Leadership 12/16: before = the carts (or stops) that qualified before the limit held anyone. "
              "current = what is left after each hold, which shrinks the base and holds more (the earlier, wrong count)."),
    dict(key="due_trigger", group="Delivery timing", kind="choice", choices=["cadence", "need"], default="cadence",
         label="What makes a store due",
         help="Review 12/16: cadence = due by delivery cadence, as before. need = cadence is a readout only; a store is "
              "due when a product group lands under the near-out weeks and the DC can supply it."),
    dict(key="max_carts_by_grade", group="Minimum order and carts", kind="grade_int", min=1, max=6, allow_blank=True,
         default={}, label="Most carts per store, by store grade (blank = the store limit)",
         help="Review 12/16: D stores get one cart. A grade listed here replaces the per-store cart limit."),
    dict(key="freshness_never_expires_families", group="Inventory in stores", kind="list", default=[],
         label="Families whose store stock never ages out (treated like hard goods)",
         help="Review 12/16: Terrarium. Stock of these families stays in the on-hand estimate however old it is."),
    dict(key="family_ceiling_counts_unlisted", group="Sell-through gates", kind="bool", default=False,
         label="Family ceiling counts stock of the family's products that are not in this week's availability",
         help="Leadership review 12/15: a store holding plenty of one Collector should not be sent another. "
              "Off = the ceiling looks only at products that can ship this week."),
    dict(key="family_ceiling_rate", group="Sell-through gates", label="Rate the family ceiling uses",
         kind="choice", default="unlifted", choices=["unlifted", "forecast", "pace"],
         help="unlifted = demand estimate before forward_demand_lift; forecast = the sized rate; "
              "pace = recent selling (the better of 4 and 13 weeks), no lift or recovery."),
    dict(key="sizing_horizon_weeks", group="Sell-through gates",
         label="Weeks of selling a plant order is sized to cover (refill ceiling)", kind="number",
         default=5, min=3, max=20,
         help="Past about 13 weeks soil plants outlast their ~90-day freshness (Josh 12/14 allowed up to 20 "
              "when overstock is acceptable). Jason 12/14 (2027 direction): keep each family between about 5 weeks of supply (floor) and "
              "10 weeks (ceiling) and refill toward the ceiling. Each tray is planned while it adds sales within "
              "this many weeks after it lands. 5 = the old 35-day sizing. D-store core plants never use less "
              "than their own sell-down weeks. Reports still show 35-day sell-through."),
    dict(key="accessory_horizon_weeks", group="Sell-through gates",
         label="Climb-itt accessories: weeks a box is given to sell", kind="number", default=13, min=5, max=52,
         help="Josh 12/07: hard goods do not expire (their shelf life is fixed in the engine and is not a "
              "setting). A store that has sold the accessory earns a box when it would sell the share below "
              "of that box within this many weeks. Plants use 5 weeks; 5 here gives the old result."),
    dict(key="accessory_round_up", group="Sell-through gates",
         label="Climb-itt accessories: round need up to a whole box", kind="bool", default=True,
         help="Josh 11/25, agreeing with Jason: hard goods never expire, so a store that has sold the "
              "accessory gets a whole box even when its need is less than one (still at most the box limit)."),
    dict(key="historical_lot_fill", group="Minimum order and carts",
         label="Fill carts up to the largest earlier restock the store sold through", kind="bool", default=True,
         help="Jason's Week 49 brief: before a store is pushed for not filling a cart, its products may be "
              "refilled up to the largest earlier delivery it sold at least 70% of within 8 weeks."),
    dict(key="store_grade_priority_boost", group="Minimum order and carts",
         label="Serve these store grades first (priority added)", kind="grade_pct",
         default={"AA": .3, "A": .2, "B": .1, "C+": 0, "C": 0, "C-": 0, "D": 0}, min=0, max=2,
         help="Added to every line's store priority, so AA, A and B stores get scarce product, cart "
              "completion and held-store releases first."),
    dict(key="require_full_shelves", group="Minimum order and carts",
         label="Every shelf full (the fill % applies to carts, not shelves)", kind="bool", default=True,
         help="Josh 11/25. A partial shelf is completed with more of the products already on it while each "
              "tray still adds projected sales; otherwise it is cut. Then carts must reach the minimum cart fill."),
    dict(key="trim_partial_carts", group="Minimum order and carts",
         label="Ship full carts only: drop a store's trailing partial cart", kind="bool", default=True,
         help="Jason's Week 49 order (11/25): every cart fully packed. A store with more than one cart loses "
              "a cart filled below the minimum fill; its trays go back to the pool for other stores' open "
              "space and its need is recalculated next week. Carts with directed lines are never cut."),
    dict(key="cart_value_floor", group="Minimum order and carts",
         label="Hold orders that average under the low-value threshold per cart", kind="choice",
         default="off", choices=["hard", "off"],
         choice_labels={"hard": "Hold them: every routine cart ships at or above the threshold",
                        "off": "Ship them when another rule releases them (full cart, lost sales, overdue)"},
         help="Jason's Week 49 order (11/25): every routine cart exceeds $1,700 wholesale. Held trays go back "
              "to the pool for other stores. Directed shipments always ship."),
    dict(key="cart_consolidate", group="Minimum order and carts", label="Pack each store's shelves into the fewest carts",
         kind="bool", default=True,
         help="On: shelves are packed best-fit so a store uses as few carts as physically possible. "
              "Never changes what the store receives."),
    dict(key="config_merge", group="Minimum order and carts",
         label="Match carts to common cart configs across stores", kind="bool", default=True,
         help="On (Josh 11/24): a cart takes on a more common config only when the store sells every "
              "product in it, swaps stay in the same family and pot size, supply and the store's weeks "
              "of supply allow it, and the store still has enough until its next delivery. Restricted, "
              "named-variety, directed and pre-built carts never change. Identical carts always get the "
              "same kit."),
    dict(key="config_merge_max_changes", group="Minimum order and carts",
         label="Most shelf items a cart may change to match a common config", kind="int", default=2,
         min=0, max=4, help="0 turns matching off. Each change must still pass every store check."),
    dict(key="aster_reconcile_exempt_families", group="Minimum order and carts",
         label="Product families handled outside Aster (release check)", kind="list", default=[],
         help="Release is blocked when any shipped line has no Aster code. List a family here only if "
              "it is deliberately ordered outside Aster (for example a pre-built cart assembled from "
              "components); its lines are then shown as exempt instead of blocking."),
    # ── Delivery timing ─────────────────────────────────────────────────────
    dict(key="delivery_cadence_weeks", group="Delivery timing", label="Weeks between deliveries, by store grade",
         kind="grade_int", default={}, min=1, max=12, allow_blank=True,
         help="How often a store of each grade is due a delivery. Leave a grade blank to use the "
              "built-in seasonal schedule (in season AA/A/B 3, C 4, D 5; off season AA/A 4, B 5, C/D 6)."),
    dict(key="arrival_from_store_profile", group="Delivery timing",
         label="Use each store's usual delivery day", kind="bool", default=False,
         help="Off: every store is assumed to receive its order 2 days after the Monday of the ship "
              "week. On: each store's own usual day from routed history is used (network 7 days; "
              "North 6, South 7, West 8), so the order covers the sales made before the truck lands. "
              "Turning it on raises order sizes."),
    dict(key="cadence_buffer_weeks", group="Delivery timing", label="Extra weeks of cover on top of the cadence",
         kind="number", default=1, min=0, max=4,
         help="Each order covers the weeks until the next delivery plus this buffer."),
    dict(key="max_cover_weeks_after_delivery", group="Delivery timing",
         label="Most weeks of stock a store may hold after a delivery", kind="number",
         default=round(4 / 0.6, 2), min=1, max=26,
         help="Limits how far coverage can stretch to fill a cart. 6.67 = four weeks at the 60% "
              "sell-through target."),
    # ── Sell-through gates ──────────────────────────────────────────────────
    dict(key="conversion_hard_block", group="Sell-through gates", label="13-week sell-through stop line",
         kind="pct", default=0.6, min=0, max=1,
         help="A store and product family that sold less than this share of its mature deliveries "
              "is stopped for the week."),
    dict(key="conversion_thresholds", group="Sell-through gates", label="13-week sell-through target, by grade",
         kind="grade_pct", default={"AA": .67, "A": .67, "B": .7, "C+": .7, "C": .75, "C-": .8, "D": .8},
         min=0, max=1.5,
         help="Between the stop line and this target the family ships a reduced quantity; at or "
              "above it ships in full."),
    dict(key="conversion_delivery_lag_weeks", group="Sell-through gates",
         label="Weeks before a delivery counts toward sell-through", kind="int", default=2, min=0, max=8,
         help="Deliveries newer than this are too fresh to judge and are left out of the 13-week test."),
    dict(key="h2o_terrarium_window_weeks", group="Sell-through gates",
         label="H2O and Terrarium: most weeks of demand to ship", kind="number", default=13, min=1, max=52,
         help="H2O and Terrarium trays never exceed this many weeks of the store's demand."),
    dict(key="h2o_terrarium_max_trays", group="Sell-through gates",
         label="H2O and Terrarium: most trays per store and product", kind="number", default=2, min=0, max=50,
         help="Jason's Week 49 order (11/25): two trays unless full-price sales support more. Most 13-week "
              "H2O volume sold on clearance, which is not a reason to send more. 0 = no limit."),
    dict(key="h2o_terrarium_fullprice_share", group="Sell-through gates",
         label="H2O and Terrarium: a sale counts as full price at this share of retail", kind="pct",
         default=0.8, min=0.5, max=1.0,
         help="A store may get more than the tray limit only when its sales at or above this share of the "
              "Home Depot retail price cover more over its coverage weeks."),
    dict(key="h2o_terrarium_store_max_trays", group="Sell-through gates",
         label="H2O and Terrarium: most trays per store, all products together", kind="number", default=2,
         min=0, max=50,
         help="Jason's Week 49 brief: a conservative combined limit of two H2O/Terrarium trays per store. "
              "A store whose full-price sales lift a product's own limit is not held to it. 0 = no limit."),
    dict(key="excluded_skus", group="Sell-through gates", label="SKUs never shipped as routine replenishment",
         kind="list", default=["1015443116"],
         help="Comma separated HD SKUs. Default: the Climb-itt Plank (Jason's Week 49 brief: zero Plank)."),
    dict(key="family_tray_limits", group="Sell-through gates", label="Tray limit per store by product family",
         kind="map_int", default={},
         help="Jason 12/02: a routine line of a listed product family ships at most this many trays per store, "
              "for example H2O Bowl: 2 (12 bowls). Directed shipments are not limited. Empty = off."),
    dict(key="climbitt_accessory_max_boxes", group="Sell-through gates",
         label="Climb-itt accessories: most boxes per product per store", kind="number", default=1, min=0, max=20,
         help="Wire, clips, stakes, poles and planks. Leadership rule 11/27: one box per SKU per store per "
              "order. A second box needs proven demand and verified display room; display room is not "
              "recorded anywhere yet, so the default is one. Two is the most ever. 0 = no limit."),
    dict(key="dual_use_conversion", group="Inventory in stores",
         label="Pack dual-use 9cm ceramic plants as Littles when Littles are short", kind="choice",
         default="all", choices=["all", "auto", "off"],
         choice_labels={"all": "No ceramic pots on hand: every 9cm Ceramic plant ships as Littles",
                        "auto": "Move whole Everyday/Ceramic plant lines to Littles until both are equally covered",
                        "off": "Never convert"},
         help="Jason's Week 49 order converted 14,232 dual-use ceramic plants to Littles. Operations confirms "
              "the repack before release (listed in the run's decisions)."),
    dict(key="dual_use_max_units", group="Inventory in stores",
         label="Most dual-use plants to convert to Littles in one run", kind="number", default=0, min=0,
         max=1000000, help="0 = no limit beyond the dual-use stock and equal coverage."),
    # ── Demand ──────────────────────────────────────────────────────────────
    dict(key="weekly_objective_retail", group="Demand and goal", label="Weekly sales goal",
         kind="money", default=900000, min=0, max=10000000,
         help="The goal the This Week readout measures against (wholesale dollars). Reporting only; "
              "it never adds product to orders."),
    dict(key="corrective_test_13wk", group="Sell-through gates",
         label="Ship a capped test in place of a 13-week stop where the cause is explainable",
         kind="bool", default=True,
         help="AA and A families below the stop line always ship a capped test and are flagged for a "
              "look. Other grades do so only when they missed by a few points and recent sales were not "
              "a fair read (likely stocked out, or a sales-reporting gap). Off = every result below the "
              "stop line is stopped."),
    dict(key="corrective_test_share", group="Sell-through gates", label="Corrective test size, share of normal",
         kind="pct", default=0.5, min=0.1, max=1.0,
         help="A corrective test ships this share of the normal quantity, at least one tray."),
    dict(key="corrective_test_near_miss_points", group="Sell-through gates",
         label="How close to the stop line counts as a near miss",
         kind="pct", default=0.10, min=0.01, max=0.30,
         help="0.10 = within ten points of the stop line (50% to 60% when the stop line is 60%)."),
    dict(key="gap_fill_test_items", group="Minimum order and carts",
         label="Let test items from comparable stores help complete a cart",
         kind="bool", default=True,
         help="When a store's own products cannot finish a cart, add up to three products it has not "
              "sold, one tray each, chosen from what stores of the same grade and region sell. AA and A "
              "up to 20% of a cart, B 10%, C and D none."),
    dict(key="cart_completion", group="Minimum order and carts", label="Complete a short cart with qualified gap-fill",
         kind="bool", default=True,
         help="When a due store's order does not fill one cart, add trays of products that sell at that "
              "store, best first, until one cart is full. Off = a short order is always pushed."),
    dict(key="gap_fill_weeks_supply_by_grade", group="Minimum order and carts",
         label="Gap-fill ceiling: weeks of supply after delivery, by grade", kind="grade_int", min=1, max=12, allow_blank=True,
         default={"AA": 10, "A": 10, "B": 8, "C+": 8, "C": 7, "C-": 6, "D": 6},
         help="Gap-fill never takes a product past this many weeks of that store's sales (stock on hand "
              "plus this delivery). Higher = more stores complete a cart, with more inventory risk. "
              "Never past the freshness window or the 13-week H2O/Terrarium limit."),
    dict(key="weekly_growth_objective", group="Demand and goal", label="Weekly growth objective",
         kind="money", default=1200000, min=100000, max=5000000,
         help="The weekly sales the business is growing toward. The weekly minimum is the recovery "
              "floor; reports show the gap to both. Reporting only."),
    dict(key="plan_sell_through_pct", group="Demand and goal", label="Share of a shipment we expect to sell",
         kind="pct", default=0.6, min=0.1, max=1.0,
         help="Used for 'Added by this plan' on This Week: order value x this share, spread over the "
              "weeks below. Reporting only; it never changes what is ordered."),
    dict(key="plan_sell_through_weeks", group="Demand and goal", label="Weeks it takes to sell that share",
         kind="int", default=4, min=1, max=13,
         help="4 = the 60%-in-28-days target, so one week adds a quarter of it. Set to 1 to count the "
              "whole share in the first week. Reporting only."),
    dict(key="min_weekly_rate_units", group="Demand and goal", label="Slowest seller the engine will plan (units per week)",
         kind="number", default=0.25, min=0, max=10,
         help="A store and SKU selling slower than this is left out of orders."),
    dict(key="forecast_weights", group="Demand and goal", label="Forecast blend (4, 10 and 13 week sales)",
         kind="map_pct", default={"w4": .5, "w10": .3, "w13": .2}, min=0, max=1, sum_to=1.0,
         key_labels={"w4": "Last 4 weeks", "w10": "Last 10 weeks", "w13": "Last 13 weeks"},
         help="How much each sales window counts in the weekly forecast. Must total 100%."),
    dict(key="peak_floor_share", group="Demand and goal", label="Peak-season floor",
         kind="pct", default=0.9, min=0.05, max=1,
         help="Forecast is never below this share of the store's benchmark rate (seasonally adjusted), "
              "so lines starved of supply do not vanish. With selling-week history on, the benchmark is "
              "June-July's typical week; otherwise the Apr-Jul average."),
    dict(key="forward_demand_lift", group="Demand and goal",
         label="Selling lift expected after this order lands (x recent selling rate)", kind="number",
         default=1.0, min=0.5, max=3.0,
         help="Josh 12/14: rates come from recent weeks, so an order that lands in a busier season is sized "
              "too small. Every routine store x SKU weekly rate is multiplied by this before sizing. "
              "Last year late December sold about 1.8x and January about 2.7x a November week (non-holiday "
              "product), and holiday markdowns free space. Set it for holiday / January ship weeks and put "
              "it back to 1.0 after. Directed shipments are not changed."),
    dict(key="peak_seasonal_index", group="Demand and goal",
         label="Normal selling by month, as a share of a June-July week", kind="map_pct",
         default=PEAK_SEASONAL_INDEX, min=0, max=2,
         key_labels={str(i): m for i, m in enumerate(
             ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)},
         help="How much a store x SKU normally sells in each month compared with its typical June-July "
              "week (measured 11/24 on the same stores and SKUs, Dec 2025 - Nov 2026, Mother's Day week "
              "left out of May). The benchmark floor = floor share x the line's June-July typical week x "
              "this month's value. Example: 10 a week in June-July, November 65%, floor share 50% -> the "
              "forecast is never below 3.25 a week."),
    dict(key="weekly_wholesale_target", group="Demand and goal",
         label="Weekly wholesale shipped target (floor)", kind="money", default=1200000, min=0, max=5000000,
         help="Leadership 11/24: ship at least this much wholesale each week; the engine picks the best orders to "
              "get there. First it releases orders held below one full cart (highest priority first, each store's "
              "own demand), then tops up shipping stores' lines still short of demand. Never past a line's demand "
              "or the available supply; do-not-ship, store rules and exclusions still block. 0 = ship need only."),
    dict(key="stockout_recovery", group="Demand and goal",
         label="Plan sold-out products at their normal rate", kind="bool", default=True,
         help="Jason's review 11/24 (Madison's Climb-itt accessories). A product that sold most of its "
              "last delivery, has sold nothing for 4 weeks, shows no stock in DTS and has nothing on a "
              "truck is out of stock, not dead: plan it at its June-July typical week x this month's "
              "seasonal index instead of the reduced starved-line floor. Off = the floor only."),
    dict(key="stockout_recovery_min_sellthrough", group="Demand and goal",
         label="Share of the last delivery that must have sold to count as sold out", kind="pct",
         default=0.6, min=0.3, max=1.0,
         help="60% = the share of a delivery that normally ever sells (lot-age calibration 11/20)."),
    dict(key="onhand_check", group="Demand and goal",
         label="When DTS shows stock the deliveries say is gone and nothing sells", kind="choice",
         default="cap", choices=["cap", "flag", "off"],
         choice_labels={"cap": "Cap the line and list it for a DSM shelf check",
                        "flag": "List it for a shelf check, ship the full quantity",
                        "off": "Ignore (size as an empty shelf)"},
         help="Jason's review 11/24 (Racine H2O Bowl: DTS 31 on hand, no sales for 3 weeks, planned 144). "
              "Applies when DTS shows at least a week of stock, deliveries less sales say less than half "
              "of it can be there, and the reporting store sold none in 2 weeks."),
    dict(key="onhand_check_cap_weeks", group="Demand and goal",
         label="Weeks of selling a shelf-check line may ship", kind="number", default=2, min=0.5, max=8,
         help="Used when the shelf-check setting is Cap. At least one tray always ships."),
    dict(key="conversion_gate_mode", group="Demand and goal",
         label="What a weak 13-week result does", kind="choice", default="flag_only",
         choices=["flag_only", "enforce"],
         choice_labels={"flag_only": "Flag only: ship the full quantity and report it",
                        "enforce": "Enforce: stop below the stop line, reduce in the review band"},
         help="Josh 11/24 (Jason's review): flag only at launch. Do-not-ship, store rules, variety bans, "
              "approved exclusions and the due test still block in either mode."),
    dict(key="demand_history", group="Demand and goal",
         label="Measure demand over weeks the product could sell (13 months)", kind="bool", default=True,
         help="On (CEO review 11/24): rates count only weeks after the product reached the store, while "
              "the store reported and had stock; June-July typical week is the benchmark (another "
              "well-stocked period when June-July was short); Mother's Day measured separately; new "
              "stores and SKUs sized from comparable stores until their own selling takes over. "
              "Off: calendar-week rates and the Apr-Jul peak window."),
    dict(key="peak_floor_require_starvation", group="Demand and goal",
         label="Peak floor only where the store was short of product", kind="bool", default=False,
         help="On: the floor applies only when recent deliveries could not have covered that demand."),
    dict(key="excluded_families", group="Demand and goal", label="Product families left out of routine orders",
         kind="list", default=[],
         help="Comma separated. These families never ship through the routine engine "
              "(seasonal product ships through Promotions)."),
    # ── Inventory ───────────────────────────────────────────────────────────
    dict(key="freshness_days_by_family", group="Inventory in stores", label="Days product stays sellable, by family",
         kind="map_int", default={"_default": 90}, min=14, max=400,
         key_labels={"_default": "Any other family"},
         help="Stock older than this is assumed dumped and no longer counts as on hand."),
    dict(key="availability_grade_first", group="Inventory in stores",
         label="Availability grade to ship first", kind="int", default=3, min=0, max=9,
         help="Plants of this grade are picked before any other grade of the same product. Grade 3 = "
              "more mature plants and contract-grower stock. It changes which plants are picked, "
              "never how much a store is sent. 0 = no preference."),
    dict(key="prior_order_credit_weeks", group="Inventory in stores",
         label="Earlier orders count as shipped: how many ship weeks back", kind="number", default=2, min=0, max=12,
         help="Josh 12/07: every earlier order that is released, approved, or routed and not discarded counts "
              "as shipped, by store and exact product, until that store shows a delivery in the sales feed on "
              "or after the truck's ship date. A routed order still waiting for approval counts too. "
              "0 = the old rule: released orders only, for two days after the ship-week Monday."),
    dict(key="in_transit_low_factor", group="Inventory in stores", label="How much to trust estimated in-transit units",
         kind="pct", default=0.5, min=0, max=1,
         help="In-transit units whose store was estimated (not confirmed) count at this share."),
    dict(key="kit_ceramic_only_families", group="Inventory in stores", label="Families that ship in ceramic only",
         kind="list", default=["12cm"],
         help="Josh 11/24: no 12cm jute on hand, so every 12cm unit ships in its ceramic pot with the ceramic "
              "3M kit code. Families listed here never get a jute kit; the ceramic share below applies to "
              "the rest (17cm). Remove a family when its jute is back in stock."),
    dict(key="kit_split_ceramic_share", group="Inventory in stores", label="Ceramic share of 12cm and 17cm kits",
         kind="pct", default=0.5, min=0, max=1,
         help="When a plant can be kitted either way, this share goes ceramic and the rest jute."),
    # ── Learning and scenarios ──────────────────────────────────────────────
    dict(key="post_delivery_feedback", group="Learning and scenarios", label="Use measured shipment response",
         kind="choice", default="observe", choices=["off", "observe", "apply"],
         choice_labels={"off": "Off", "observe": "Measure and report only",
                        "apply": "Apply: shift a store's cadence by up to one week"},
         help="How the 7 to 28 day sales response after each delivery is used."),
    dict(key="scenario_max_multiplier", group="Learning and scenarios", label="Largest demand multiplier a scenario may apply",
         kind="number", default=3, min=1, max=10,
         help="An approved scenario can never multiply a store's demand by more than this."),
    dict(key="scenario_priority_boost_cap", group="Learning and scenarios", label="Largest priority boost a scenario may apply",
         kind="number", default=0.2, min=0, max=1,
         help="Caps how far a scenario can move a store up the allocation order (0 to 1 scale)."),
]
BY_KEY = {e["key"]: e for e in CATALOG}


def _num(v, e, what=""):
    if isinstance(v, bool) or v is None or (isinstance(v, str) and not v.strip()):
        raise ValueError(f"{what or e['label']}: enter a number")
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{what or e['label']}: '{v}' is not a number")
    if f != f or f in (float("inf"), float("-inf")):
        raise ValueError(f"{what or e['label']}: not a valid number")
    lo, hi = e.get("min"), e.get("max")
    if lo is not None and f < lo or hi is not None and f > hi:
        pct = e["kind"].endswith("pct")
        show = (lambda x: f"{x * 100:g}%") if pct else (lambda x: f"{x:g}")
        raise ValueError(f"{what or e['label']}: must be between {show(lo)} and {show(hi)}")
    return f


def validate(key: str, value):
    """Normalised value for `key`, or ValueError with a message a person can act on."""
    e = BY_KEY.get(key)
    if not e:
        raise ValueError(f"'{key}' cannot be edited from the Policies screen")
    k = e["kind"]
    if k == "int":
        f = _num(value, e)
        if not float(f).is_integer():
            raise ValueError(f"{e['label']}: must be a whole number")
        return int(f)
    if k in ("number", "money", "pct"):
        f = _num(value, e)
        return int(f) if k == "money" and float(f).is_integer() else round(f, 4)
    if k == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{e['label']}: must be on or off")
        return value
    if k == "choice":
        if value not in e["choices"]:
            raise ValueError(f"{e['label']}: must be one of {', '.join(e['choices'])}")
        return value
    if k == "list":
        if not isinstance(value, list) or any(not isinstance(x, str) for x in value):
            raise ValueError(f"{e['label']}: must be a list of names")
        out = []
        for x in value:
            x = x.strip()
            if x and x not in out:
                out.append(x)
        if any(len(x) > 80 for x in out) or len(out) > int(e.get("max_items", 60)):
            raise ValueError(f"{e['label']}: too long")
        return out
    if k in ("grade_int", "grade_pct", "map_int", "map_pct"):
        if not isinstance(value, dict):
            raise ValueError(f"{e['label']}: must be a set of values")
        grade = k.startswith("grade")
        whole = k.endswith("int")
        out = {}
        for name, v in value.items():
            name = str(name).strip()
            if not name or len(name) > 60:
                raise ValueError(f"{e['label']}: bad name '{name}'")
            if grade and name not in GRADES:
                raise ValueError(f"{e['label']}: '{name}' is not a store grade")
            if v is None or (isinstance(v, str) and not v.strip()):
                if e.get("allow_blank"):
                    continue
                raise ValueError(f"{e['label']}: {name} is blank")
            f = _num(v, e, f"{e['label']} ({name})")
            if whole and not float(f).is_integer():
                raise ValueError(f"{e['label']} ({name}): must be a whole number")
            out[name] = int(f) if whole else round(f, 4)
        if grade and not e.get("allow_blank") and set(out) != set(GRADES):
            raise ValueError(f"{e['label']}: every grade needs a value ({', '.join(GRADES)})")
        if not grade and not e.get("allow_blank"):
            need = set(e["default"]) if k == "map_pct" else {"_default"} & set(e["default"])
            missing = need - set(out)
            if missing:
                raise ValueError(f"{e['label']}: missing {', '.join(sorted(missing))}")
        if e.get("sum_to") is not None and abs(sum(out.values()) - e["sum_to"]) > 0.011:
            raise ValueError(f"{e['label']}: the parts must total {e['sum_to'] * 100:g}% "
                             f"(they total {sum(out.values()) * 100:g}%)")
        return out
    raise ValueError(f"{e['label']}: unsupported setting type")


def describe(rows: dict, history_by_key: dict | None = None) -> dict:
    """Catalog merged with the database rows ({key: row}). Returns {groups, advanced}."""
    history_by_key = history_by_key or {}
    groups, order = {}, []
    for e in CATALOG:
        row = rows.get(e["key"])
        item = {k: e[k] for k in ("key", "label", "help", "kind", "default") if k in e}
        for k in ("min", "max", "choices", "choice_labels", "key_labels", "allow_blank", "sum_to"):
            if k in e:
                item[k] = e[k]
        item["value"] = row["value"] if row else e["default"]
        item["is_default"] = row is None
        item["status"] = (row or {}).get("status")
        item["spec_ref"] = (row or {}).get("spec_ref")
        item["updated_at"] = (row or {}).get("updated_at")
        item["last_change"] = history_by_key.get(e["key"])
        if e["group"] not in groups:
            groups[e["group"]] = []
            order.append(e["group"])
        groups[e["group"]].append(item)
    advanced = [dict(r) for k, r in sorted(rows.items()) if k not in BY_KEY]
    return {"groups": [{"name": g, "settings": groups[g]} for g in order], "advanced": advanced,
            "grades": GRADES}
