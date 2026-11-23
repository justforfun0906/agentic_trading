"""Assemble a D-Plan from the account book, the fact book, the Trader's targets and the written narrative.

Agents decide target weights and write the reasoning (market view + per-stock inferences citing fact keys). Code
decides everything checkable: actions, ids, references, orders, posture, cash range, metadata. Then `dplan.validate`
runs; a plan with issues is never written as the day's file (the no-trade fallback is, if it validates).
"""
from __future__ import annotations

import json
from datetime import timedelta

import pandas as pd

from . import datapack as dp_mod
from .config import ROOT, code_version, iso, settings
from .dplan import Book, cash_after, derive_orders, posture_of, target_shares, validate
from .facts import FactBook

NO_TRADE_BAND = 0.003          # skip a rebalance smaller than 0.3% of NAV: fees + tax cost more than it fixes
MAX_REFS = {"premise": 10, "inference": 8, "reason": 5, "basis": 10}


# --- calendar and book -----------------------------------------------------------------------------------
def is_trading_day(d) -> bool:
    """A weekday not listed in config `market_closed`."""
    return d.weekday() < 5 and d.isoformat() not in set(settings().get("market_closed") or [])


def next_trade_date(as_of: str) -> str:
    """The trading day a plan made at `as_of` is for: same day before 08:55, else the next trading day.
    (The DataPack's trade_date wins when present.)"""
    ts = pd.Timestamp(as_of)
    d = ts.date() if (ts.hour, ts.minute) < (8, 55) else ts.date() + timedelta(days=1)
    while not is_trading_day(d):
        d += timedelta(days=1)
    return d.isoformat()


def book_from(datapack: dict | None, sdk, trade_date: str, extra_codes: list[str]) -> tuple[Book, list[str]]:
    """Book from the DataPack (or the starting book if none: NT$1B cash, no holdings) + T-1 closes from the DB."""
    notes = []
    team = settings()["team_id"]
    if datapack and datapack.get("trade_date") == trade_date and datapack.get("account"):
        acct = datapack["account"]
        holdings = {h["code"]: int(h["shares"]) for h in datapack.get("holdings") or [] if h.get("shares")}
        dp_close = {h["code"]: h["close_price"] for h in datapack.get("holdings") or [] if h.get("close_price")}
        book = Book(datapack["team_id"], trade_date, float(acct["nav_tradable"]), float(acct["cash"]), holdings)
    elif (proj := projected_book(sdk, trade_date)) is not None:
        book, note = proj
        dp_close = {}
        notes.append(note)
    else:
        if datapack and datapack.get("trade_date") != trade_date:
            notes.append(f"DataPack is for {datapack.get('trade_date')}, not {trade_date}: using the starting book")
        else:
            notes.append("no DataPack for this trade date: using the starting book (NT$1,000,000,000 cash, no holdings)")
        book, dp_close = Book(team, trade_date, 1_000_000_000.0, 1_000_000_000.0, {}), {}
    codes = sorted(set(book.holdings) | set(extra_codes))
    raw = sdk.bars_many(codes, "1d", start=(pd.Timestamp(trade_date) - pd.Timedelta(days=12)).strftime("%Y-%m-%d"),
                        end=(pd.Timestamp(trade_date) - pd.Timedelta(days=1)).strftime("%Y-%m-%d"), adjusted=False)
    last = raw.sort_values("ts").groupby("symbol").tail(1).set_index("symbol")
    for t in codes:
        if t in last.index:
            book.prev_close[t] = float(last.loc[t, "close"])
            if t in dp_close and abs(dp_close[t] - book.prev_close[t]) > 1e-6:
                notes.append(f"{t}: DataPack close {dp_close[t]} ≠ DB close {book.prev_close[t]}; using the DataPack")
                book.prev_close[t] = float(dp_close[t])
        elif t in dp_close:
            book.prev_close[t] = float(dp_close[t])
    days = sorted({str(pd.Timestamp(x).date()) for x in last.ts}) if not last.empty else []
    if len(days) > 1:
        notes.append(f"T-1 closes come from several dates {days}: some stocks have no bar on the latest day")
    return book, notes


# --- decisions -------------------------------------------------------------------------------------------
CAP_TRIGGER = 0.002            # a holding within 0.2% of its contest cap (or above it) is trimmed back to the cap − buffer


