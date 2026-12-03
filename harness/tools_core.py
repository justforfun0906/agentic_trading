"""Core tools available to agents: communication, artifacts, data access, and tool development."""
from __future__ import annotations

import asyncio
import json
import pprint
import re
import shutil
import subprocess
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

from .config import ROOT, iso, path, settings, universe
from .data import docs
from .registry import CORE, ToolContext, ToolOutput, core_tool
from .sandbox import check_code, run_job
from .sdk import SDK


def _sdk(ctx: ToolContext) -> SDK:
    return SDK(str(path("market_db")), ctx.as_of, str(ROOT / settings()["paths"]["generated_tools"]),
               str(path("segments")), str(path("universe")))


def _df(df: pd.DataFrame, max_rows: int) -> dict:
    out = df.tail(max_rows)
    return {"n_rows": len(df), "shown": len(out), "columns": list(map(str, out.columns)),
            "rows": json.loads(out.to_json(orient="values", date_format="iso", double_precision=6))}


# ======================================= communication =================================================

class AskAgentArgs(BaseModel):
    agent: str = Field(description="Colleague to ask, e.g. 'quant'")
    request: str = Field(description="What you need, precisely: data, timeframe, tickers, output format")
    context: dict | None = Field(None, description="Optional structured context to pass along")


@core_tool("ask_agent", "Ask a colleague agent to do something and wait for the answer. The colleague runs with "
           "its own tools (e.g. Quant can build a missing indicator). Use for work outside your role.", AskAgentArgs)
async def ask_agent(ctx: ToolContext, a: AskAgentArgs):
    h = ctx.harness
    if a.agent == ctx.agent.name:
        raise ValueError("you cannot ask yourself")
    if a.agent not in h.specs:
        raise ValueError(f"unknown agent {a.agent!r}; colleagues: {sorted(h.specs)}")
    if not any(re.fullmatch(p.replace("*", ".*"), a.agent) for p in ctx.agent.can_ask):
        raise PermissionError(f"{ctx.agent.name} may not ask {a.agent}")
    if ctx.depth + 1 > settings()["harness"]["max_delegation_depth"]:
        raise RuntimeError("delegation depth limit reached; do the work yourself or finish")
    res = await h.run_agent(a.agent, a.request, ctx.run_id, parent_id=ctx.agent_run_id, depth=ctx.depth + 1,
                            context={**(a.context or {}), "requested_by": ctx.agent.name})
    return {"agent": a.agent, "agent_run_id": res.agent_run_id, "status": res.status, "result": res.result}


class PostMessageArgs(BaseModel):
    to: str = Field(description="Agent name, or 'all'")
    subject: str
    body: str


@core_tool("post_message", "Leave an asynchronous message for a colleague (read at the start of its next run). "
           "Use ask_agent instead when you need the answer now.", PostMessageArgs)
async def post_message(ctx: ToolContext, a: PostMessageArgs):
    mid = ctx.harness.bb.post_message(ctx.run_id, ctx.agent.name, a.to, a.subject, a.body)
    return {"message_id": mid}


class NoArgs(BaseModel):
    pass


@core_tool("read_messages", "Read your unread messages from colleagues.", NoArgs)
async def read_messages(ctx: ToolContext, a: NoArgs):
    return ctx.harness.bb.inbox(ctx.agent.name, run_id=ctx.run_id)


class HumanDataArgs(BaseModel):
    what: str = Field(description="An ENGLISH, self-contained prompt for Bloomberg's built-in AI agent: Bloomberg "
                                  "tickers (e.g. '2330 TT Equity'), the exact fields or facts, periods, comparison "
                                  "points and the table layout you want back. It is pasted verbatim.")
    why: str = Field(description="What decision it informs")
    tickers: list[str] = Field(default_factory=list, description="TW codes the prompt is about")


@core_tool("request_human_data", "Ask Bloomberg's built-in AI agent for DATA you cannot fetch (consensus estimates, "
           "ratings, earnings-call and guidance summaries, customers/suppliers, event dates). Write the prompt in "
           "English; the team pastes it into Bloomberg and returns the answer. Data only, never opinions. Don't "
           "wait for it in this run.", HumanDataArgs)
async def request_human_data(ctx: ToolContext, a: HumanDataArgs):
    rid, how = ctx.harness.bb.request_data(ctx.run_id, ctx.agent.name, a.what, a.why, a.tickers)
    if how == "sent":
        return {"request_id": rid, "status": "sent: the team will paste your prompt into Bloomberg's AI agent. Don't "
                                             "wait for it; finish this task with the data you have and note the gap."}
    return {"request_id": rid, "status": f"{how}: not sent again. Continue with the data you have."}


class RunsArgs(BaseModel):
    limit: int = Field(10, le=50)
    run_id: int | None = Field(None, description="Show this run's agents (status, tokens, task) instead")
    agent_run_id: int | None = Field(None, description="Show one agent run's full task and final result")


@core_tool("list_runs", "Recent workflow runs (day0/daily/adhoc) with status and time, one run's agent runs, or one "
           "agent run's final result.", RunsArgs)
async def list_runs(ctx: ToolContext, a: RunsArgs):
    bb = ctx.harness.bb
    if a.agent_run_id is not None:
        rows = bb._all("SELECT id, run_id, agent, task, status, result, started_at, ended_at FROM agent_runs "
                       "WHERE id=?", (a.agent_run_id,))
        if not rows:
            raise KeyError(f"no agent run {a.agent_run_id}")
        r = rows[0]
        r["result"] = json.loads(r["result"]) if r["result"] else None
        return r
    if a.run_id is not None:
        run = bb.get_run(a.run_id)
        if run is None:
            raise KeyError(f"no run {a.run_id}")
        return {"run": run, "agents": bb.agent_runs(a.run_id),
                "artifacts": bb.list_artifacts(run_id=a.run_id, limit=300)}
    return [{k: r[k] for k in ("id", "kind", "as_of", "status", "started_at", "ended_at", "code_version")}
            for r in bb.recent_runs(a.limit)]


