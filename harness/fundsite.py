"""Public fund dashboard on GitHub Pages: a code-computed JSON snapshot of the book, published next to a static page.

  python -m harness.fundsite build     # write the JSON locally and print a summary
  python -m harness.fundsite publish   # build, copy into the Pages repo, commit and push (cron: every 10 min in session)

Live model for trading day T (the latest session that has opened):
  start book  = the book Run A used for T (DataPack, else the projection), valued at the T-1 closes
  fills       = T's D-Plan orders at the day's VWAP (Fugle `avgPrice`; the contest fills at the T-day VWAP),
                with fees and the sell tax
  mark        = shares × last trade (Fugle; TWSE MIS as fallback)
After the close the day is frozen to `data/fundsite/days/<T>.json`; the next DataPack's account replaces it as the
official close when it arrives. Read-only: nothing here writes to the market DB or decides anything.

Only public data is published (exchange prices and filings, our own book and D-Plans). Vendor data (Bloomberg,
CMoney) never is: the SDK already filters it unless licensed, and nothing here reads it. Tomorrow's orders stay
private until the session opens unless config `site.reveal_pending` is true.
"""
from __future__ import annotations

import argparse
import json
import logging
import shutil
import subprocess
import time
from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import requests

from . import compliance
from .config import ROOT, TPE, env, iso, settings, universe
from .dashboard import SLEEVES, START_NAV, _dplans, _sdk
from .dplan_build import FEE, TAX, book_from, is_trading_day, load_datapack, next_trade_date

log = logging.getLogger(__name__)

STATE = ROOT / "data" / "fundsite"
OPEN, CLOSE, FINAL = (9, 0), (13, 30), (13, 35)       # session; quotes are final a few minutes after the close
BETA_DAYS, LOOKBACK = 120, 400                       # calendar days of daily bars for risk / indicators
INDEX = {"TAIEX": "IX0001", "TPEx": "IX0043"}
GLOBAL = [("^SOX", "費城半導體"), ("^NDX", "那斯達克100"), ("^GSPC", "S&P 500"), ("NVDA", "NVIDIA"),
          ("TSM", "台積電 ADR"), ("^VIX", "VIX"), ("^TNX", "美債10年殖利率"), ("TWD=X", "美元/台幣")]
SEG_ZH = {"foundry_wafers": "晶圓代工", "ic_design_asic_ip": "IC 設計 / ASIC", "packaging_test": "封裝測試",
          "semi_equipment_materials": "半導體設備材料", "memory_storage": "記憶體", "ai_servers_odm": "AI 伺服器 ODM",
          "thermal_power_electrical": "散熱電源", "pcb_ccl_substrates": "PCB / CCL / 載板",
          "networking_optical_connectors": "網通光通訊", "other_tech": "其他科技", "ballast_financials": "金融",
          "ballast_telecom_staples": "電信民生", "off_theme": "非主題", "unknown": "未分類"}
DEFENSIVE = {"ballast_financials", "ballast_telecom_staples"}


def site_cfg() -> dict:
    return {"repo": "justforfun0906.github.io", "subdir": "fund", "push": True, "reveal_pending": False,
            "fund_name": "主動AI供應鏈動能輪動", **(settings().get("site") or {})}


# --- quotes ----------------------------------------------------------------------------------------------
def _fugle_quotes(symbols: list[str]) -> dict[str, dict]:
    """Per-symbol intraday quotes (the snapshot endpoint is not on our plan), throttled to the plan's rate."""
    if not env("FUGLE_API_KEY", required=False):
        return {}
    from fugle_marketdata import RestClient
    client = RestClient(api_key=env("FUGLE_API_KEY")).stock
    pause = 60 / settings()["data"].get("fugle", {}).get("requests_per_minute", 55)
    out = {}
    for s in symbols:
        try:
            q = client.intraday.quote(symbol=s)
            if isinstance(q, dict) and q.get("symbol"):
                last = q.get("lastPrice") or q.get("closePrice")
                out[s] = {"date": q.get("date"), "last": last, "vwap": q.get("avgPrice"),
                          "prev": q.get("previousClose") or q.get("referencePrice"),
                          "open": q.get("openPrice"), "high": q.get("highPrice"), "low": q.get("lowPrice"),
                          "volume": (q.get("total") or {}).get("tradeVolume"),
                          "time": (q.get("lastUpdated") or 0) / 1e6 or None}
        except Exception as e:
            log.warning("fugle quote %s: %s", s, e)
        time.sleep(pause)
    return out


