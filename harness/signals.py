"""Chips, valuation and revenue per stock, as one snapshot row each (code, no LLM). Used by the fact book, the
Bull/Bear context and the `stock_signals` tool. Values come only from data knowable at the SDK's as-of."""
from __future__ import annotations

import pandas as pd

from .sdk import SDK

LOT = 1000


def snapshot(sdk: SDK, codes: list[str]) -> pd.DataFrame:
    out = {c: {"code": c} for c in codes}
    start = (sdk.as_of - pd.Timedelta(days=45)).strftime("%Y-%m-%d")
    inst = sdk.series("inst", codes, start=start)
    if not inst.empty:
        for c, g in inst.groupby("symbol"):
            w = g.pivot(index="date", columns="field", values="value").sort_index()
            for f in ("foreign_net", "trust_net", "total_net"):
                if f in w:
                    out[c][f"{f}_5d_lots"] = round(w[f].tail(5).sum() / LOT)
                    out[c][f"{f}_20d_lots"] = round(w[f].tail(20).sum() / LOT)
            if "foreign_net" in w:
                out[c]["foreign_buy_days_10d"] = int((w["foreign_net"].tail(10) > 0).sum())
            out[c]["inst_last_date"] = str(w.index[-1])[:10]
    val = sdk.series("valuation", codes, start=(sdk.as_of - pd.Timedelta(days=380)).strftime("%Y-%m-%d"))
    if not val.empty:
        for c, g in val.groupby("symbol"):
            w = g.pivot(index="date", columns="field", values="value").sort_index()
            last = w.iloc[-1]
            out[c]["valuation_date"] = str(w.index[-1])[:10]
            for f in ("per", "pbr", "dividend_yield"):
                if f in w and pd.notna(last.get(f)):
                    out[c][f] = float(last[f])
            if "per" in w and w["per"].notna().sum() > 60 and pd.notna(last.get("per")):
                out[c]["per_pctile_1y"] = round(float((w["per"].dropna() <= last["per"]).mean() * 100), 1)
    rev = sdk.series("revenue", codes, start=(sdk.as_of - pd.Timedelta(days=800)).strftime("%Y-%m-%d"))
    if not rev.empty:
        for c, g in rev.groupby("symbol"):
            w = g.pivot(index="date", columns="field", values="value").sort_index()
            r = w["revenue"].dropna() if "revenue" in w else pd.Series(dtype=float)
            if r.empty:
                continue
            idx = pd.to_datetime(pd.Series(r.index))
            r.index = idx
            m = r.index[-1]
            out[c]["revenue_month"] = m.strftime("%Y-%m")
            out[c]["revenue_e8"] = round(r.iloc[-1] / 1e8, 2)
            w.index = pd.to_datetime(w.index)
            official = w.loc[m] if m in w.index else pd.Series(dtype=float)
            prev_y = r.get(m - pd.DateOffset(years=1))
            if pd.notna(official.get("yoy_pct")):                     # MOPS figure for the latest month
                out[c]["revenue_yoy_pct"] = round(float(official["yoy_pct"]), 1)
            elif prev_y:
                out[c]["revenue_yoy_pct"] = round((r.iloc[-1] / prev_y - 1) * 100, 1)
            if pd.notna(official.get("mom_pct")):
                out[c]["revenue_mom_pct"] = round(float(official["mom_pct"]), 1)
            elif len(r) > 1:
                out[c]["revenue_mom_pct"] = round((r.iloc[-1] / r.iloc[-2] - 1) * 100, 1)
            if pd.notna(official.get("ytd_yoy_pct")):
                out[c]["revenue_ytd_yoy_pct"] = round(float(official["ytd_yoy_pct"]), 1)
            yoy3 = []
            for k in range(3):
                if len(r) > k:
                    cur = r.index[-1 - k]
                    py = r.get(cur - pd.DateOffset(years=1))
                    if py:
                        yoy3.append(r.iloc[-1 - k] / py - 1)
            if len(yoy3) == 3:
                out[c]["revenue_yoy_3m_avg_pct"] = round(sum(yoy3) / 3 * 100, 1)
    mg = sdk.series("margin", codes, ["margin_bal", "margin_limit", "short_bal"], start=start)
    if not mg.empty:
        for c, g in mg.groupby("symbol"):
            w = g.pivot(index="date", columns="field", values="value").sort_index()
            if "margin_bal" not in w or w["margin_bal"].dropna().empty:
                continue
            b = w["margin_bal"].dropna()
            out[c]["margin_date"] = str(b.index[-1])[:10]
            out[c]["margin_bal_lots"] = float(b.iloc[-1])
            for n in (5, 20):
                if len(b) > n and b.iloc[-1 - n] > 0:
                    out[c][f"margin_chg_{n}d_pct"] = round((b.iloc[-1] / b.iloc[-1 - n] - 1) * 100, 1)
            lim = w["margin_limit"].dropna() if "margin_limit" in w else pd.Series(dtype=float)
            if not lim.empty and lim.iloc[-1] > 0:
                out[c]["margin_util_pct"] = round(float(b.iloc[-1] / lim.iloc[-1] * 100), 2)
            sb = w["short_bal"].dropna() if "short_bal" in w else pd.Series(dtype=float)
            if not sb.empty and b.iloc[-1] > 0:
                out[c]["short_margin_ratio_pct"] = round(float(sb.iloc[-1] / b.iloc[-1] * 100), 2)   # 券資比
    from .cmoney import revisions
    rv = revisions(sdk, codes)      # empty unless estimates are uploaded and licensed
    for r in rv.to_dict("records"):
        out[r["code"]].update({k: v for k, v in r.items() if k != "code" and v is not None
                               and (not isinstance(v, float) or pd.notna(v))})
    held = sdk.etf_holdings()
    if not held.empty:
        for c in codes:
            h = held[held.code == c]
            out[c]["active_etfs_holding"] = int(h.etf.nunique())
            out[c]["active_etf_weight_max_pct"] = round(float(h.weight.max() * 100), 2) if not h.empty else 0.0
    return pd.DataFrame(out.values())