class HumanReqArgs(BaseModel):
    status: Literal["pending", "fulfilled", "all"] = Field("pending", description="pending = not yet answered")


@core_tool("list_human_requests", "Data requests (Bloomberg prompts) colleagues made, with status and answers.",
           HumanReqArgs)
async def list_human_requests(ctx: ToolContext, a: HumanReqArgs):
    from .concierge import pending_requests
    if a.status == "pending":
        return pending_requests(ctx.harness)
    return ctx.harness.bb.human_requests(None if a.status == "all" else a.status)


# ======================================= artifacts =====================================================

class WriteArtifactArgs(BaseModel):
    kind: str = Field(description="Artifact kind, e.g. 'note', 'bull_report'")
    key: str = Field(description="Key within the kind, e.g. a ticker or 'market'")
    content: dict


@core_tool("write_artifact", "Store a versioned document on the shared blackboard for colleagues to read.",
           WriteArtifactArgs)
async def write_artifact(ctx: ToolContext, a: WriteArtifactArgs):
    allowed = ctx.agent.writes
    if "*" not in allowed and a.kind not in allowed and a.kind != "note":
        raise PermissionError(f"{ctx.agent.name} may write kinds {allowed + ['note']}, not {a.kind!r}")
    v = ctx.harness.bb.put_artifact(ctx.run_id, ctx.agent.name, a.kind, a.key, a.content)
    return {"kind": a.kind, "key": a.key, "version": v}


class ReadArtifactArgs(BaseModel):
    kind: str
    key: str
    version: int | None = None


@core_tool("read_artifact", "Read a document from the blackboard (latest version unless given), e.g. "
           "kind='direction_report' key='current', kind='bear_report' key='2330', kind='thesis' key='2330'.",
           ReadArtifactArgs)
async def read_artifact(ctx: ToolContext, a: ReadArtifactArgs):
    art = ctx.harness.bb.get_artifact(a.kind, a.key, a.version)
    if art is None:
        raise KeyError(f"no artifact {a.kind}/{a.key}")
    out = {k: art[k] for k in ("kind", "key", "version", "agent", "created_at")}
    try:   # how old the document is relative to this run: old reports must be re-checked, not trusted
        out["age_days"] = (pd.Timestamp(ctx.as_of[:10]) - pd.Timestamp(art["created_at"][:10])).days
    except (TypeError, ValueError):
        pass
    return {**out, "content": art["content"]}


class PortfolioOverviewArgs(BaseModel):
    version: int | None = Field(None, description="Portfolio version (latest if omitted)")


@core_tool("portfolio_overview", "Holdings count, total weight, cash, per-sleeve weights and the rule checks "
           "(20–30 stocks, cash 0–25%, 2330 ≤ 25%, others ≤ 10%), computed by code, for the trader's portfolio and "
           "for the latest D-Plan file. Use these numbers; never add weights up yourself.", PortfolioOverviewArgs)
async def portfolio_overview(ctx: ToolContext, a: PortfolioOverviewArgs):
    from .dplan_build import next_trade_date
    out: dict = {}
    start = str(settings().get("ops", {}).get("prelim_start", ""))
    art = ctx.harness.bb.get_artifact("portfolio", "current", a.version)
    if art:
        hs = [h for h in art["content"].get("holdings") or [] if (h.get("target_weight") or 0) > 0]
        w = {h["ticker"]: float(h["target_weight"]) for h in hs}
        sleeves: dict = {}
        for h in hs:
            sl = sleeves.setdefault(h.get("sleeve") or "?", {"n": 0, "weight": 0.0, "tickers": []})
            sl["n"] += 1
            sl["weight"] = round(sl["weight"] + float(h["target_weight"]), 4)
            sl["tickers"].append(h["ticker"])
        total = round(sum(w.values()), 4)
        out["portfolio"] = {
            "version": art["version"], "created_at": art["created_at"],
            "dry_run": bool(start) and art["created_at"][:10] < start,   # before the prelims: a rehearsal book
            "n_holdings": len(w), "total_weight": total, "cash": round(1 - total, 4),
            "cash_target_stated": art["content"].get("cash_target"), "sleeves": sleeves,
            "weights": dict(sorted(w.items(), key=lambda kv: -kv[1])),
            "checks": {"n_20_30": 20 <= len(w) <= 30, "cash_0_25pct": 0 <= 1 - total <= 0.25,
                       "2330_le_25pct": w.get("2330", 0) <= 0.25,
                       "others_le_10pct": all(v <= 0.10 for k, v in w.items() if k != "2330")}}
    files = sorted((ROOT / settings()["paths"]["dplan_dir"]).glob(f"D-Plan_{settings()['team_id']}_*.json"))
    if files:
        f = files[-1]
        plan = json.loads(f.read_text())
        dec = plan.get("decisions") or []
        tw = {d["ticker"]: float(d["target_weight"]) for d in dec if d.get("target_weight") is not None}
        out["latest_dplan"] = {
            "file": f.name, "trade_date": plan.get("trade_date"),
            "is_next_trade_date": plan.get("trade_date") == next_trade_date(ctx.as_of),
            "n_decisions": len(dec), "n_no_trade": len(plan.get("no_trade_decisions") or []),
            "orders": {side: sum(o["side"] == side for o in plan.get("orders") or []) for side in ("BUY", "SELL")},
            "decision_target_weight_sum": round(sum(tw.values()), 4),
            "posture": plan.get("market_view", {}).get("posture")}
    return out or {"note": "no portfolio or D-Plan yet"}


