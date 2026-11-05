from datetime import date, datetime, timedelta

import pandas as pd

from harness.fetch import _series, txo_day_stats
from harness.marketdb import MarketDB
from harness.sdk import SDK
from harness.signals import market_sentiment, snapshot


def _opt_rows(day: str, exp: str, exp_day: str, strikes, call_oi, put_oi, call_settle, put_settle, session="一般"):
    rows = []
    for k, co, po, cs, ps in zip(strikes, call_oi, put_oi, call_settle, put_settle):
        for cp, oi, st in (("買權", co, cs), ("賣權", po, ps)):
            rows.append({"交易日期": day, "契約": "TXO", "到期月份(週別)": exp, "履約價": str(k), "買賣權": cp,
                         "成交量": "10", "結算價": str(st), "未沖銷契約數": str(oi), "交易時段": session,
                         "契約到期日": exp_day})
    return rows


def test_txo_day_stats_walls_pain_and_forward():
    strikes = [9800, 9900, 10000, 10100, 10200]
    rows = _opt_rows("2026/11/02", "202611", "20261118", strikes, [10, 20, 50, 300, 80], [200, 90, 60, 10, 5],
                     [230, 150, 80, 35, 12], [28, 48, 80, 135, 212])
    rows += _opt_rows("2026/11/02", "202611W1", "20261104", strikes, [1000] * 5, [1] * 5, [1] * 5, [1] * 5)
    rows += _opt_rows("2026/11/02", "202610", "20261102", strikes, [0] * 5, [999] * 5, [0] * 5, [0] * 5)  # expired
    rows += _opt_rows("2026/11/02", "202611", "20261118", strikes, [0] * 5, [0] * 5, ["-"] * 5, ["-"] * 5, "盤後")
    s = txo_day_stats(pd.DataFrame(rows), date(2026, 11, 2))
    assert s["near_expiry"] == 20261118 and s["near_dte"] == 16
    assert s["call_wall"] == 10100 and s["put_wall"] == 9800
    assert s["atm_strike"] == 10000 and s["synthetic_fwd"] == 10000 and s["atm_straddle"] == 160
    assert 9800 <= s["max_pain"] <= 10200
    # OI ratio counts only contracts still live after the day; volume counts both sessions
    assert s["call_oi"] == 460 + 5000 and s["put_oi"] == 365 + 5
    assert s["call_vol"] == 10 * 5 * 4 and s["pcr_vol"] == 100.0
    assert 0 < s["iv_atm_pct"] < 100


def test_market_sentiment_and_stock_margin(tmp_path):
    db = tmp_path / "m.duckdb"
    m = MarketDB(db)
    days = pd.bdate_range("2026-08-03", "2026-10-30")
    m.upsert_bars(pd.DataFrame({"symbol": "TAIEX", "tf": "1d", "ts": days, "open": 1.0, "high": 1.0, "low": 1.0,
                                "close": [20000 - 20 * i for i in range(len(days))], "volume": 1.0,
                                "avail_at": days + timedelta(hours=14, minutes=30), "source": "finmind"}))
    rows, stock, opt, inst = [], [], [], []
    for i, d in enumerate(days):
        av = d + timedelta(hours=21, minutes=30)
        for sym, base in (("TWSE", 3000e8), ("TPEX", 1000e8)):
            rows.append({"symbol": sym, "date": d, "avail_at": av, "margin_bal_value": base * (1 - 0.003 * i),
                         "margin_bal_lots": 1e6, "short_bal_lots": 2e4})
        stock.append({"symbol": "2330", "date": d, "avail_at": av, "margin_bal": 1000 - i, "margin_limit": 10000,
                      "short_bal": 50})
        opt.append({"symbol": "TXO", "date": d, "avail_at": d + timedelta(hours=15, minutes=30), "pcr_oi": 60 + i,
                    "pcr_vol": 90.0, "iv_atm_pct": 30 - 0.1 * i, "synthetic_fwd": 20000.0, "put_wall": 19000.0,
                    "call_wall": 21000.0, "max_pain": 20000.0})
        inst.append({"symbol": "TXO", "date": d, "avail_at": d + timedelta(hours=15, minutes=30),
                     "foreign_call_oi_net_amt": 1e8 * i, "foreign_put_oi_net_amt": -5e7})
    m.upsert_series(_series(rows, "margin_mkt", "twse"))
    m.upsert_series(_series(stock, "margin", "twse"))
    m.upsert_series(_series(opt, "txo", "taifex"))
    m.upsert_series(_series(inst, "txo_inst", "taifex"))
    m.conn.close()

    sdk = SDK(str(db), "2026-10-30T20:00:00+08:00", str(tmp_path), str(tmp_path / "s.yaml"), str(tmp_path / "u.csv"))
    out = market_sentiment(sdk)
    mg, o, p = out["margin"], out["options"], out["options_institutional"]
    assert mg["date"] == "2026-10-29"                      # 10-30 margin is published at 21:30, after as-of
    assert mg["chg_20d_pct"] < 0 and mg["taiex_20d_pct"] < 0 and mg["short_margin_ratio_pct"] == 2.0
    assert o["date"] == "2026-10-30" and o["pcr_oi_pctile"] == 100.0 and o["put_wall_vs_fwd_pct"] == -5.0
    assert p["foreign_put_oi_net_e8"] == -0.5 and p["foreign_call_oi_net_chg_5d_e8"] == 5.0

    snap = snapshot(sdk, ["2330"]).set_index("code").loc["2330"]
    assert snap["margin_date"] == "2026-10-29" and snap["margin_chg_5d_pct"] < 0
    assert snap["short_margin_ratio_pct"] == round(50 / snap["margin_bal_lots"] * 100, 2)