def _mis_quotes(codes: list[str], market: dict[str, str]) -> dict[str, dict]:
    """TWSE MIS (one request, ~5 s delay, no VWAP): last trade, else the best bid, else the previous close."""
    if not codes:
        return {}
    ex = "|".join(f"{'otc' if market.get(c) == 'tpex' else 'tse'}_{c}.tw" for c in codes)
    try:
        r = requests.get("https://mis.twse.com.tw/stock/api/getStockInfo.jsp",
                         params={"ex_ch": ex, "json": 1, "delay": 0}, timeout=10,
                         headers={"User-Agent": "Mozilla/5.0"})
        rows = r.json().get("msgArray", [])
    except Exception as e:
        log.warning("MIS quotes: %s", e)
        return {}

    def num(x):
        try:
            return float(str(x).split("_")[0])
        except ValueError:
            return None
    out = {}
    for m in rows:
        last = num(m.get("z")) or num((m.get("trade") or {}).get("z")) or num(m.get("b")) or num(m.get("y"))
        d = m.get("d", "")
        out[m["c"]] = {"date": f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 else None, "last": last, "vwap": None,
                       "prev": num(m.get("y")), "open": num(m.get("o")), "high": num(m.get("h")),
                       "low": num(m.get("l")), "volume": num(m.get("v")),
                       "time": int(m["tlong"]) / 1000 if m.get("tlong") else None}
    return out


def quotes(codes: list[str]) -> dict[str, dict]:
    market = {u["code"]: u.get("market") for u in universe()}
    q = _fugle_quotes(sorted(codes) + list(INDEX.values()))
    missing = [c for c in codes if not (q.get(c) or {}).get("last")]
    q.update({c: v for c, v in _mis_quotes(missing, market).items() if v.get("last")})
    for name, sym in INDEX.items():
        if sym in q:
            q[name] = q.pop(sym)
    return q


# --- session and books -----------------------------------------------------------------------------------
def session(now: datetime) -> tuple[str, str]:
    """(T, phase): T = the latest session that has opened; phase pre | open | closed.
    pre = a trading morning before the open (T is then the previous session, already closed)."""
    d, hm = now.date(), (now.hour, now.minute)
    if is_trading_day(d) and hm >= OPEN:
        return d.isoformat(), "open" if hm < CLOSE else "closed"
    p = d - timedelta(days=1)
    while not is_trading_day(p):
        p -= timedelta(days=1)
    return p.isoformat(), "pre" if is_trading_day(d) else "closed"


def _plan(trade_date: str) -> dict | None:
    return next((p for p in _dplans() if p["trade_date"] == trade_date), None)


def _day_file(day: str) -> Path:
    return STATE / "days" / f"{day}.json"


def _official(day: str) -> dict | None:
    """The account at the close of `day`, from the next trade date's DataPack."""
    dp = load_datapack(next_trade_date(f"{day}T12:00:00+08:00"))
    return dp if dp and dp.get("account") and dp.get("as_of_date", day) == day else None


def live_book(sdk, T: str, phase: str, q: dict[str, dict]) -> dict:
    """Positions, cash and NAV for session T at the latest quotes (see module doc)."""
    plan = _plan(T)
    orders = {o["ticker"]: o for o in (plan or {}).get("orders") or []}
    start, notes = book_from(load_datapack(T), sdk, T, list(orders))
    frozen = json.loads(_day_file(T).read_text()) if phase != "open" and _day_file(T).exists() else None
    db_close = {}
    if phase != "open":   # the day's own close from the DB, when the evening fetch already has it
        raw = sdk.bars_many(sorted(set(start.holdings) | set(orders)), "1d", start=T, end=T, adjusted=False)
        db_close = dict(zip(raw.symbol, raw.close)) if not raw.empty else {}
    cash, rows, fees, est = start.cash, [], 0.0, False
    for t in sorted(set(start.holdings) | set(orders)):
        prev = start.prev_close.get(t)
        qt = q.get(t) or {}
        live = qt if qt.get("date") == T else {}
        if frozen and t in frozen["px"]:
            last, vwap = frozen["px"][t]["last"], frozen["px"][t]["vwap"]
        else:
            last = live.get("last") or db_close.get(t) or prev
            vwap = live.get("vwap") or live.get("last") or db_close.get(t) or prev
            est |= not live.get("vwap") and t in orders
        q0 = start.holdings.get(t, 0)
        o = orders.get(t)
        b = int(o["shares"]) if o and o["side"] == "BUY" else 0
        s = int(o["shares"]) if o and o["side"] == "SELL" else 0
        if b:
            cash -= b * vwap * (1 + FEE)
            fees += b * vwap * FEE
        if s:
            cash += s * vwap * (1 - FEE - TAX)
            fees += s * vwap * (FEE + TAX)
        q1 = q0 + b - s
        pnl = q0 * (last - prev) + (b - s) * (last - vwap) if prev else 0.0
        rows.append({"ticker": t, "shares0": q0, "shares": q1, "buy": b, "sell": s, "prev": prev, "last": last,
                     "vwap": vwap if (b or s) else None, "pnl": pnl,
                     "chg": last / prev - 1 if prev else None,
                     "open": live.get("open"), "high": live.get("high"), "low": live.get("low")})
    nav = cash + sum(r["shares"] * r["last"] for r in rows)
    source = "盤中估算" if phase == "open" else "收盤估算"
    off = _official(T) if phase != "open" else None
    if off:   # the contest's own settlement wins: shares, cash and NAV
        sh = {h["code"]: int(h["shares"]) for h in off.get("holdings") or []}
        px = {h["code"]: h.get("close_price") for h in off.get("holdings") or []}
        for r in rows:
            r["shares"] = sh.get(r["ticker"], 0)
            r["last"] = px.get(r["ticker"]) or r["last"]
        cash, nav, source = float(off["account"]["cash"]), float(off["account"]["nav_tradable"]), "官方 DataPack"
    rows = [r for r in rows if r["shares"] > 0 or r["shares0"] > 0]
    for r in rows:
        r["weight"] = r["shares"] * r["last"] / nav
        r["contrib"] = r["pnl"] / start.nav   # share of the day's return, in NAV fraction
    return {"T": T, "plan": plan, "start_nav": start.nav, "start_cash": start.cash, "nav": nav, "cash": cash,
            "fees": fees, "rows": rows, "source": source, "vwap_estimated": est, "notes": notes,
            "official": bool(off)}