class ListArtifactsArgs(BaseModel):
    kind: str | None = None
    key_prefix: str | None = None
    this_run_only: bool = False


@core_tool("list_artifacts", "List documents on the blackboard (kind, key, latest version, author).",
           ListArtifactsArgs)
async def list_artifacts(ctx: ToolContext, a: ListArtifactsArgs):
    return ctx.harness.bb.list_artifacts(a.kind, a.key_prefix, ctx.run_id if a.this_run_only else None)


# ======================================= memory ========================================================

class RememberArgs(BaseModel):
    kind: Literal["lesson", "note"] = Field(description="lesson: a reusable lesson (kept 60 days); note: a short "
                                            "working note for your next runs (kept 10 days, only you see it)")
    scope: str = Field("market", description="A ticker (e.g. '2330'), a segment name, or 'market'")
    text: str = Field(description="One or two sentences, Traditional Chinese. State the condition and the lesson, "
                                  "not a number to reuse later")
    evidence: list[int] = Field(default_factory=list, description="[call #N] ids from THIS run that support it "
                                                                  "(required for a lesson)")


@core_tool("remember", "Write a lesson or a working note to the team's long-term memory. It is shown (with its date) "
           "at the start of later runs. A lesson must cite tool calls of this run; a near-repeat of your own "
           "earlier memory on the same scope replaces it. At most 3 per run.", RememberArgs)
async def remember_tool(ctx: ToolContext, a: RememberArgs):
    from . import memory
    bb = ctx.harness.bb
    memory._ensure(bb)
    n = bb._all("SELECT count(*) AS n FROM memories WHERE run_id IS ? AND agent=? AND kind IN ('lesson','note')",
                (ctx.run_id, ctx.agent.name))[0]["n"]
    if n >= memory.cfg()["max_lessons_per_run"]:
        raise ValueError("memory limit for this run reached: keep only the most important lessons")
    if a.kind == "lesson":
        ok = {r["id"] for r in bb._all(
            f"SELECT id FROM tool_calls WHERE run_id=? AND ok=1 AND id IN ({','.join('?' * len(a.evidence)) or 'NULL'})",
            (ctx.run_id, *a.evidence))}
        if not ok:
            raise ValueError("a lesson needs evidence: cite [call #N] ids of successful tool calls in this run")
        ev = sorted(ok)
    else:
        ev = list(a.evidence)
    mid = memory.remember(bb, ctx.agent.name, a.kind, a.scope, a.text, ctx.as_of, ctx.run_id, evidence=ev)
    return {"memory_id": mid, "kind": a.kind, "scope": a.scope}


class RecallArgs(BaseModel):
    scope: str | None = Field(None, description="A ticker, segment or 'market'; omit for all")
    kind: Literal["decision", "outcome", "lesson", "note"] | None = None
    query: str | None = Field(None, description="Text to look for")
    limit: int = Field(20, le=60)


@core_tool("recall", "Search the team's long-term memory: past decisions (with their reasons), their outcomes "
           "(return vs TAIEX 5 sessions later, computed by code), lessons and your own notes. Each item has its date "
           "and age_days. Memory is past judgment, not today's data: re-check numbers with tools.", RecallArgs)
async def recall_tool(ctx: ToolContext, a: RecallArgs):
    from . import memory
    rows = memory.recall(ctx.harness.bb, ctx.agent.name, ctx.as_of, [a.scope] if a.scope else None,
                         [a.kind] if a.kind else None, a.query, limit=200)
    if a.scope:
        rows = [r for r in rows if r["scope"] == a.scope]
    return {"n": len(rows), "items": [{k: r[k] for k in ("id", "kind", "scope", "agent", "as_of", "age_days", "text", "meta")}
                                      for r in rows[:a.limit]],
            "hit_rate_30d": memory.hit_rate(ctx.harness.bb, 30, ctx.as_of)}


# ======================================= data ==========================================================

class UniverseArgs(BaseModel):
    segment: str | None = Field(None, description="Filter by segment, e.g. 'ai_servers_odm'")


@core_tool("list_universe", "The 150 tradable stocks with name, market (twse/tpex) and draft segment.", UniverseArgs)
async def list_universe(ctx: ToolContext, a: UniverseArgs):
    rows = [u for u in universe() if not a.segment or u["segment"] == a.segment]
    return {"n": len(rows), "stocks": rows}


@core_tool("db_schema", "Tables and columns of the market DB, row counts, bar coverage per timeframe/source, "
           "and data conventions. Call this first.", NoArgs)
