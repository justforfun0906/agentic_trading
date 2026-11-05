from datetime import datetime

from harness import fundsite
from harness.dplan import Book
from harness.dplan_build import FEE, TAX


def test_session_phases():
    at = lambda s: datetime.fromisoformat(s + "+08:00")   # noqa: E731
    assert fundsite.session(at("2026-10-27T08:30:00")) == ("2026-10-22", "pre")       # 10-23, 10-26 closed
    assert fundsite.session(at("2026-10-27T09:00:00")) == ("2026-10-27", "open")
    assert fundsite.session(at("2026-10-27T13:29:00")) == ("2026-10-27", "open")
    assert fundsite.session(at("2026-10-27T20:00:00")) == ("2026-10-27", "closed")
    assert fundsite.session(at("2026-10-31T11:00:00")) == ("2026-10-30", "closed")     # Saturday


def test_live_book_fills_at_vwap_and_reconciles(monkeypatch):
    start = Book("T", "2026-10-27", 1_000_000.0, 900_000.0, {"A": 1000}, {"A": 100.0, "B": 50.0})
    plan = {"trade_date": "2026-10-27", "orders": [{"ticker": "A", "side": "SELL", "shares": 1000},
                                                   {"ticker": "B", "side": "BUY", "shares": 2000}]}
    monkeypatch.setattr(fundsite, "_plan", lambda d: plan)
    monkeypatch.setattr(fundsite, "load_datapack", lambda d: None)
    monkeypatch.setattr(fundsite, "book_from", lambda *a: (start, []))
    q = {"A": {"date": "2026-10-27", "last": 102.0, "vwap": 101.0},
         "B": {"date": "2026-10-27", "last": 51.0, "vwap": 50.0}}
    b = fundsite.live_book(None, "2026-10-27", "open", q)
    cash = 900_000 + 1000 * 101 * (1 - FEE - TAX) - 2000 * 50 * (1 + FEE)
    assert abs(b["cash"] - cash) < 1e-6
    assert abs(b["nav"] - (cash + 2000 * 51)) < 1e-6
    rows = {r["ticker"]: r for r in b["rows"]}
    assert rows["A"]["shares"] == 0 and rows["B"]["shares"] == 2000
    assert abs(rows["A"]["pnl"] - 1000 * (101 - 100)) < 1e-9 and abs(rows["B"]["pnl"] - 2000 * (51 - 50)) < 1e-9
    assert abs(sum(r["pnl"] for r in b["rows"]) - b["fees"] - (b["nav"] - b["start_nav"])) < 1e-6


def test_realised_and_clean():
    curve = [{"date": f"d{i}", "nav": n, "taiex": t} for i, (n, t) in
             enumerate([(100, 100), (102, 101), (99, 100), (101, 102), (103, 103), (104, 102)])]
    r = fundsite.realised(curve)
    assert r["days"] == 5 and abs(r["ret"] - 0.04) < 1e-12 and abs(r["mdd"] - (99 / 102 - 1)) < 1e-12
    assert r["sharpe"] is not None and r["ir"] is not None
    assert fundsite._clean({"x": float("nan"), "y": [1.23456789]}) == {"x": None, "y": [1.234568]}
    assert fundsite.realised(curve[:1]) == {"days": 0}