def etf_top15(sdk: SDK) -> dict[str, dict[str, float]]:
    """Each active ETF's top-15 individual TW stocks (4-digit codes; futures, ETFs and cash excluded)."""
    h = sdk.etf_holdings()
    if h.empty:
        return {}
    h = h[h.code.str.fullmatch(r"\d{4}")]
    return {e: dict(g.nlargest(15, "weight")[["code", "weight"]].itertuples(index=False, name=None))
            for e, g in h.groupby("etf") if len(g)}


def _pctile(s: pd.Series) -> float | None:
    s = s.dropna()
    return round(float((s <= s.iloc[-1]).mean() * 100), 1) if len(s) >= 10 else None


def market_sentiment(sdk: SDK, lookback_days: int = 120) -> dict:
    """Market-wide leverage and options positioning, for spotting washouts and rebounds (code, no LLM).

    margin: TWSE + TPEx 融資餘額 (NT$ 億) with 1/5/20-day changes, next to the TAIEX move over the same days.
    options: TXO put/call ratios (volume, OI) with 5/20-day averages and percentile, ATM implied vol (proxy from
    the near-month straddle) and its percentile, OI walls and max pain against the synthetic forward, and the
    foreign / dealer net OI in calls and puts (NT$ 億). Only data knowable at the SDK's as-of."""
    start = (sdk.as_of - pd.Timedelta(days=int(lookback_days * 1.5))).strftime("%Y-%m-%d")
    out: dict = {"as_of": sdk.as_of.isoformat()}
    ix = sdk.bars("TAIEX", "1d", start=start)["close"]
    ix.index = pd.to_datetime(ix.index).normalize()

    def index_chg(d0, d1):
        a, b = ix[ix.index <= pd.Timestamp(d0)], ix[ix.index <= pd.Timestamp(d1)]
        return round(float(b.iloc[-1] / a.iloc[-1] - 1) * 100, 2) if len(a) and len(b) else None

    mk = sdk.series("margin_mkt", None, ["margin_bal_value", "short_bal_lots", "margin_bal_lots"], start=start)
    if not mk.empty:
        w = mk.pivot_table(index="date", columns=["field"], values="value", aggfunc="sum").sort_index()
        n_mkts = mk.groupby("date").symbol.nunique()
        w = w[n_mkts.reindex(w.index) == n_mkts.max()]          # only days with both markets
        v = w["margin_bal_value"] / 1e8
        m = {"date": str(v.index[-1])[:10], "margin_bal_e8": round(float(v.iloc[-1]), 1), "days_of_history": len(v)}
        for n in (1, 5, 20):
            if len(v) > n:
                m[f"chg_{n}d_pct"] = round(float(v.iloc[-1] / v.iloc[-1 - n] - 1) * 100, 2)
                m[f"chg_{n}d_e8"] = round(float(v.iloc[-1] - v.iloc[-1 - n]), 1)
                m[f"taiex_{n}d_pct"] = index_chg(v.index[-1 - n], v.index[-1])
        if len(v) >= 20:
            m["off_20d_high_pct"] = round(float(v.iloc[-1] / v.tail(20).max() - 1) * 100, 2)
        m["pctile_in_history"] = _pctile(v)
        if "short_bal_lots" in w and "margin_bal_lots" in w and w["margin_bal_lots"].iloc[-1] > 0:
            m["short_margin_ratio_pct"] = round(float(w["short_bal_lots"].iloc[-1] / w["margin_bal_lots"].iloc[-1] * 100), 2)
        m["last_5d_e8"] = {str(k)[:10]: round(float(x), 1) for k, x in v.tail(5).items()}
        out["margin"] = m
    tx = sdk.series("txo", ["TXO"], start=start)
    if not tx.empty:
        w = tx.pivot(index="date", columns="field", values="value").sort_index()
        last = w.iloc[-1]
        o = {"date": str(w.index[-1])[:10], "days_of_history": len(w)}
        for f in ("pcr_oi", "pcr_vol", "iv_atm_pct"):
            if f in w and pd.notna(last.get(f)):
                o[f] = float(last[f])
                o[f"{f}_avg5"] = round(float(w[f].tail(5).mean()), 2)
                o[f"{f}_avg20"] = round(float(w[f].tail(20).mean()), 2)
                o[f"{f}_pctile"] = _pctile(w[f])
                if len(w) > 5:
                    o[f"{f}_chg_5d"] = round(float(last[f] - w[f].iloc[-6]), 2)
        for f in ("synthetic_fwd", "call_wall", "put_wall", "max_pain", "near_expiry", "near_dte", "implied_move_pct"):
            if f in w and pd.notna(last.get(f)):
                o[f] = float(last[f])
        fwd = last.get("synthetic_fwd")
        if pd.notna(fwd) and fwd:
            for f in ("call_wall", "put_wall", "max_pain"):
                if pd.notna(last.get(f)):
                    o[f"{f}_vs_fwd_pct"] = round(float(last[f] / fwd - 1) * 100, 2)
        out["options"] = o
    ti = sdk.series("txo_inst", ["TXO"], start=start)
    if not ti.empty:
        w = ti.pivot(index="date", columns="field", values="value").sort_index()
        last = w.iloc[-1]
        p = {"date": str(w.index[-1])[:10]}
        for who in ("foreign", "dealer"):
            for cp in ("call", "put"):
                f = f"{who}_{cp}_oi_net_amt"
                if f in w and pd.notna(last.get(f)):
                    p[f"{who}_{cp}_oi_net_e8"] = round(float(last[f]) / 1e8, 2)
                    if len(w) > 5:
                        p[f"{who}_{cp}_oi_net_chg_5d_e8"] = round(float(last[f] - w[f].iloc[-6]) / 1e8, 2)
                f = f"{who}_{cp}_oi_net"
                if f in w and pd.notna(last.get(f)):
                    p[f"{who}_{cp}_oi_net_lots"] = float(last[f])
        out["options_institutional"] = p
    out["reading_guide"] = READING_GUIDE
    return out


READING_GUIDE = (
    "常見解讀（僅供參考，結論由你依證據判斷）："
    "1) 融資餘額在指數下跌時快速減少（例如 5 日 -3% 以上、20 日 -8% 以上、離 20 日高點很遠）＝ 融資斷頭/籌碼清洗，散戶槓桿出清後較容易反彈；"
    "指數反彈但融資同步大增 ＝ 散戶追價，反彈品質較差。2) 券資比高 ＝ 潛在軋空買盤。"
    "3) 台股慣例：P/C OI 比（pcr_oi）高 ＝ 賣權賣方（法人）多，視為下方支撐；pcr_oi 從低檔回升常伴隨止跌。pcr_vol 短線急升 ＝ 避險恐慌。"
    "4) iv_atm_pct（近月 ATM 隱含波動率代理值，近似台指 VIX）處於高百分位後回落 ＝ 恐慌退潮，常見於反彈初期。"
    "5) put_wall（賣權最大 OI 履約價）常被視為支撐、call_wall 為壓力；max_pain 是結算前價格容易靠攏的位置。"
    "6) 外資買權淨 OI 金額增加、賣權淨 OI 金額減少 ＝ 外資選擇權部位偏多，反之偏空。")