async def db_schema(ctx: ToolContext, a: NoArgs):
    sdk = _sdk(ctx)
    cols = sdk.query("SELECT table_name, column_name, data_type FROM information_schema.columns "
                     "WHERE table_schema='main' ORDER BY table_name, ordinal_position")
    tables = {t: [f"{r.column_name} {r.data_type}" for r in g.itertuples()] for t, g in cols.groupby("table_name")}
    counts = {t: int(sdk.query(f'SELECT count(*) FROM "{t}"').iloc[0, 0]) for t in tables}
    cov = sdk.query("SELECT tf, source, count(DISTINCT symbol) AS symbols, min(ts) AS first, max(ts) AS last, "
                    "count(*) AS bars FROM bars WHERE avail_at <= ? GROUP BY tf, source ORDER BY tf, source",
                    [sdk.as_of.to_pydatetime()])
    return {"tables": tables, "row_counts": counts, "bar_coverage": _df(cov, 50),
            "notes": ["Times are naive Taipei local time. `avail_at` = when a bar became knowable; filter "
                      "`avail_at <= as_of` in raw SQL (get_bars/sdk.bars do it for you).",
                      "1w bars are not stored: get_bars/sdk.bars group 1d into weeks (labelled by last trading day).",
                      "Daily TW prices in the DB are raw; get_bars/sdk.bars back-adjust them for splits and stock "
                      "dividends by default (table `splits`). Raw SQL on `bars` is NOT adjusted.",
                      "TW daily: finmind history + official twse/tpex closes (authoritative). "
                      "US/indices daily: yfinance. TW 60m: Fugle (regular session). TAIEX/TPEX = TW indices.",
                      "stock_daily (long: dataset, symbol, date, field, value, avail_at, source): inst = 三大法人 "
                      "net buy in shares (twse/tpex), valuation = per/pbr/dividend_yield (twse/tpex latest, finmind "
                      "history), revenue = monthly revenue (date = month start; mops latest with yoy/mom, finmind "
                      "history), tx_day / tx_night = TAIEX futures near month (taifex), tx_night_live = night session in "
                      "progress (taifex_mis snapshot), margin = 融資融券 per stock in "
                      "lots (margin_bal/margin_limit/short_bal…, twse/tpex), margin_mkt = market 融資餘額 (symbols "
                      "TWSE/TPEX, margin_bal_value in NT$), txo = 臺指選擇權 stats (symbol TXO: pcr_oi, pcr_vol, "
                      "iv_atm_pct, call_wall, put_wall, max_pain, synthetic_fwd), txo_inst = institutions' TXO "
                      "call/put net OI (foreign_call_oi_net_amt…). Use get_series / stock_signals / "
                      "market_sentiment or sdk.series(...).",
                      "etf_holdings: the 30 active ETFs' full holdings (moneydj, latest day only). Use "
                      "active_etf_holdings / active_share or sdk.etf_holdings()."]}


class ScreenArgs(BaseModel):
    only_listed: bool = Field(True, description="Only stocks on the analysis list (False = all 150)")


@core_tool("uptrend_screen", "Deterministic uptrend screen (config `screen:`): MA5 > MA20 > MA50, "
           "20d turnover ≥ 3億; analysis list = uptrend AI + uptrend defensive + core exemptions + holdings, plus every "
           "liquid AI name when config screen.include_liquid_ai is on (reason=liquid_ai; off by default). New buys must come from "
           "this list (`in_list`, not `uptrend`). Rows carry the standard indicator snapshot.", ScreenArgs)
async def uptrend_screen(ctx: ToolContext, a: ScreenArgs):
    from .screen import screen
    port = ctx.harness.bb.get_artifact("portfolio", "current")
    held = [x["ticker"] for x in port["content"]["holdings"]] if port else []
    s = await asyncio.to_thread(screen, _sdk(ctx), held)
    out = s[s.in_list] if a.only_listed else s
    out = out.assign(turnover_20d_e8=out.turnover_20d / 1e8)
    cols = ["code", "group", "reason", "uptrend", "liquid", "r20", "r60", "vs_ma50", "ma50_slope", "turnover_20d_e8",
            "off_52w_high"]
    return ToolOutput({"as_of": ctx.as_of, "n_listed": int(s.in_list.sum()), "turnover unit": "億",
                       **_df(out[cols].round(3), 150)},
                      [{"kind": "screen", "n_listed": int(s.in_list.sum())}])


class BarsArgs(BaseModel):
    symbol: str = Field(description="TW code like '2330', TW index 'TAIEX'/'TPEX', or a US ticker like 'NVDA', '^SOX'")
    timeframe: Literal["60m", "1d", "1w"] = "1d"
    start: str | None = None
    end: str | None = None
    last_n: int = Field(60, le=600)
    adjusted: bool = Field(True, description="Split/stock-dividend adjusted (for indicators). False = traded prices")


@core_tool("get_bars", "OHLCV bars for one symbol (never later than the run's as-of time).", BarsArgs)
async def get_bars(ctx: ToolContext, a: BarsArgs):
    df = _sdk(ctx).bars(a.symbol, a.timeframe, a.start, a.end, adjusted=a.adjusted).reset_index()
    if df.empty:
        raise LookupError(f"no {a.timeframe} bars for {a.symbol}")
    out = _df(df, a.last_n)
    return ToolOutput(out, [{"kind": "bars", "symbol": a.symbol, "tf": a.timeframe,
                             "first": str(df.ts.iloc[0]), "last": str(df.ts.iloc[-1])}])


