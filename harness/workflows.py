"""Workflows: the initial build (Day 0) and daily maintenance. Compliance/D-Plan assembly plugs in after these."""
from __future__ import annotations

import asyncio
import json
import logging

from .agent import AgentResult, Harness
from .config import settings

log = logging.getLogger(__name__)


async def _fan_out(h: Harness, agent: str, tasks: list[tuple[str, str, dict]], run_id: int, kind: str):
    """Run one agent over many (key, task, context) items with bounded concurrency; store each result."""
    sem = asyncio.Semaphore(settings()["harness"]["concurrency"])
    results: dict[str, AgentResult] = {}

    async def one(key, task, ctx):
        async with sem:
            r = await h.run_agent(agent, task, run_id, context=ctx)
            results[key] = r
            if r.status == "ok":
                h.bb.put_artifact(run_id, agent, kind, key, r.result)

    await asyncio.gather(*(one(*t) for t in tasks))
    return results


async def day0(h: Harness, as_of: str, tickers: list[str] | None = None) -> dict:
    """Director → uptrend screen → Bull/Bear on the analysis list → Trader. Returns a summary of what was produced."""
    run_id = h.start_run("day0", as_of, {"tickers": tickers})
    summary: dict = {"run_id": run_id}
    try:
        # 1. direction
        d = await h.run_agent("director", "根據最新資料撰寫本基金的持股方向報告（初始建倉用）。", run_id)
        if d.status != "ok":
            raise RuntimeError(f"director failed: {d.result}")
        h.bb.put_artifact(run_id, "director", "direction_report", "current", d.result)
        summary["direction"] = {k: d.result[k] for k in ("regime", "stance", "cash_range")}

        # 2. uptrend screen (code, 0 tokens): who gets Bull/Bear reports, with each stock's indicator snapshot
        scr, scr_call = run_screen(h, run_id, as_of)
        listed = [r for r in scr if r["in_list"] and (not tickers or r["code"] in tickers)]
        summary["screen"] = {"n_listed": len(listed),
                             "by_reason": {k: sum(r["reason"] == k for r in listed)
                                           for k in ("uptrend", "core_exempt", "holding")}}

        # 3. bull & bear on the analysis list
        items = [(r["code"], f"針對 {r['code']} {r['name']}（{r['segment']}）撰寫報告。", ctx)
                 for r in listed for ctx in [stock_brief(h, scr, scr_call, r)]]
        bull, bear = await asyncio.gather(
            _fan_out(h, "bull", [(k, t.replace("撰寫報告", "撰寫看多報告"), c) for k, t, c in items], run_id, "bull_report"),
            _fan_out(h, "bear", [(k, t.replace("撰寫報告", "撰寫看空報告"), c) for k, t, c in items], run_id, "bear_report"))
        summary["bull_ok"] = sum(r.status == "ok" for r in bull.values())
        summary["bear_ok"] = sum(r.status == "ok" for r in bear.values())

        # 4. trader builds the initial portfolio
        digest = [{"ticker": k,
                   "bull": {"conviction": bull[k].result.get("conviction"), "summary": bull[k].result.get("summary")}
                   if bull.get(k) and bull[k].status == "ok" else None,
                   "bear": {"conviction": bear[k].result.get("conviction"), "summary": bear[k].result.get("summary")}
                   if bear.get(k) and bear[k].status == "ok" else None}
                  for k, _, _ in items]
        t = await h.run_agent("trader", (
            "從全現金開始建立初始投資組合。先閱讀持股方向報告與下方多空摘要，對有興趣的標的再讀完整報告"
            "（read_artifact kind=bull_report/bear_report），必要時查資料或請 Quant 計算。"
            "只能買進分析名單（analysis_list）內的標的。"), run_id,
            context={"bull_bear_digest": digest, "analysis_list": [k for k, _, _ in items]})
        if t.status != "ok":
            raise RuntimeError(f"trader failed: {t.result}")
        outside = [x["ticker"] for x in t.result["holdings"] if x["ticker"] not in {k for k, _, _ in items}]
        if outside:
            raise RuntimeError(f"trader picked stocks outside the analysis list: {outside}")
        h.bb.put_artifact(run_id, "trader", "portfolio", "current", t.result)
        for hold in t.result["holdings"]:
            h.bb.put_artifact(run_id, "trader", "thesis", hold["ticker"], hold["thesis"])
        summary["portfolio"] = [(x["ticker"], x["sleeve"], x["target_weight"]) for x in t.result["holdings"]]
        summary["cash_target"] = t.result["cash_target"]
        h.bb.end_run(run_id, "ok")
    except Exception as e:
        log.exception("day0 failed")
        summary["error"] = str(e)
        h.bb.end_run(run_id, "failed")
    return summary


