import json

import pandas as pd

from harness import ledger


class Sdk:
    """60m bars for 2026-12-01 (VWAP source), daily closes for the T-1 valuation."""
    def bars_many(self, codes, tf, start, end, adjusted):
        if tf == "60m":
            rows = [("A", "2026-12-01 09:00", 100, 100, 100, 1000), ("A", "2026-12-01 10:00", 110, 110, 110, 3000)]
            return pd.DataFrame([r for r in rows if r[0] in codes],
                                columns=["symbol", "ts", "high", "low", "close", "volume"]).assign(ts=lambda d: pd.to_datetime(d.ts))
        if tf == "1d" and start == end:   # a day's bar (hlc3 fallback)
            return pd.DataFrame([("B", pd.Timestamp(start), 60.0, 40.0, 50.0)], columns=["symbol", "ts", "high", "low", "close"]) \
                if "B" in codes else pd.DataFrame()
        return pd.DataFrame({"symbol": codes, "close": [120.0] * len(codes), "ts": [pd.Timestamp(end)] * len(codes)})


def _setup(tmp_path, monkeypatch, seed: dict | None):
    cfg = {"team_id": "TEAM_X", "paths": {"dplan_dir": str(tmp_path / "dplan")}, "ops": {"prelim_start": "2026-10-26"}}
    monkeypatch.setattr(ledger, "settings", lambda: cfg)
    monkeypatch.setattr(ledger, "ROOT", tmp_path)
    monkeypatch.setattr(ledger, "SEED", tmp_path / "book" / "seed.json")
    (tmp_path / "dplan").mkdir()
    if seed:
        (tmp_path / "book").mkdir()
        (tmp_path / "book" / "seed.json").write_text(json.dumps(seed))


def test_fills_at_the_days_vwap(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, {"trade_date": "2026-11-27", "source": "seed", "cash": 1_000_000.0,
                                   "holdings": {"B": 2000}, "official_close_nav": {"2026-11-26": 1.0}})
    plan = {"orders": [{"ticker": "A", "side": "BUY", "shares": 1000}, {"ticker": "B", "side": "SELL", "shares": 5000}]}
    (tmp_path / "dplan" / "D-Plan_TEAM_X_2026-12-01.json").write_text(json.dumps(plan))
    (tmp_path / "dplan" / "D-Plan_TEAM_X_2026-11-20.json").write_text(json.dumps(plan))   # before the seed: ignored
    pos = ledger.position(Sdk(), "2026-12-02")
    vwap_a = (100 * 1000 + 110 * 3000) / 4000                  # 60m typical price × volume
    vwap_b = (60 + 40 + 50) / 3                                # no 60m bars: daily hlc3
    assert pos.holdings == {"A": 1000}                         # never sells more than held (2000, not 5000)
    cash = 1_000_000 - 1000 * vwap_a * (1 + ledger.FEE) + 2000 * vwap_b * (1 - ledger.FEE - ledger.TAX)
    assert abs(pos.cash - cash) < 1e-6
    assert {f["src"] for f in pos.fills} == {"60m", "hlc3"} and pos.applied == ["2026-12-01"]
    assert ledger.position(Sdk(), "2026-12-01").holdings == {"B": 2000}   # a plan's own day is not filled yet
    assert ledger.official_close_nav("2026-11-26") == 1.0


def test_fugle_vwap_wins(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, {"trade_date": "2026-11-27", "source": "seed", "cash": 1_000_000.0, "holdings": {}})
    days = tmp_path / "data" / "fundsite" / "days"
    days.mkdir(parents=True)
    days.joinpath("2026-12-01.json").write_text(json.dumps({"px": {
        "A": {"last": 107, "vwap": 106.5, "vwap_src": "fugle"}, "B": {"last": 50, "vwap": 50, "vwap_src": "estimate"}}}))
    px = ledger.vwaps(Sdk(), "2026-12-01", ["A", "B"])
    assert px["A"] == (106.5, "fugle") and px["B"][1] == "hlc3"


def test_no_seed_starts_from_cash(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, None)
    monkeypatch.setattr(ledger, "make_seed", lambda force=False: None)
    pos = ledger.position(Sdk(), "2026-10-27")
    assert pos.cash == ledger.START_CASH and pos.holdings == {}