class SeriesArgs(BaseModel):
    dataset: Literal["inst", "valuation", "revenue", "tx_day", "tx_night", "tx_night_live", "margin", "margin_mkt", "txo", "txo_inst",
                     "consensus", "us_capex", "estimates"] = Field(
        description="inst = 三大法人買賣超 (shares); valuation = PER/PBR/yield; revenue = monthly revenue; "
                    "tx_day / tx_night = TAIEX futures near month, regular / night session (exchange report, the night "
                    "one out at 05:05); tx_night_live = the night session in progress (TAIFEX MIS snapshot: last, "
                    "change/change_pct vs the day settlement, high/low, chg_60m, px_HHMM on each hour, asof_hhmm; "
                    "dated by the trade date it leads into); margin = 融資融券 per "
                    "stock (lots); margin_mkt = market 融資餘額 (TWSE/TPEX); txo = TAIEX options stats (put/call "
                    "ratios, implied vol, OI walls, max pain); txo_inst = institutions' TAIEX options net OI; "
                    "consensus / us_capex = analyst estimates (Bloomberg, only if licensed)")
    symbols: list[str] = Field(default_factory=list, description="TW codes; ['TX'] futures; ['TXO'] options; "
                                                                 "['TWSE','TPEX'] for margin_mkt; empty = all")
    fields: list[str] = Field(default_factory=list, description="e.g. ['foreign_net'], ['per'], ['revenue']")
    last_n_dates: int = Field(20, le=500)


@core_tool("get_series", "Daily per-stock datasets (institutional flows, valuation, monthly revenue, TAIEX futures "
           "day/night, 融資融券, TAIEX options). Wide table: one row per date and symbol.", SeriesArgs)
async def get_series(ctx: ToolContext, a: SeriesArgs):
    df = await asyncio.to_thread(_sdk(ctx).series, a.dataset, a.symbols or None, a.fields or None)
    if df.empty:
        raise LookupError(f"no {a.dataset} data for {a.symbols or 'any symbol'}")
    keep = sorted(df.date.unique())[-a.last_n_dates:]
    w = df[df.date.isin(keep)].pivot_table(index=["date", "symbol"], columns="field", values="value").reset_index()
    src = sorted(df.source.unique())
    return ToolOutput({"dataset": a.dataset, "sources": src, **_df(w, 400)},
                      [{"kind": "series", "dataset": a.dataset, "sources": src, "last": str(keep[-1])}])


class SignalsArgs(BaseModel):
    symbols: list[str] = Field(description="TW codes")


@core_tool("stock_signals", "Chips, valuation and revenue snapshot per stock: foreign/trust/total net buy over 5 and "
           "20 days (lots), foreign buy days in 10, 融資餘額 with 5/20-day change, 融資使用率 and 券資比, PER/PBR/yield and PER percentile over 1y, latest monthly revenue "
           "with YoY/MoM and 3-month average YoY, and how many active ETFs hold it.", SignalsArgs)
async def stock_signals(ctx: ToolContext, a: SignalsArgs):
    from .signals import snapshot
    df = await asyncio.to_thread(snapshot, _sdk(ctx), a.symbols)
    return ToolOutput(_df(df, 150), [{"kind": "signals", "symbols": a.symbols}])


class SentimentArgs(BaseModel):
    lookback_days: int = Field(120, ge=20, le=400, description="Trading days of history for averages and percentiles")


@core_tool("market_sentiment", "Market-wide rebound / washout gauges: TWSE+TPEx 融資餘額 (NT$ 億) with 1/5/20-day "
           "change next to the TAIEX move, 券資比; TAIEX options (TXO) put/call ratios by OI and volume, ATM implied "
           "vol (≈ 台指VIX) with averages and percentiles, call/put OI walls and max pain vs the forward, and "
           "foreign/dealer net OI in calls and puts. Includes a short guide to common readings.", SentimentArgs)
async def market_sentiment(ctx: ToolContext, a: SentimentArgs):
    from .signals import market_sentiment as ms
    out = await asyncio.to_thread(ms, _sdk(ctx), a.lookback_days)
    if not any(k in out for k in ("margin", "options", "options_institutional")):
        raise LookupError("no margin or options data stored yet (python -m harness.fetch sentiment-backfill)")
    return ToolOutput(out, [{"kind": "series", "dataset": d, "sources": ["twse", "tpex", "taifex"],
                             "last": (out.get(k) or {}).get("date")}
                            for d, k in (("margin_mkt", "margin"), ("txo", "options"), ("txo_inst", "options_institutional"))
                            if k in out])


class EtfArgs(BaseModel):
    etf: str | None = Field(None, description="Active ETF code, e.g. '00981A'; omit to search by ticker")
    ticker: str | None = Field(None, description="Which active ETFs hold this TW stock, and how much")
    top: int = Field(15, le=60)


@core_tool("active_etf_holdings", "Holdings of the 30 active ETFs on the organiser's list (latest disclosure): one "
           "ETF's top holdings, or which ETFs hold a ticker. Shows what other active managers own.", EtfArgs)
async def active_etf_holdings(ctx: ToolContext, a: EtfArgs):
    h = await asyncio.to_thread(_sdk(ctx).etf_holdings, a.etf)
    if h.empty:
        raise LookupError("no active-ETF holdings stored yet")
    if a.ticker:
        h = h[h.code == a.ticker].sort_values("weight", ascending=False)
        return {"ticker": a.ticker, "n_etfs": int(h.etf.nunique()), **_df(h, 60)}
    out = h.sort_values(["etf", "weight"], ascending=[True, False]).groupby("etf").head(a.top)
    return ToolOutput(_df(out, 600), [{"kind": "etf_holdings", "etf": a.etf}])


class ActiveShareArgs(BaseModel):
    weights: dict[str, float] = Field(description="Proposed portfolio: ticker → weight of NAV")


@core_tool("active_share", "Active Share of a proposed portfolio against every active ETF's top 15 (contest rule: "
           "must stay ≥ 15%; two days below = disqualified). Lowest values first.", ActiveShareArgs)