async def daily(h: Harness, as_of: str) -> dict:
    """Sentinel → (major changes) Bull/Bear refresh → Trader decision. An empty decision = no-trade day."""
    run_id = h.start_run("daily", as_of)
    summary: dict = {"run_id": run_id}
    try:
        port = h.bb.get_artifact("portfolio", "current")
        if port is None:
            raise RuntimeError("no current portfolio; run day0 first")
        held = [x["ticker"] for x in port["content"]["holdings"]]
        listed = {r["code"] for r in run_screen(h, run_id, as_of, held)[0] if r["in_list"]}
        s = await h.run_agent("sentinel", "檢查今天的新資料是否對持股或市場方向構成重大變化。", run_id,
                              context={"holdings": held})
        if s.status != "ok":
            raise RuntimeError(f"sentinel failed: {s.result}")
        h.bb.put_artifact(run_id, "sentinel", "sentinel_report", as_of[:10], s.result)
        major = [i for i in s.result["items"] if i["level"] == "major"]
        summary["major"] = [(i["scope"], i["reason"]) for i in major]
        if not major:
            summary["decision"] = "no_trade"
            h.bb.end_run(run_id, "ok")
            return summary

        tick = [i["scope"] for i in major if i["scope"] != "market"]
        items = [(k, f"{k} 出現重大變化，請更新報告。", {"change": next(i for i in major if i["scope"] == k)})
                 for k in tick]
        await asyncio.gather(_fan_out(h, "bull", items, run_id, "bull_report"),
                             _fan_out(h, "bear", items, run_id, "bear_report"))
        t = await h.run_agent("trader", (
            "哨兵回報重大變化（見背景資料）。閱讀更新後的多空報告與相關 thesis，決定是否調整持股；"
            "不調整就回傳空的 changes 並說明理由。新買進（BUY）只能從分析名單（analysis_list）挑選。"), run_id,
            context={"major_changes": major, "analysis_list": sorted(listed)}, schema="TradeDecision")
        if t.status != "ok":
            raise RuntimeError(f"trader failed: {t.result}")
        outside = [c.get("ticker") for c in t.result["changes"] if c.get("action") == "BUY" and c.get("ticker") not in listed]
        if outside:
            raise RuntimeError(f"trader bought stocks outside the analysis list: {outside}")
        h.bb.put_artifact(run_id, "trader", "trade_decision", as_of[:10], t.result)
        summary["decision"] = t.result
        h.bb.end_run(run_id, "ok")
    except Exception as e:
        log.exception("daily failed")
        summary["error"] = str(e)
        h.bb.end_run(run_id, "failed")
    return summary


def stock_brief(h: Harness, rows: list[dict], call_id: int, r: dict) -> dict:
    """Pre-assembled Bull/Bear context so the agent doesn't spend steps rediscovering it."""
    from statistics import median
    from .data import docs
    peers = [x for x in rows if x["segment"] == r["segment"] and x.get("r20") is not None]
    by_r20 = sorted(peers, key=lambda x: -x["r20"])
    d = h.bb.get_artifact("direction_report", "current")
    return {
        "note": (f"以下快照與同業統計來自 [call #{call_id}]（程式計算的多頭篩選），引用時 evidence 填 {call_id}，"
                 "不必重算。只在需要額外資料時才呼叫工具。"
                 + ("" if docs.count() else "研究報告/新聞庫目前是空的，不必 search_docs。")),
        "stock": r,
        "segment_peers": {"n": len(peers), "median_r20": median(x["r20"] for x in peers) if peers else None,
                          "median_r60": median(x["r60"] for x in peers if x.get("r60") is not None) if peers else None,
                          "share_uptrend": sum(x["uptrend"] for x in peers) / len(peers) if peers else None,
                          "r20_rank": next((i + 1 for i, x in enumerate(by_r20) if x["code"] == r["code"]), None),
                          "top_by_r20": [x["code"] for x in by_r20[:5]]},
        "direction_report": ({k: d["content"].get(k) for k in ("regime", "stance", "rotation_summary", "core",
                                                                 "satellite", "defensive", "cash_range")}
                             if d else None),
    }


def run_screen(h: Harness, run_id: int, as_of: str, holdings: list[str] | None = None) -> tuple[list[dict], int]:
    """Run the uptrend screen, log it as a tool call (so agents can cite its snapshot as evidence) and store it as
    the day's `screen` artifact. Returns (rows, call id)."""
    from .screen import screen
    from .tools_core import _sdk
    df = screen(_sdk(type("Ctx", (), {"as_of": as_of})), holdings)
    rows = json.loads(df.to_json(orient="records", double_precision=6))
    params = settings()["screen"]
    call_id = h.bb.log_tool_call(run_id, None, "code", "uptrend_screen", {"holdings": holdings or []}, True,
                                 json.dumps(rows, ensure_ascii=False), [{"kind": "screen", "params": params}], 0)
    h.bb.put_artifact(run_id, "code", "screen", as_of[:10], {"params": params, "call_id": call_id, "rows": rows})
    return rows, call_id


def dump(summary: dict) -> str:
    return json.dumps(summary, ensure_ascii=False, indent=2, default=str)