def cap_trims(book: Book) -> dict[str, float]:
    """Holdings that price moves pushed to (or past) the 25% / 10% cap → the weight to trim them to. Keeping them
    would leave a passive breach (5 days to fix) and the next fill at VWAP could push them further."""
    from .compliance import BUFFER, HARD_NAME, HARD_TSMC
    out = {}
    for t, sh in book.holdings.items():
        px = book.prev_close.get(t)
        if not sh or not px:
            continue
        hard = HARD_TSMC if t == "2330" else HARD_NAME
        if sh * px / book.nav > hard - CAP_TRIGGER:
            out[t] = round(hard - BUFFER, 4)
    return out


def apply_cap_trims(decisions: list[dict], unchanged: list[str], trims: dict[str, float]) -> tuple[list[dict], list[str]]:
    """Turn the holdings in `trims` into TRIM decisions (or lower a decision's target to the cap)."""
    decisions = [dict(d) for d in decisions]
    for d in decisions:
        if d["ticker"] in trims and d["target_weight"] > trims[d["ticker"]]:
            d["target_weight"] = trims[d["ticker"]]
            if d["action"] in ("BUY", "ADD"):
                d["action"] = "TRIM"
    for t in sorted(set(trims) & set(unchanged)):
        decisions.append({"ticker": t, "action": "TRIM", "target_weight": trims[t]})
    return sorted(decisions, key=lambda d: d["ticker"]), [t for t in unchanged if t not in trims]


def plan_decisions(targets: dict[str, float], book: Book) -> tuple[list[dict], list[str]]:
    """Targets → [{ticker, action, target_weight}] and the held tickers left unchanged."""
    decisions, unchanged = [], []
    for t in sorted(set(targets) | set(book.holdings)):
        w = round(targets.get(t, 0.0), 4)
        held = book.holdings.get(t, 0)
        if t not in book.prev_close:
            if held:
                unchanged.append(t)
            continue
        tgt = target_shares(w, book.nav, book.prev_close[t])
        if held and abs(tgt - held) * book.prev_close[t] < NO_TRADE_BAND * book.nav and w > 0:
            unchanged.append(t)
            continue
        if tgt == held:
            if held:
                unchanged.append(t)
            continue
        action = "BUY" if not held else ("SELL_ALL" if w == 0 else ("ADD" if tgt > held else "TRIM"))
        if action == "BUY" and tgt == 0:
            continue                  # weight too small for one lot
        decisions.append({"ticker": t, "action": action, "target_weight": 0.0 if action == "SELL_ALL" else w})
    return decisions, unchanged


# --- assembly --------------------------------------------------------------------------------------------
def _clip(s: str | None, n: int) -> str | None:
    if s is None:
        return None
    s = s.strip()
    if not s:
        return None            # the guide: no counter-evidence → null, not ""
    return s if len(s) <= n else s[: n - 1] + "…"


def _cite(text: str | None, obs_id: dict[str, str]) -> str | None:
    """Agents cite fact keys (stk:2330); readers of the D-Plan see observation ids (O5) instead."""
    if not text:
        return text
    import re
    keys = sorted(obs_id, key=len, reverse=True)
    for k in keys:
        text = text.replace(k, obs_id[k])
    return re.sub(r"\b(?:stk|chip|seg|mkt|news):[\w^=.\-]+", "", text).replace("（）", "").replace("()", "")