async def active_share_tool(ctx: ToolContext, a: ActiveShareArgs):
    from .compliance import active_share
    from .signals import etf_top15
    tops = await asyncio.to_thread(etf_top15, _sdk(ctx))
    if not tops:
        raise LookupError("no active-ETF holdings stored yet")
    rows = sorted(({"etf": e, "active_share": round(active_share(a.weights, t), 4)} for e, t in tops.items()),
                  key=lambda r: r["active_share"])
    return {"min": rows[0], "n_etfs": len(rows), "rows": rows}


class SupplyChainArgs(BaseModel):
    ticker: str


@core_tool("supply_chain", "Supply-chain profile of a TW stock from its latest annual report (MOPS filing; every "
           "relation quotes the filing): products and revenue mix, position, themes, suppliers/customers/competitors "
           "(linked to universe codes), brands named; plus which other filings name it, its peers by market-residual "
           "return correlation, and next-day sensitivity to US AI names.", SupplyChainArgs)
async def supply_chain_tool(ctx: ToolContext, a: SupplyChainArgs):
    from .supply_chain import digest
    d = await asyncio.to_thread(digest, ctx.harness.bb, a.ticker)
    if not d:
        raise LookupError(f"no supply-chain data for {a.ticker} yet")
    prof = ctx.harness.bb.get_artifact("supply_chain", a.ticker)
    src = [{"kind": "doc", "doc_id": prof["content"]["source_doc_id"], "authority": "mops",
            "url": prof["content"]["source_url"]}] if prof else []
    return ToolOutput(d, src)


class ThemeArgs(BaseModel):
    theme: str | None = Field(None, description="One of the theme labels (see list when omitted)")
    brand: str | None = Field(None, description="Or: stocks whose filing names this brand, e.g. 'NVIDIA', 'Apple'")


@core_tool("theme_members", "Which of the 150 stocks belong to a supply-chain theme (e.g. 散熱/液冷, 光通訊/CPO/矽光子) "
           "or name a brand (e.g. NVIDIA) in their annual report. Omit both to list the themes.", ThemeArgs)
async def theme_members(ctx: ToolContext, a: ThemeArgs):
    from .supply_chain import THEMES
    if not a.theme and not a.brand:
        return {"themes": THEMES}
    names = {u["code"]: u["name"] for u in universe()}
    rows = []
    for art in ctx.harness.bb.list_artifacts("supply_chain"):
        p = ctx.harness.bb.get_artifact("supply_chain", art["key"])["content"]
        hit = (a.theme and a.theme in p["themes"]) or \
              (a.brand and any(a.brand.lower() in b.lower() for b in p["brands_mentioned"]))
        if hit:
            rows.append({"code": art["key"], "name": names.get(art["key"]), "ai_exposure": p["ai_exposure"],
                         "themes": p["themes"], "summary": p["summary"][:80]})
    return {"theme": a.theme, "brand": a.brand, "n": len(rows), "members": rows}


class RevisionArgs(BaseModel):
    symbols: list[str] = Field(description="TW codes")


@core_tool("estimate_revisions", "Institutional estimate revisions per stock (CMoney uploads): EPS consensus for this "
           "and next year now vs 1/3/6/12 months ago, consecutive months of up (+) or down (−) revisions, the next "
           "unreported month's revenue estimate and its 1-month change, and the last 6 monthly revenue surprises "
           "(MOPS actual vs the last estimate before release).", RevisionArgs)
async def estimate_revisions(ctx: ToolContext, a: RevisionArgs):
    from .cmoney import revisions
    df = await asyncio.to_thread(revisions, _sdk(ctx), a.symbols)
    if len(df.columns) <= 1:
        raise LookupError("no estimates available (none uploaded yet, or licensing.cmoney_to_llm is false)")
    return ToolOutput(_df(df, 150), [{"kind": "estimates", "symbols": a.symbols, "source": "cmoney"}])


class SqlArgs(BaseModel):
    sql: str = Field(description="Read-only DuckDB SQL over the market DB (see db_schema)")
    max_rows: int = Field(200, le=1000)


@core_tool("sql_query", "Run read-only SQL on the market DB. Not filtered by as-of: add `avail_at <= <as-of>` "
           "yourself. For heavier analysis use run_python or ask Quant for a tool.", SqlArgs)
async def sql_query(ctx: ToolContext, a: SqlArgs):
    df = await asyncio.to_thread(_sdk(ctx).query, a.sql)
    return ToolOutput(_df(df, a.max_rows), [{"kind": "sql", "sql": a.sql}])


class SearchDocsArgs(BaseModel):
    query: str | None = Field(None, description="Keywords (Chinese or English), space separated = OR")
    ticker: str | None = None
    kind: Literal["report", "transcript", "estimates", "news", "data", "filing"] | None = Field(
        None, description="report = broker report, transcript = earnings-call transcript, estimates = estimate sheet")
    since: str | None = Field(None, description="ISO date, e.g. 2026-10-01")
    limit: int = Field(20, le=100)


@core_tool("search_docs", "Search broker/research reports and news. Returns metadata, extracted fields and a "
           "preview; use read_doc for the text.", SearchDocsArgs)
async def search_docs(ctx: ToolContext, a: SearchDocsArgs):
    hits = docs.search(a.query, a.ticker, a.kind, a.since, a.limit)
    if not hits and docs.count() == 0:
        return {"hits": [], "note": "The document store is empty: no reports or news have been ingested yet. "
                                    "Do not search again in this run; rely on market data."}
    for h in hits:   # estimate tables can be long: keep the searched stock's rows, count the rest
        f = json.loads(h["fields"] or "{}")
        est = f.pop("estimates", None)
        if est:
            f["n_estimates"] = len(est)
            if a.ticker:
                f["estimates"] = [e for e in est if e["ticker"] == a.ticker][:60]
        h["fields"] = f
    return {"hits": hits, "tip": "Uploaded estimates by broker and date: ticker_docs(code)."}