def freeze(book: dict, taiex: float | None):
    """Keep the closing state of a session: later runs (and history) use it instead of re-quoting."""
    f = _day_file(book["T"])
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"date": book["T"], "nav": book["nav"], "cash": book["cash"], "taiex": taiex,
                             "start_nav": book["start_nav"],
                             "px": {r["ticker"]: {"last": r["last"], "vwap": r["vwap"] or r["last"]}
                                    for r in book["rows"]}}, ensure_ascii=False))


def history(sdk, T: str, phase: str, nav_now: float, taiex_now: float | None) -> list[dict]:
    """One point per session close since the prelims (official > frozen > projection), plus the live point."""
    start = str(settings().get("ops", {}).get("prelim_start", "2026-10-26"))
    tx = sdk.bars("TAIEX", "1d", start=(pd.Timestamp(start) - pd.Timedelta(days=12)).strftime("%Y-%m-%d"),
                  adjusted=False).close
    before = tx[tx.index < pd.Timestamp(start)]
    if before.empty:
        return []
    out = [{"date": str(before.index[-1].date()), "nav": START_NAV, "taiex": float(before.iloc[-1])}]
    plans = _dplans()
    d = pd.Timestamp(plans[0]["trade_date"]).date() if plans else None
    while d is not None and d.isoformat() < T:
        if is_trading_day(d):
            day = d.isoformat()
            fz = json.loads(_day_file(day).read_text()) if _day_file(day).exists() else {}
            off = _official(day)
            if off:
                nav = float(off["account"]["nav_tradable"])
            elif fz:
                nav = fz["nav"]
            else:
                nav = book_from(load_datapack(next_trade_date(f"{day}T12:00:00+08:00")), sdk,
                                next_trade_date(f"{day}T12:00:00+08:00"), [])[0].nav
            t = float(tx[pd.Timestamp(day)]) if pd.Timestamp(day) in tx.index else fz.get("taiex")
            out.append({"date": day, "nav": nav, "taiex": t})
        d += timedelta(days=1)
    if plans and T >= plans[0]["trade_date"]:
        out.append({"date": T, "nav": nav_now, "taiex": taiex_now, "live": phase == "open"})
    for p in out:   # a gap in TAIEX: carry the previous close so the chart stays continuous
        if p["taiex"] is None and out.index(p):
            p["taiex"] = out[out.index(p) - 1]["taiex"]
    return out


def intraday(T: str, phase: str, nav: float, start_nav: float, taiex: float | None, taiex_prev: float | None,
             now: datetime) -> list[dict]:
    """NAV and TAIEX through session T, one point per publish run (kept in data/fundsite/intraday)."""
    f = STATE / "intraday" / f"{T}.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    pts = json.loads(f.read_text()) if f.exists() else []
    if not pts and taiex_prev:
        pts.append({"t": f"{T}T09:00:00+08:00", "nav": start_nav, "taiex": taiex_prev})
    closing = phase == "closed" and now.date().isoformat() == T and (now.hour, now.minute) >= FINAL
    if phase == "open" or (closing and not any(p.get("final") for p in pts)):
        pts.append({"t": iso(now), "nav": nav, "taiex": taiex, **({"final": True} if phase == "closed" else {})})
        f.write_text(json.dumps(pts))
    return pts


