"""Uptrend screen: which stocks get Bull/Bear reports. Deterministic code, no LLM, parameters in config `screen:`.

Uptrend: moving averages in bullish order, MA5 > MA20 > MA50, with 20-day average turnover ≥ `min_turnover_20d`. Analysis list = uptrend AI names + uptrend defensive names + `core_exempt` + current
holdings. off_theme names never enter. New buys must come from this list (Compliance).
"""
from __future__ import annotations

import pandas as pd

from .config import settings
from .sdk import SDK

SNAPSHOT_COLS = ["close", "r5", "r20", "r60", "r120", "vol20", "vol60", "vs_ma20", "vs_ma50", "vs_ma120",
                 "ma50_slope", "turnover_20d", "off_52w_high"]


def snapshot(sdk: SDK, codes: list[str] | None = None) -> pd.DataFrame:
    """One row per stock of standard indicators from adjusted daily bars known at the SDK's as-of."""
    cfg = settings()["screen"]
    uni = sdk.universe()
    if codes is not None:
        uni = uni[uni.code.isin(codes)]
    start = (sdk.as_of - pd.Timedelta(days=400)).strftime("%Y-%m-%d")
    bars = sdk.bars_many(list(uni.code), "1d", start=start)
    rows = []
    for code, g in bars.groupby("symbol"):
        c, v = g.close.reset_index(drop=True), g.volume.reset_index(drop=True)
        ma = {n: c.rolling(n).mean() for n in (cfg["ma_fast"], cfg["ma_short"], cfg["ma_mid"], 120)}
        ma50, k = ma[cfg["ma_mid"]], cfg["ma_slope_days"]
        ret = lambda n: c.iloc[-1] / c.iloc[-1 - n] - 1 if len(c) > n else None
        daily = c.pct_change()
        rows.append({
            "code": code, "last_date": g.ts.iloc[-1].strftime("%Y-%m-%d"), "n_bars": len(c),
            "close": c.iloc[-1], "r5": ret(5), "r20": ret(20), "r60": ret(60), "r120": ret(120),
            "vol20": daily.tail(20).std() * 252 ** 0.5, "vol60": daily.tail(60).std() * 252 ** 0.5,
            "vs_ma20": c.iloc[-1] / ma[cfg["ma_short"]].iloc[-1] - 1,
            "vs_ma50": c.iloc[-1] / ma50.iloc[-1] - 1,
            "vs_ma120": c.iloc[-1] / ma[120].iloc[-1] - 1 if len(c) >= 120 else None,
            "ma5_gt_ma20": bool(ma[cfg["ma_fast"]].iloc[-1] > ma[cfg["ma_short"]].iloc[-1]),
            "ma20_gt_ma50": bool(ma[cfg["ma_short"]].iloc[-1] > ma50.iloc[-1]),
            "ma50_slope": ma50.iloc[-1] / ma50.iloc[-1 - k] - 1 if len(c) > cfg["ma_mid"] + k else None,
            "turnover_20d": (c * v).tail(20).mean(),
            "off_52w_high": c.iloc[-1] / c.tail(250).max() - 1,
        })
    return uni.merge(pd.DataFrame(rows), on="code", how="left")


def screen(sdk: SDK, holdings: list[str] | None = None) -> pd.DataFrame:
    """snapshot() plus flags: uptrend, liquid, group, reason ('uptrend' / 'core_exempt' / 'holding' / 'liquid_ai' / '')."""
    cfg = settings()["screen"]
    s = snapshot(sdk)
    enough = s.n_bars.fillna(0) >= cfg["ma_mid"]
    s["uptrend"] = (enough & s.ma5_gt_ma20.fillna(False).astype(bool)
                    & s.ma20_gt_ma50.fillna(False).astype(bool))
    s["liquid"] = s.turnover_20d >= cfg["min_turnover_20d"]
    s["group"] = s.segment.map(lambda g: "off_theme" if g == "off_theme" else
                               "defensive" if g in cfg["defensive_segments"] else "ai")
    held, core = set(holdings or []), set(cfg["core_exempt"])

    def reason(r) -> str:
        if r.code in held:
            return "holding"
        if r.code in core:
            return "core_exempt"
        if r.group != "off_theme" and r.uptrend and r.liquid:
            return "uptrend"
        if cfg.get("include_liquid_ai") and r.group == "ai" and r.liquid:
            return "liquid_ai"
        return ""
    s["reason"] = s.apply(reason, axis=1)
    s["in_list"] = s.reason != ""
    return s


def analysis_list(sdk: SDK, holdings: list[str] | None = None) -> list[str]:
    s = screen(sdk, holdings)
    return list(s[s.in_list].code)