class SearchNewsArgs(BaseModel):
    since: str | None = Field(None, description="ISO time; default 16 hours before the run's as-of")
    query: str | None = Field(None, description="Keywords (any of them), e.g. '國安基金 輝達'; empty = all headlines")
    tickers: list[str] = Field(default_factory=list, description="Only items naming these universe codes")
    announcements: bool = Field(True, description="Include 【公告】 company filings")
    offset: int = Field(0, ge=0, description="Page through with next_offset")
    limit: int = Field(150, le=200)


@core_tool("search_news", "Yahoo股市 headlines collected every 10 minutes (最新、台股、國際、美股、科技、研究), newest "
           "first, near-duplicates folded (n_similar). Never later than the run's as-of. Use read_news for an "
           "article's text.", SearchNewsArgs)
async def search_news(ctx: ToolContext, a: SearchNewsArgs):
    from datetime import datetime, timedelta
    from . import news
    as_of = datetime.fromisoformat(ctx.as_of)
    since = a.since or news.default_since(as_of)
    out = await asyncio.to_thread(news.search, ctx.harness.bb, since, ctx.as_of, a.query, a.tickers or None,
                                  a.announcements, a.offset, a.limit)
    if out["total"] == 0 and not a.query and not a.tickers:
        out["note"] = "No headlines stored for this period (the collector may not have run)."
    return ToolOutput(out, [{"kind": "news", "url": news.RSS.format("news"), "since": since, "until": ctx.as_of}])


class ReadNewsArgs(BaseModel):
    news_id: int
    max_chars: int = Field(4000, le=12000)


@core_tool("read_news", "Full text of one news item from search_news (downloaded once, then cached).", ReadNewsArgs)
async def read_news(ctx: ToolContext, a: ReadNewsArgs):
    from . import news
    r = await asyncio.to_thread(news.get, ctx.harness.bb, a.news_id)
    if r is None or r["published_at"] > ctx.as_of:
        raise LookupError(f"no news item {a.news_id} before {ctx.as_of}")
    return ToolOutput({"id": r["id"], "title": r["title"], "published_at": r["published_at"], "link": r["link"],
                       "tickers": [t for t in (r["tickers"] or "").split(",") if t],
                       "text": (r["body"] or r["summary"] or "")[: a.max_chars]},
                      [{"kind": "news", "url": r["link"], "published_at": r["published_at"]}])


class TickerDocsArgs(BaseModel):
    code: str
    since: str | None = Field(None, description="ISO date")


@core_tool("ticker_docs", "Uploaded broker reports, transcripts and estimate sheets on one stock: metadata, rating, "
           "target price, and each broker's EPS/revenue estimate history (revisions over time).", TickerDocsArgs)
async def ticker_docs(ctx: ToolContext, a: TickerDocsArgs):
    return docs.for_ticker(a.code, a.since)


class ReadDocArgs(BaseModel):
    doc_id: int
    offset: int = 0
    length: int = Field(4000, le=12000)


@core_tool("read_doc", "Read part of a stored report or news article.", ReadDocArgs)
async def read_doc(ctx: ToolContext, a: ReadDocArgs):
    d = docs.read(a.doc_id)
    if d is None:
        raise KeyError(f"no doc {a.doc_id}")
    text = d.pop("content") or ""
    d["content"] = docs.RESTRICTED_NOTE if docs.is_restricted(d) else text[a.offset:a.offset + a.length]
    d["content_total_chars"] = len(text)
    return ToolOutput(d, [{"kind": "doc", "doc_id": a.doc_id, "authority": d["authority"], "url": d["url"],
                           "published_at": d["published_at"], "archive_url": d["archive_url"]}])


# ======================================= tool development ==============================================

@core_tool("list_tools", "All tools: core (built-in) and agent-built analytics, with descriptions.", NoArgs)
async def list_tools(ctx: ToolContext, a: NoArgs):
    reg = ctx.harness.registry
    return [{"name": t.name, "origin": t.origin, "description": t.description[:200]}
            for t in reg.tools.values()]


class ToolSourceArgs(BaseModel):
    name: str


@core_tool("get_tool_source", "Source code of an agent-built tool (to reuse, review or improve it).", ToolSourceArgs)
async def get_tool_source(ctx: ToolContext, a: ToolSourceArgs):
    f = ctx.harness.registry.gen_dir / f"{a.name}.py"
    if not f.exists():
        raise KeyError(f"{a.name!r} is not an agent-built tool")
    return f.read_text()


class CreateToolArgs(BaseModel):
    name: str = Field(description="snake_case, 3-40 chars, e.g. 'segment_relative_strength'")
    description: str = Field(description="What it computes, inputs, output columns/units. Other agents read this.")
    parameters: dict = Field(description="JSON Schema (type=object) of the keyword arguments of run()")
    code: str = Field(description=(
        "Python module defining `run(sdk, **params)` returning a DataFrame/dict/list/number, and `test(sdk)` "
        "that asserts correctness (e.g. against hand-computed values on synthetic data). Data only via `sdk`: "
        "sdk.bars(symbol, tf, start, end, last_n), sdk.bars_many(symbols, tf, start, end), sdk.query(sql), "
        "sdk.universe(segment), sdk.segments(), sdk.tool(name)(**params), sdk.as_of. "
        "Allowed imports: " + ", ".join(["numpy", "pandas", "pandas_ta_classic", "math", "statistics",
                                          "datetime", "json", "re", "collections", "itertools", "functools"])))
    example_params: dict = Field(description="Parameters for a real example run shown back to you")
    overwrite: bool = Field(False, description="Replace an existing agent-built tool (version is bumped)")