# --- analytics -------------------------------------------------------------------------------------------
def _rsi(c: pd.Series, n: int = 14) -> float | None:
    d = c.diff().dropna()
    if len(d) < n:
        return None
    up = d.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    dn = (-d.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean().iloc[-1]
    return 100.0 if dn == 0 else float(100 - 100 / (1 + up / dn))


def _beta(y: pd.Series, x: pd.Series) -> float | None:
    j = pd.concat([y, x], axis=1).dropna()
    if len(j) < 30 or j.iloc[:, 1].var() == 0:
        return None
    return float(j.cov().iloc[0, 1] / j.iloc[:, 1].var())


def analytics(sdk, book: dict, idx_live: dict) -> dict:
    """Ex-ante risk of today's weights, realised stats come from the curve; per-stock indicators."""
    rows = [r for r in book["rows"] if r["shares"] > 0]
    codes = [r["ticker"] for r in rows]
    w = pd.Series({r["ticker"]: r["weight"] for r in rows}, dtype=float)
    since = (pd.Timestamp(book["T"]) - pd.Timedelta(days=LOOKBACK)).strftime("%Y-%m-%d")
    end = (pd.Timestamp(book["T"]) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    cl = sdk.closes(codes + ["TAIEX", "TPEX", "^SOX"], start=since)
    cl = cl[cl.index <= pd.Timestamp(end)] if not cl.empty else cl
    tw = cl.drop(columns=[c for c in ("^SOX",) if c in cl]).dropna(subset=["TAIEX"]) if "TAIEX" in cl else cl
    ret = tw.pct_change(fill_method=None).iloc[1:]
    # SOX closes known before the TW open: each TW day pairs with the latest earlier US session
    sox = cl["^SOX"].dropna().pct_change(fill_method=None) if "^SOX" in cl else pd.Series(dtype=float)
    sox_lag = pd.Series({d: sox[sox.index < d].iloc[-1] if (sox.index < d).any() else np.nan for d in ret.index})
    recent = ret.tail(BETA_DAYS)
    mkt = recent.get("TAIEX")
    beta = {c: _beta(recent[c], mkt) for c in codes if c in recent}
    beta_sox = {c: _beta(recent[c], sox_lag.reindex(recent.index)) for c in codes if c in recent}
    held = [c for c in codes if c in recent]
    port = (recent[held].fillna(0) * w[held]).sum(axis=1) if held else pd.Series(dtype=float)
    risk = {}
    if len(port) >= 30 and mkt is not None:
        act = port - mkt
        risk = {"beta_taiex": float(sum(w.get(c, 0) * (beta.get(c) or 0) for c in held)),
                "beta_tpex": _beta(port, recent.get("TPEX")) if "TPEX" in recent else None,
                "beta_sox": _beta(port, sox_lag.reindex(recent.index)),
                "corr_taiex": float(port.corr(mkt)),
                "vol_ann": float(port.std() * np.sqrt(252)),
                "taiex_vol_ann": float(mkt.std() * np.sqrt(252)),
                "te_ann": float(act.std() * np.sqrt(252)),
                "var95_1d": float(-np.percentile(port, 5)),
                "cvar95_1d": float(-port[port <= np.percentile(port, 5)].mean()),
                "window_days": int(len(port))}
    eq = float(w.sum())
    risk.update({"n": len(codes), "equity": eq, "cash": 1 - eq,
                 "top5": float(w.nlargest(5).sum()), "eff_n": float(1 / (w / eq).pow(2).sum()) if eq else 0.0,
                 "max_name": float(w.drop("2330", errors="ignore").max()) if len(w) else 0.0})

    # per-stock indicators: EOD history with today's live price appended
    names = {u["code"]: u for u in universe()}
    adj = sdk.closes(codes, start=since) if codes else pd.DataFrame()
    adj = adj[adj.index <= pd.Timestamp(end)] if not adj.empty else adj
    inst = sdk.series("inst", codes, ["foreign_net", "trust_net"], start=(pd.Timestamp(book["T"]) - pd.Timedelta(days=20)).strftime("%Y-%m-%d"))
    val = sdk.series("valuation", codes, ["per", "pbr", "dividend_yield"])
    rev = sdk.series("revenue", codes, ["yoy_pct"])
    ind = {}
    for r in rows:
        c = r["ticker"]
        s = adj[c].dropna() if c in adj else pd.Series(dtype=float)
        if not s.empty and r["prev"]:   # rescale so the live price joins the adjusted history
            s = s * (r["prev"] / s.iloc[-1])
        live = pd.concat([s, pd.Series([r["last"]], index=[pd.Timestamp(book["T"])])]) if not s.empty else s
        f = lambda n: float(live.iloc[-1] / live.iloc[-1 - n] - 1) if len(live) > n else None   # noqa: E731
        ma = lambda n: float(live.iloc[-1] / live.tail(n).mean() - 1) if len(live) >= n else None   # noqa: E731
        ii = inst[inst.symbol == c] if not inst.empty else inst
        last5 = sorted(ii.date.unique())[-5:] if len(ii) else []
        flow = lambda fld: float(ii[(ii.field == fld) & ii.date.isin(last5)].value.sum() / 1000) if len(ii) else None  # noqa: E731
        lv = lambda df, fld: (lambda x: float(x.iloc[-1]) if len(x) else None)(  # noqa: E731
            df[(df.symbol == c) & (df.field == fld)].sort_values("date").value) if not df.empty else None
        rr = ret[c].tail(20) if c in ret else pd.Series(dtype=float)
        ind[c] = {"r5": f(5), "r20": f(20), "r60": f(60), "rsi14": _rsi(live.tail(120)), "ma20": ma(20),
                  "ma60": ma(60), "hi52": float(live.iloc[-1] / live.tail(250).max() - 1) if len(live) else None,
                  "vol20": float(rr.std() * np.sqrt(252)) if len(rr) > 5 else None,
                  "beta": beta.get(c), "beta_sox": beta_sox.get(c),
                  "foreign5": flow("foreign_net"), "trust5": flow("trust_net"),
                  "per": lv(val, "per"), "pbr": lv(val, "pbr"), "yield": lv(val, "dividend_yield"),
                  "rev_yoy": lv(rev, "yoy_pct"), "segment": names.get(c, {}).get("segment", "unknown")}
    return {"risk": risk, "ind": ind}


def realised(curve: list[dict]) -> dict:
    """Since-inception stats on the close-to-close curve (the live point counts as today's close)."""
    if len(curve) < 2:
        return {"days": 0}
    nav = pd.Series([p["nav"] for p in curve], dtype=float)
    tx = pd.Series([p["taiex"] for p in curve], dtype=float)
    r, m = nav.pct_change().dropna(), tx.pct_change().dropna()
    dd = nav / nav.cummax() - 1
    out = {"days": len(r), "ret": float(nav.iloc[-1] / nav.iloc[0] - 1), "taiex_ret": float(tx.iloc[-1] / tx.iloc[0] - 1),
           "mdd": float(dd.min()), "dd_now": float(dd.iloc[-1]), "best": float(r.max()), "worst": float(r.min()),
           "hit": float((r > m).mean()), "up_days": int((r > 0).sum())}
    out["excess"] = out["ret"] - out["taiex_ret"]
    if len(r) >= 5:
        a = r - m
        out.update({"vol_ann": float(r.std() * np.sqrt(252)),
                    "sharpe": float(r.mean() / r.std() * np.sqrt(252)) if r.std() > 0 else None,
                    "ir": float(a.mean() / a.std() * np.sqrt(252)) if a.std() > 0 else None,
                    "beta": _beta(r, m) if len(r) >= 30 else float(r.cov(m) / m.var()) if m.var() > 0 else None})
    return out


def market(sdk, idx_live: dict) -> list[dict]:
    out = []
    for name, label in (("TAIEX", "加權指數"), ("TPEx", "櫃買指數")):
        q = idx_live.get(name) or {}
        if q.get("last") and q.get("prev"):
            out.append({"key": name, "label": label, "value": q["last"], "chg": q["last"] / q["prev"] - 1,
                        "date": q.get("date"), "live": True})
    tx = sdk.series("tx_night", fields=["close", "change_pct"])
    if not tx.empty:
        last = tx[tx.date == tx.date.max()].set_index("field").value
        out.append({"key": "TXN", "label": "台指期夜盤", "value": float(last.get("close", np.nan)),
                    "chg": float(last.get("change_pct", np.nan)) / 100, "date": str(tx.date.max())[:10]})
    us = sdk.bars_many([s for s, _ in GLOBAL], "1d", start=(datetime.now() - timedelta(days=12)).strftime("%Y-%m-%d"))
    for sym, label in GLOBAL:
        b = us[us.symbol == sym].sort_values("ts").tail(2)
        if len(b) == 2:
            out.append({"key": sym, "label": label, "value": float(b.close.iloc[-1]),
                        "chg": float(b.close.iloc[-1] / b.close.iloc[-2] - 1), "date": str(b.ts.iloc[-1].date())})
    return out


# --- market gauges (code only: TAIFEX / TWSE data, no agent) ----------------------------------------------
GAUGE_DAYS = 120          # sessions shown
LEV_WARMUP = 20           # sessions the 00631L loan estimate needs before it is shown
MARGIN_RATE = 0.6         # 上市 融資成數: the broker lends 60% of the purchase price


def lev_loan(m: pd.DataFrame) -> pd.Series:
    """Estimated 00631L margin loan (NT$). TWSE publishes margin lots per security but the loan amount only for the
    whole market, so it is rebuilt from the daily flows: start at 60% of the first day's position value, add 60% of
    each day's new margin buys at that day's VWAP, retire sells and cash repayments at the running loan per lot.
    00631L's margin book turns over ~10% a day, so the starting guess fades within a few weeks."""
    loan, out = None, {}
    for d, r in m.iterrows():
        if pd.isna(r.get("lev_bal")):
            out[d] = np.nan
            continue
        if loan is None or not r.get("lev_prev"):
            loan = r.lev_bal * 1000 * r.lev_close * MARGIN_RATE
        else:   # per lot on the reported previous balance: a split changes the lots, not the loan
            per_lot = loan / r.lev_prev
            loan += r.lev_buy * 1000 * r.lev_vwap * MARGIN_RATE - (r.lev_sell + r.lev_repay) * per_lot
        out[d] = loan
    return pd.Series(out, dtype=float)


def gauges(sdk) -> dict:
    """微型臺指 retail long-short ratio and the 上市 margin maintenance ratio / balance, with and without 00631L."""
    since = (pd.Timestamp.now() - pd.Timedelta(days=int(GAUGE_DAYS * 1.6) + 60)).strftime("%Y-%m-%d")
    tx = sdk.bars("TAIEX", "1d", start=since, adjusted=False).close
    tx.index = [str(d.date()) for d in tx.index]
    out: dict = {}

    t = sdk.series("tmf_retail", ["TMF"], start=since)
    if not t.empty:
        t = t.pivot(index="date", columns="field", values="value").sort_index()
        t = t[t.oi_total > 0].tail(GAUGE_DAYS)
        out["tmf"] = [{"date": str(d)[:10], "ratio": (r.inst_short_oi - r.inst_long_oi) / r.oi_total,
                       "oi": r.oi_total, "retail_long": r.retail_long_oi, "retail_short": r.retail_short_oi,
                       "inst_net": r.inst_long_oi - r.inst_short_oi, "taiex": tx.get(str(d)[:10])}
                      for d, r in t.iterrows()]

    m = sdk.series("margin_maint", ["TWSE"], start=since)
    if not m.empty:
        m = m.pivot(index="date", columns="field", values="value").sort_index()
        if "lev_bal" in m:
            m["lev_loan"] = lev_loan(m)
            m.loc[m.index[:LEV_WARMUP], "lev_loan"] = np.nan
            m["lev_mv"] = m.lev_bal * 1000 * m.lev_close
        else:
            m["lev_loan"] = m["lev_mv"] = np.nan
        rows = []
        for d, r in m.tail(GAUGE_DAYS).iterrows():
            ex = pd.notna(r.lev_loan)
            rows.append({"date": str(d)[:10], "loan": r.margin_loan, "mv": r.margin_mv,
                         "ratio": r.margin_mv / r.margin_loan,
                         "loan_ex": r.margin_loan - r.lev_loan if ex else None,
                         "ratio_ex": (r.margin_mv - r.lev_mv) / (r.margin_loan - r.lev_loan) if ex else None,
                         "lev_loan": r.lev_loan if ex else None, "lev_mv": r.lev_mv, "lev_lots": r.get("lev_bal"),
                         "taiex": tx.get(str(d)[:10])})
        out["margin"] = rows
    return out


# --- the published snapshot -------------------------------------------------------------------------------
def _sleeves() -> dict[str, str]:
    from .blackboard import Blackboard
    port = Blackboard().get_artifact("portfolio", "current")
    return {h["ticker"]: h.get("sleeve") or "?" for h in (port or {}).get("content", {}).get("holdings") or []}


def _plan_view(plan: dict | None, reveal: bool) -> dict | None:
    if not plan:
        return None
    mv = plan.get("market_view") or {}
    out = {"trade_date": plan["trade_date"], "regime": mv.get("regime"), "stance": mv.get("stance"),
           "posture": (mv.get("posture") or {}).get("net_exposure_intent"),
           "cash_range": (mv.get("posture") or {}).get("target_cash_pct_range"),
           "orders": {s: sum(o["side"] == s for o in plan.get("orders") or []) for s in ("BUY", "SELL")},
           "model": (plan.get("agent_metadata") or {}).get("model_version"),
           "tool_calls": (plan.get("agent_metadata") or {}).get("tool_use_count")}
    if reveal:
        inf = {i["inf_id"]: i for i in plan.get("inferences") or []}
        out["logic"], out["counter"] = mv.get("logic"), mv.get("counter_evidence")
        out["why"] = {d["ticker"]: next((inf[r].get("conclusion") for r in d.get("inference_refs") or [] if r in inf), None)
                      for d in plan.get("decisions") or []}
        out["actions"] = {d["ticker"]: {"action": d.get("action"), "target": d.get("target_weight")}
                          for d in plan.get("decisions") or []}
    return out


def _after_view(plan: dict | None, now: datetime) -> dict | None:
    """The book if the pending D-Plan fills: the start book of its trade date plus its orders, valued at the
    previous closes (the order formula's prices). Fills at VWAP will move the real weights a little."""
    from .dplan import cash_after, post_positions
    if not plan:
        return None
    td = plan["trade_date"]
    dp = load_datapack(td)
    if not dp:
        return None
    orders = plan.get("orders") or []
    sdk = _sdk(iso(now))
    try:
        book, _ = book_from(dp, sdk, td, sorted({o["ticker"] for o in orders}))
    finally:
        if sdk._con is not None:
            sdk._con.close()
    after = post_positions(orders, book)
    sleeve_of, seg_of = _sleeves(), compliance.segments()
    names = {u["code"]: u["name"] for u in universe()}
    side = {}
    for o in orders:
        side[o["ticker"]] = o["side"]
    rows, sleeves, segs = [], {}, {}
    for t in sorted(set(book.holdings) | set(after)):
        px = book.prev_close.get(t, 0)
        w0, w1 = book.holdings.get(t, 0) * px / book.nav, after.get(t, 0) * px / book.nav
        seg = seg_of.get(t, "unknown")
        sl = sleeve_of.get(t) or ("defensive" if seg in DEFENSIVE else "?")
        act = ("新買進" if not book.holdings.get(t) else "全數賣出" if not after.get(t) else
               "加碼" if side.get(t) == "BUY" else "減碼" if side.get(t) == "SELL" else "續抱")
        rows.append({"ticker": t, "name": names.get(t, ""), "segment_zh": SEG_ZH.get(seg, seg), "sleeve": sl,
                     "shares_before": book.holdings.get(t, 0), "shares_after": after.get(t, 0),
                     "weight_before": w0, "weight_after": w1, "action": act})
        if w1 > 0:
            sleeves[sl] = sleeves.get(sl, 0) + w1
            segs[SEG_ZH.get(seg, seg)] = segs.get(SEG_ZH.get(seg, seg), 0) + w1
    rows.sort(key=lambda r: (-r["weight_after"], -r["weight_before"]))
    return {"trade_date": td, "nav": book.nav, "cash_before": book.cash / book.nav,
            "cash_weight": cash_after(orders, book), "n_before": len(book.holdings), "n_after": len(after),
            "sleeves": sleeves, "segments": dict(sorted(segs.items(), key=lambda kv: -kv[1])), "rows": rows}


def snapshot(now: datetime | None = None) -> dict:
    now = (now or datetime.now(TPE)).astimezone(TPE)
    T, phase = session(now)
    sdk = _sdk(iso(now))
    try:
        plan = _plan(T)
        start_codes = book_from(load_datapack(T), sdk, T, [])[0].holdings
        codes = sorted(set(start_codes) | {o["ticker"] for o in (plan or {}).get("orders") or []})
        q = quotes(codes) if phase == "open" or not _day_file(T).exists() else quotes([])
        book = live_book(sdk, T, phase, q)
        tq = q.get("TAIEX") or {}
        taiex = tq.get("last") if tq.get("date") == T else None
        if taiex is None:
            b = sdk.bars("TAIEX", "1d", start=T, end=T, adjusted=False)
            taiex = float(b.close.iloc[-1]) if not b.empty else (_day_file(T).exists() and json.loads(_day_file(T).read_text()).get("taiex")) or None
        taiex_prev = tq.get("prev") or (lambda b: float(b.close.iloc[-1]) if not b.empty else None)(
            sdk.bars("TAIEX", "1d", end=(pd.Timestamp(T) - pd.Timedelta(days=1)).strftime("%Y-%m-%d"), last_n=1, adjusted=False))
        if phase == "closed" and now.date().isoformat() == T and (now.hour, now.minute) >= FINAL and not _day_file(T).exists():
            freeze(book, taiex)
        if phase in ("closed", "pre") and T < now.date().isoformat() and not _day_file(T).exists():
            freeze(book, taiex)   # catch-up (server was down at the close): DB closes, VWAP ≈ close
        curve = history(sdk, T, phase, book["nav"], taiex)
        intr = intraday(T, phase, book["nav"], book["start_nav"], taiex, taiex_prev, now)
        an = analytics(sdk, book, q)
        mk = market(sdk, q)
        etf = __import__("harness.signals", fromlist=["etf_top15"]).etf_top15(sdk)
        try:   # an extra panel: never let it break the dashboard
            gz = gauges(sdk)
        except Exception:
            log.exception("gauges")
            gz = {}
    finally:
        if sdk._con is not None:
            sdk._con.close()

    cfg = site_cfg()
    sleeve_of = _sleeves()
    names = {u["code"]: u["name"] for u in universe()}
    rows = []
    for r in sorted(book["rows"], key=lambda r: -r["weight"]):
        seg = an["ind"].get(r["ticker"], {}).get("segment") or compliance.segments().get(r["ticker"], "unknown")
        sl = sleeve_of.get(r["ticker"]) or ("defensive" if seg in DEFENSIVE else "?")
        rows.append({**{k: r[k] for k in ("ticker", "shares", "shares0", "buy", "sell", "prev", "last", "vwap",
                                         "chg", "weight", "contrib", "pnl", "high", "low")},
                     "name": names.get(r["ticker"], ""), "sleeve": sl, "segment": seg,
                     "segment_zh": SEG_ZH.get(seg, seg), **an["ind"].get(r["ticker"], {})})
    held = {r["ticker"]: r["weight"] for r in rows if r["shares"] > 0}
    sleeves: dict[str, float] = {}
    segs: dict[str, float] = {}
    for r in rows:
        if r["shares"] > 0:
            sleeves[r["sleeve"]] = sleeves.get(r["sleeve"], 0) + r["weight"]
            segs[r["segment"]] = segs.get(r["segment"], 0) + r["weight"]
    cash_w = book["cash"] / book["nav"]
    top2 = sum(sorted(segs.values())[-2:])
    act = {e: compliance.active_share(held, t) for e, t in etf.items()}
    checks = [
        {"rule": "持股 20–30 檔", "ok": 20 <= len(held) <= 30, "value": f"{len(held)} 檔"},
        {"rule": "現金 0–25%", "ok": 0 <= cash_w <= 0.25, "value": f"{cash_w:.1%}"},
        {"rule": "台積電 ≤ 25%", "ok": held.get("2330", 0) <= 0.25, "value": f"{held.get('2330', 0):.1%}"},
        {"rule": "其他個股 ≤ 10%", "ok": all(v <= 0.10 for k, v in held.items() if k != "2330"),
         "value": f"最大 {max((v for k, v in held.items() if k != '2330'), default=0):.1%}"},
        {"rule": "主力族群 ≥ 60%（自訂，前兩大族群）", "ok": top2 >= compliance.FOCUS_MIN, "value": f"{top2:.1%}"},
        {"rule": "Active Share ≥ 15%（各主動 ETF 前 15 大）", "ok": all(a >= 0.15 for a in act.values()) if act else None,
         "value": f"最低 {min(act.values()):.1%}" if act else "無 ETF 持股資料"},
    ]
    dp = load_datapack(next_trade_date(iso(now)))
    official = (dp or {}).get("compliance") or {}
    start = str(settings().get("ops", {}).get("prelim_start", "2026-10-26"))
    incidents = [i for i in official.get("incidents") or [] if i.get("date", "") >= start and i.get("status") == "fail"]

    pending_date = next_trade_date(iso(now)) if phase != "open" else None
    pending = _plan(pending_date) if pending_date and pending_date != T else (_plan(T) if phase == "pre" else None)
    return {
        "generated_at": iso(now), "fund": cfg["fund_name"], "phase": phase, "session": T,
        "quote_time": max((v.get("time") or 0) for v in q.values()) if q else None,
        "nav": book["nav"], "cash": book["cash"], "cash_weight": cash_w, "start_nav": book["start_nav"],
        "day_pnl": book["nav"] - book["start_nav"], "day_ret": book["nav"] / book["start_nav"] - 1,
        "fees_today": book["fees"], "source": book["source"], "vwap_estimated": book["vwap_estimated"],
        "taiex": taiex, "taiex_prev": taiex_prev,
        "taiex_day": taiex / taiex_prev - 1 if taiex and taiex_prev else None,
        "inception_nav": START_NAV, "curve": curve, "intraday": intr,
        "realised": realised(curve), "risk": an["risk"],
        "holdings": rows, "sleeves": sleeves, "segments": {SEG_ZH.get(k, k): v for k, v in sorted(segs.items(), key=lambda kv: -kv[1])},
        "sleeve_names": SLEEVES, "checks": checks, "active_share": {e: round(a, 4) for e, a in sorted(act.items())},
        "official_warnings": [{"date": i.get("date"), "check": i.get("check_code"), "message": i.get("message")}
                              for i in incidents],
        "market": mk, "gauges": gz,
        "today_plan": _plan_view(book["plan"], True),
        "pending_plan": _plan_view(pending, bool(cfg["reveal_pending"])),
        "pending_after": _after_view(pending, now) if cfg["reveal_pending"] else None,
    }


# --- publishing ------------------------------------------------------------------------------------------
def _clean(x):
    """JSON-safe: NaN/inf → null, numpy → python, floats rounded to keep the file small."""
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, (np.floating, float)):
        return None if not np.isfinite(x) else round(float(x), 6)
    if isinstance(x, np.integer):
        return int(x)
    if isinstance(x, np.bool_):
        return bool(x)
    return x


def build(out: Path | None = None) -> tuple[dict, Path]:
    s = _clean(snapshot())
    out = out or STATE / "live.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(s, ensure_ascii=False, separators=(",", ":")))
    return s, out


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout


def publish(push: bool | None = None) -> str:
    cfg = site_cfg()
    repo = ROOT / cfg["repo"]
    s, f = build()
    dst = repo / cfg["subdir"] / "data" / "live.json"
    dst.parent.mkdir(parents=True, exist_ok=True)
    old = json.loads(dst.read_text()) if dst.exists() else {}
    if {k: v for k, v in old.items() if k != "generated_at"} == {k: v for k, v in s.items() if k != "generated_at"}:
        return "unchanged"   # only the clock moved (holiday, evening re-runs): no commit, no Pages build
    shutil.copy(f, dst)
    if not (push if push is not None else cfg["push"]):
        return f"wrote {dst}"
    _git(repo, "pull", "--rebase", "--autostash", "-q")
    _git(repo, "add", str(dst.relative_to(repo)))
    if not _git(repo, "status", "--porcelain", str(dst.relative_to(repo))).strip():
        return "unchanged"
    _git(repo, "commit", "-q", "-m", f"fund data {s['session']} {s['phase']} {s['generated_at'][11:16]}")
    _git(repo, "push", "-q")
    return f"pushed {s['session']} {s['phase']} NAV {s['nav']:,.0f}"


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["build", "publish"])
    ap.add_argument("--no-push", action="store_true")
    a = ap.parse_args()
    if a.cmd == "build":
        s, p = build()
        print(f"{s['session']} {s['phase']} NAV {s['nav']:,.0f} ({s['day_ret']:+.2%}) · {len(s['holdings'])} rows → {p}")
    else:
        print(publish(push=False if a.no_push else None))


if __name__ == "__main__":
    main()
