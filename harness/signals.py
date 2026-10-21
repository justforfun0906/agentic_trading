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