def assemble(book: Book, fb: FactBook, narrative: dict, decisions: list[dict], unchanged: list[str],
             cash_range: tuple[float, float], meta: dict) -> tuple[dict, list[str]]:
    """narrative = {market_view: {basis_keys, logic, regime, stance, counter_evidence},
                    inferences: [{tickers, premise_keys, logic, conclusion, counter_evidence}]}"""
    notes: list[str] = []
    obs_id: dict[str, str] = {}
    src_id: dict[str, str] = {}

    def o(key: str) -> str:
        if key not in obs_id:
            for s in fb.facts[key].sources:
                src_id.setdefault(s, f"S{len(src_id) + 1}")
            obs_id[key] = f"O{len(obs_id) + 1}"
        return obs_id[key]

    mv_in = narrative["market_view"]
    basis = [o(k) for k in mv_in["basis_keys"][:MAX_REFS["basis"]] if k in fb.facts]
    inferences, inf_of = [], {}
    for x in narrative["inferences"]:
        prem = [o(k) for k in x["premise_keys"] if k in fb.facts][:MAX_REFS["premise"]]
        if not prem:
            notes.append(f"inference for {x['tickers']} cites no known fact; dropped")
            continue
        iid = f"I{len(inferences) + 1}"
        inferences.append({"inf_id": iid, "premise_refs": prem, "logic": _clip(x["logic"], 1000),
                           "conclusion": _clip(x.get("conclusion"), 300),
                           "counter_evidence": _clip(x.get("counter_evidence"), 500)})
        for t in x["tickers"]:
            inf_of.setdefault(t, []).append(iid)
    dec_out = []
    for d in decisions:
        refs = inf_of.get(d["ticker"], [])[:MAX_REFS["inference"]]
        if not refs:
            raise ValueError(f"no inference covers decision {d['ticker']}")
        dec_out.append({"decision_id": f"D{len(dec_out) + 1}", "ticker": d["ticker"], "action": d["action"],
                        "target_weight": d["target_weight"], "inference_refs": refs})
    nt_out = []
    for t in unchanged:
        refs = inf_of.get(t, [])[:MAX_REFS["reason"]]
        if not refs:
            raise ValueError(f"no inference covers unchanged holding {t}")
        nt_out.append({"ticker": t, "reason_refs": refs})
    orders = derive_orders(dec_out, book)
    posture = posture_of(orders, book)
    ca = cash_after(orders, book)
    lo, hi = max(0.0, min(cash_range[0], ca - 0.01)), min(0.25, max(cash_range[1], ca + 0.01))
    if (lo, hi) != tuple(cash_range):
        notes.append(f"cash range {list(cash_range)} widened to [{lo:.4f}, {hi:.4f}] to contain projected {ca:.2%}")
    for x in inferences:
        for f in ("logic", "conclusion", "counter_evidence"):
            x[f] = _cite(x[f], obs_id)
    mv_logic, mv_counter = _cite(mv_in["logic"], obs_id), _cite(mv_in.get("counter_evidence"), obs_id)
    plan = {
        "schema_version": "4.3", "doc_type": "D-Plan", "team_id": book.team_id, "trade_date": book.trade_date,
        "sources": [{"source_id": sid, "authority": fb.sources[k].authority, "url": fb.sources[k].url,
                     "name": fb.sources[k].name, "content_as_of": fb.sources[k].content_as_of,
                     **({"published_at": fb.sources[k].published_at} if fb.sources[k].published_at else {})}
                    for k, sid in src_id.items()],
        "observations": [{"obs_id": oid, "source_ref": [src_id[s] for s in fb.facts[k].sources],
                          "topic": fb.facts[k].topic, "statement": _clip(fb.facts[k].statement, 500),
                          "values": fb.facts[k].values} for k, oid in obs_id.items()],
        "market_view": {"basis_refs": basis, "logic": _clip(mv_logic, 1000), "regime": mv_in["regime"],
                        "stance": mv_in["stance"],
                        "posture": {"net_exposure_intent": posture, "target_cash_pct_range": [round(lo, 4), round(hi, 4)]},
                        "counter_evidence": _clip(mv_counter, 500)},
        "inferences": inferences, "decisions": dec_out, "no_trade_decisions": nt_out, "orders": orders,
        "agent_metadata": meta,
    }
    return plan, notes


def no_trade_narrative(fb: FactBook, book: Book, reason: str) -> dict:
    mkt = [k for k in fb.facts if k.startswith("mkt:")][:6] or list(fb.facts)[:1]
    return {"market_view": {"basis_keys": mkt, "regime": "neutral", "stance": "neutral",
                            "logic": f"本日系統未能完成完整分析（{reason}），依既定紀律不做主動調整，維持既有部位與現金水位。",
                            "counter_evidence": None},
            "inferences": [{"tickers": sorted(book.holdings), "premise_keys": mkt,
                            "logic": "未取得完整的當日分析結果，依風控紀律不在資訊不足時交易；既有持股維持不動，待下次分析再調整。",
                            "conclusion": "全部持股維持不動", "counter_evidence": None}]}


