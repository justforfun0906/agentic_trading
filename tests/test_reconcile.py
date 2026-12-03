from harness.workflows import current_weights, reconcile


def _port(*ws):
    return {"holdings": [{"ticker": t, "sleeve": "core", "target_weight": w} for t, w in ws], "cash_target": 0.2}


def test_unfilled_sell_is_flagged_and_restored():
    port = _port(("2330", 0.2), ("2412", 0.05))
    fixed, items = reconcile(port, {"2330": 0.21, "2412": 0.05, "3231": 0.0146})
    assert [i["scope"] for i in items] == ["3231"]
    assert {x["ticker"] for x in fixed["holdings"]} == {"2330", "2412", "3231"}
    assert abs(fixed["cash_target"] - (1 - 0.2 - 0.05 - 0.0146)) < 1e-9


def test_unfilled_buy_is_dropped():
    port = _port(("2330", 0.2), ("2454", 0.05))
    fixed, items = reconcile(port, {"2330": 0.2})
    assert [i["scope"] for i in items] == ["2454"]
    assert [x["ticker"] for x in fixed["holdings"]] == ["2330"]


def test_in_sync_or_no_book():
    port = _port(("2330", 0.2))
    assert reconcile(port, None) == (port, [])
    assert reconcile(port, {"2330": 0.2}) == (port, [])
    assert current_weights(port, None) == {"2330": 0.2}
    assert current_weights(port, {"2330": 0.19}) == {"2330": 0.19}
