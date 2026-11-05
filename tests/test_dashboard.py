from harness import dashboard


def _snap(showing: str, curve: int) -> dict:
    weights = [{"ticker": t, "name": n, "sleeve": sl, "weight": w, "target": (w + 0.01 if showing == "holdings" else None)}
               for t, n, sl, w in [("2330", "台積電", "core", 0.20), ("2317", "鴻海", "satellite", 0.09),
                                   ("2882", "國泰金", "defensive", 0.05)]]
    return {"as_of": "2026-10-28T10:00:00+08:00", "last_close": "2026-10-27", "nav": 1.01e9, "cash": 6.6e8,
            "source": "DataPack", "notes": [], "return": 0.01, "taiex_return": 0.004 if curve > 1 else None,
            "mdd": -0.002, "curve": [{"date": f"2026-10-2{i + 2}", "nav": 1e9 + i * 5e6, "taiex": 23000 + i * 40}
                                     for i in range(curve)],
            "showing": showing, "weights": weights,
            "sleeves": {"core": 0.20, "satellite": 0.09, "defensive": 0.05}, "cash_weight": 0.66,
            "checks": [("持股 20–30 檔", False, "3 檔"), ("現金 0–25%", False, "66.0%")],
            "pending": {"trade_date": "2026-10-28", "file": "x.json", "posture": "increase",
                        "orders": {"BUY": 3, "SELL": 0}}}


def test_render_target_and_holdings_states(tmp_path):
    for showing, curve in (("target", 0), ("holdings", 4)):
        s = _snap(showing, curve)
        p = dashboard.render(s, tmp_path / f"{showing}.png")
        assert p.stat().st_size > 10_000
        t = dashboard.text(s)
        assert "持股 20–30 檔（3 檔）" in t and ("目標權重" in t) == (showing == "target")