def metadata(h, run_id: int, started: str) -> dict:
    rows = h.bb._all("SELECT model, input_tokens, output_tokens, tool_calls FROM agent_runs WHERE run_id=?", (run_id,))
    strong = settings()["llm"]["tiers"]["strong"]["model"]
    return {"model_provider": settings()["llm"]["provider"], "model_version": strong[:60], "run_started_at": started,
            "run_completed_at": iso(), "code_version": code_version().replace("+", "-")[:64],
            "input_tokens": sum(r["input_tokens"] or 0 for r in rows),
            "output_tokens": sum(r["output_tokens"] or 0 for r in rows),
            "tool_use_count": sum(r["tool_calls"] or 0 for r in rows)}


FEE, TAX = 0.001425, 0.003


def projected_book(sdk, trade_date: str) -> tuple[Book, str] | None:
    """No DataPack for `trade_date` yet: start from the latest earlier DataPack and apply every D-Plan written for
    the days since, as if filled at that day's close (the real fill is the VWAP). NAV is revalued at the last
    close. With no DataPack yet, start from the starting book (NT$1B cash) on the first prelim day. None when there
    is nothing to project (then the starting book applies as is)."""
    team = settings()["team_id"]
    start = str(settings().get("ops", {}).get("prelim_start", "2026-10-26"))   # earlier D-Plans are dry runs
    packs = sorted(p for p in dp_mod.DIR.glob(f"DataPack_{team}_*.json")
                   if start <= p.stem.rsplit("_", 1)[1] < trade_date)
    dp = json.loads(packs[-1].read_text()) if packs else None
    if dp and dp.get("account"):
        hold = {h["code"]: int(h["shares"]) for h in dp.get("holdings") or [] if h.get("shares")}
        cash, base = float(dp["account"]["cash"]), dp["trade_date"]
        base_label = f"DataPack {base}"
    else:   # no DataPack at all yet: the starting account
        hold, cash, base, base_label = {}, 1_000_000_000.0, start, "the starting book"
    applied = []
    for f in sorted((ROOT / settings()["paths"]["dplan_dir"]).glob(f"D-Plan_{team}_*.json")):
        d = f.stem.rsplit("_", 1)[1]
        if not (base <= d < trade_date):
            continue
        plan = json.loads(f.read_text())
        px = sdk.bars_many(sorted({o["ticker"] for o in plan.get("orders", [])}), "1d", start=d, end=d, adjusted=False)
        close = dict(zip(px.symbol, px.close)) if not px.empty else {}
        for o in plan.get("orders", []):
            p = close.get(o["ticker"])
            if p is None:
                continue
            q = int(o["shares"])
            if o["side"] == "BUY":
                hold[o["ticker"]] = hold.get(o["ticker"], 0) + q
                cash -= q * p * (1 + FEE)
            else:
                hold[o["ticker"]] = hold.get(o["ticker"], 0) - q
                cash += q * p * (1 - FEE - TAX)
        applied.append(d)
    if not applied and base_label == "the starting book":
        return None
    hold = {k: v for k, v in hold.items() if v > 0}
    end = (pd.Timestamp(trade_date) - pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    raw = sdk.bars_many(sorted(hold), "1d", start=(pd.Timestamp(trade_date) - pd.Timedelta(days=12)).strftime("%Y-%m-%d"),
                        end=end, adjusted=False) if hold else pd.DataFrame()
    last = raw.sort_values("ts").groupby("symbol").tail(1).set_index("symbol").close.to_dict() if not raw.empty else {}
    nav = cash + sum(q * last.get(c, 0.0) for c, q in hold.items())
    note = (f"no DataPack for {trade_date}: book projected from {base_label} plus the D-Plans for "
            f"{applied or 'no later day'} (fills assumed at the close); replace with the real DataPack when it arrives")
    return Book(team, trade_date, nav, cash, hold), note


def load_datapack(trade_date: str) -> dict | None:
    p = dp_mod.DIR / f"DataPack_{settings()['team_id']}_{trade_date}.json"
    if p.exists():
        return json.loads(p.read_text())
    latest = dp_mod.latest()
    return latest if latest and latest.get("trade_date") == trade_date else None
