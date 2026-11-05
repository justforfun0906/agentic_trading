from harness.workflows import reconcile


def _port(*ws):
    return {"holdings": [{"ticker": t, "sleeve": "core", "target_weight": w} for t, w in ws], "cash_target": 0.2}


def test_unsubmitted_sell_is_flagged_and_restored():
    port = _port(("2330", 0.2), ("2412", 0.05))
    dp = {"holdings": [{"code": "2330", "shares": 1000, "tradable_weight": 0.21},
                       {"code": "2412", "shares": 1000, "tradable_weight": 0.05},
                       {"code": "3231", "shares": 80000, "tradable_weight": 0.0146}],
          "prev_day_orders": {"outcome": "none"}}
    fixed, items = reconcile(port, dp)
    assert [i["scope"] for i in items] == ["3231"]
    assert "none" in items[0]["reason"]
    assert {x["ticker"] for x in fixed["holdings"]} == {"2330", "2412", "3231"}
    assert abs(fixed["cash_target"] - (1 - 0.2 - 0.05 - 0.0146)) < 1e-9


def test_unfilled_buy_is_dropped():
    port = _port(("2330", 0.2), ("2454", 0.05))
    dp = {"holdings": [{"code": "2330", "shares": 1000, "tradable_weight": 0.2}]}
    fixed, items = reconcile(port, dp)
    assert [i["scope"] for i in items] == ["2454"]
    assert [x["ticker"] for x in fixed["holdings"]] == ["2330"]


def test_in_sync_or_no_datapack():
    port = _port(("2330", 0.2))
    assert reconcile(port, None) == (port, [])
    assert reconcile(port, {"holdings": [{"code": "2330", "shares": 1, "tradable_weight": 0.2}]}) == (port, [])
