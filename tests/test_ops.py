from datetime import datetime

from harness import ops
from harness.config import TPE


def t(s):
    return datetime.fromisoformat(s).replace(tzinfo=TPE)


def test_window_opens_the_calendar_day_before():
    # Monday 10-26: the window opens Sunday 19:30 and closes Monday 08:55 (rules: 前一日 19:30 ~ 當日 08:55)
    assert ops.trade_date_for(t("2026-10-25T20:00")) == "2026-10-26"
    assert ops.in_window(t("2026-10-25T19:30"), "2026-10-26")
    assert not ops.in_window(t("2026-10-25T19:29"), "2026-10-26")
    assert ops.in_window(t("2026-10-26T08:54"), "2026-10-26")
    assert not ops.in_window(t("2026-10-26T08:55"), "2026-10-26")
    # Friday evening is for Monday, outside Monday's window: Run A does nothing then
    assert ops.trade_date_for(t("2026-10-23T20:00")) == "2026-10-26"
    assert not ops.in_window(t("2026-10-23T20:00"), "2026-10-26")
    # Run B on a trade-date morning is for that same day
    assert ops.trade_date_for(t("2026-10-27T05:30")) == "2026-10-27"


def test_prev_weekday():
    assert ops.prev_weekday("2026-10-26") == "2026-10-23"
    assert ops.prev_weekday("2026-10-27") == "2026-10-26"


def test_updated_portfolio():
    from harness.workflows import updated_portfolio
    port = {"holdings": [{"ticker": "2330", "sleeve": "core", "target_weight": 0.2, "thesis": {"why_hold": "x"}},
                         {"ticker": "2881", "sleeve": "defensive", "target_weight": 0.03, "thesis": {}}],
            "cash_target": 0.1, "rationale": "r"}
    dec = {"changes": [{"ticker": "2881", "action": "SELL_ALL"}, {"ticker": "2383", "action": "BUY", "sleeve": "satellite"}],
           "thesis_updates": [{"ticker": "2383", "thesis": {"why_hold": "y"}}], "rationale": "new"}
    out = updated_portfolio(port, {"2330": 0.22, "2881": 0.0, "2383": 0.04}, dec)
    assert [h["ticker"] for h in out["holdings"]] == ["2330", "2383"]
    assert out["holdings"][0]["thesis"] == {"why_hold": "x"} and out["holdings"][1]["thesis"] == {"why_hold": "y"}
    assert abs(out["cash_target"] - 0.74) < 1e-9 and out["rationale"] == "new"


def test_projected_book_from_starting_account(tmp_path, monkeypatch):
    import json

    import pandas as pd

    from harness import dplan_build
    cfg = {"team_id": "TEAM_X", "paths": {"dplan_dir": str(tmp_path / "dplan")}, "ops": {"prelim_start": "2026-10-26"}}
    monkeypatch.setattr(dplan_build, "settings", lambda: cfg)
    monkeypatch.setattr(dplan_build.dp_mod, "DIR", tmp_path / "dp")
    (tmp_path / "dplan").mkdir()
    orders = [{"ticker": "2330", "side": "BUY", "shares": 1000}]
    (tmp_path / "dplan" / "D-Plan_TEAM_X_2026-10-26.json").write_text(json.dumps({"orders": orders}))
    (tmp_path / "dplan" / "D-Plan_TEAM_X_2026-10-22.json").write_text(json.dumps({"orders": orders * 5}))  # dry run

    class Sdk:
        def bars_many(self, codes, tf, start, end, adjusted):
            return pd.DataFrame({"symbol": codes, "close": [1000.0] * len(codes), "ts": [pd.Timestamp(end)] * len(codes)})

    book, note = dplan_build.projected_book(Sdk(), "2026-10-27")
    assert book.holdings == {"2330": 1000}
    assert abs(book.cash - (1e9 - 1e6 * 1.001425)) < 1e-3 and abs(book.nav - (book.cash + 1e6)) < 1e-3
    assert "starting book" in note and "2026-10-26" in note
    assert dplan_build.projected_book(Sdk(), "2026-10-26") is None   # first day: nothing to project