NAME_RE = re.compile(r"^[a-z][a-z0-9_]{2,39}$")


def _git_commit(file, message: str) -> str:
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True)
    if git("rev-parse", "--verify", "HEAD").returncode != 0:
        return "skipped (repository has no commits yet)"
    rel = str(file.relative_to(ROOT))
    git("add", rel)
    r = git("commit", "-m", message, "--", rel)
    return "committed" if r.returncode == 0 else f"commit failed: {r.stderr.strip()[:200]}"


@core_tool("create_tool", "Build a new analytics tool (or improve one). It is statically checked, its test() and an "
           "example run execute in the sandbox, and only if both pass is it registered for every agent and "
           "committed to git. Check list_tools first to avoid duplicates.", CreateToolArgs)
async def create_tool(ctx: ToolContext, a: CreateToolArgs):
    reg = ctx.harness.registry
    if not ctx.agent.can_create_tools:
        raise PermissionError(f"{ctx.agent.name} cannot create tools; ask quant")
    if not NAME_RE.match(a.name):
        raise ValueError("name must match ^[a-z][a-z0-9_]{2,39}$")
    if a.name in CORE:
        raise ValueError(f"{a.name!r} is a core tool name")
    target = reg.gen_dir / f"{a.name}.py"
    old = reg.tools.get(a.name)
    if old and not a.overwrite:
        raise FileExistsError(f"{a.name!r} exists (v{old.meta.get('version', 1)}); pass overwrite=true to replace")
    if a.parameters.get("type") != "object":
        raise ValueError("parameters must be a JSON Schema with type='object'")
    problems = check_code(a.code)
    if "def run(" not in a.code or "def test(" not in a.code:
        problems.append("code must define run(sdk, **params) and test(sdk)")
    if problems:
        return {"created": False, "problems": problems}

    version = (old.meta.get("version", 1) + 1) if old else 1
    authors = sorted(set((old.meta.get("authors", []) if old else []) + [ctx.agent.name]))
    spec = {"name": a.name, "description": a.description, "parameters": a.parameters, "author": ctx.agent.name,
            "authors": authors, "version": version, "created_at": iso()}
    source = (f'"""Agent-built tool: {a.name} (v{version}, by {ctx.agent.name}). Generated by the harness."""\n'
              f"SPEC = {pprint.pformat(spec, width=110, sort_dicts=False)}\n\n{a.code.strip()}\n")
    staging = path("sandbox_dir") / "staging" / f"{a.name}.py"
    staging.parent.mkdir(parents=True, exist_ok=True)
    staging.write_text(source)

    out = await run_job({"mode": "test", "module_path": str(staging), "params": a.example_params,
                         "as_of": ctx.as_of})
    if not out.get("ok"):
        return {"created": False, "stage": "test/example run", "error": out.get("error"),
                "traceback": out.get("traceback"), "stdout": out.get("stdout")}

    shutil.move(staging, target)
    reg.reload()
    commit = _git_commit(target, f"tool: {'update' if old else 'add'} {a.name} v{version} (by {ctx.agent.name})") \
        if settings()["harness"].get("auto_commit_tools", True) else "auto-commit disabled"
    return {"created": True, "name": a.name, "version": version, "git": commit, "example_result": out["result"]}


class RunPythonArgs(BaseModel):
    code: str = Field(description="Python using `sdk`, `pd`, `np`; assign the answer to `result` (print() goes to "
                                  "stdout). Same import allowlist and sandbox as create_tool. For one-off analysis; "
                                  "build a tool if reusable. sdk API: sdk.bars(symbol, tf='1d'|'60m'|'1w', start=None, "
                                  "end=None, last_n=None) -> DataFrame indexed by ts with open/high/low/close/volume/"
                                  "source (split-adjusted); sdk.bars_many(symbols, tf) -> long DataFrame with symbol, "
                                  "ts; sdk.closes(symbols) -> wide closes; sdk.universe(segment=None); "
                                  "sdk.segments(); sdk.tool(name)(**params); sdk.query(sql); sdk.as_of.")


@core_tool("run_python", "Run one-off sandboxed analysis code over the market DB.", RunPythonArgs)
async def run_python(ctx: ToolContext, a: RunPythonArgs):
    problems = check_code(a.code)
    if problems:
        raise ValueError("; ".join(problems))
    out = await run_job({"mode": "exec", "code": a.code, "as_of": ctx.as_of})
    if not out.get("ok"):
        raise RuntimeError(f"{out.get('error')}\n{out.get('traceback', '')}")
    return ToolOutput({"result": out["result"], "stdout": out.get("stdout", "")},
                      [{"kind": "run_python", "code": a.code}])


class ToolResultArgs(BaseModel):
    call_id: int
    offset: int = 0
    length: int = Field(6000, le=20000)


@core_tool("get_tool_result", "Page through a long, truncated tool result by its call id.", ToolResultArgs)
async def get_tool_result(ctx: ToolContext, a: ToolResultArgs):
    tc = ctx.harness.bb.get_tool_call(a.call_id)
    if tc is None:
        raise KeyError(f"no call #{a.call_id}")
    text = tc["result"] or ""
    return {"call_id": a.call_id, "tool": tc["tool"], "total_chars": len(text),
            "text": text[a.offset:a.offset + a.length]}

