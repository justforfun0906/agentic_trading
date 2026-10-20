"""Workflows: the initial build (Day 0) and daily maintenance. Compliance/D-Plan assembly plugs in after these."""
from __future__ import annotations

import asyncio
import json
import logging

from .agent import AgentResult, Harness
from .config import settings, universe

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
    """Director → Quant pack → Bull/Bear for every stock → Trader. Returns a summary of what was produced."""
    run_id = h.start_run("day0", as_of, {"tickers": tickers})
    summary: dict = {"run_id": run_id}
    try:
        # 1. direction
        d = await h.run_agent("director", "根據最新資料撰寫本基金的持股方向報告（初始建倉用）。", run_id)
        if d.status != "ok":
            raise RuntimeError(f"director failed: {d.result}")
        h.bb.put_artifact(run_id, "director", "direction_report", "current", d.result)
        summary["direction"] = {k: d.result[k] for k in ("regime", "stance", "cash_range")}

        # 2. quant pack shared by Bull/Bear/Trader
        q = await h.run_agent("quant", (
            "為全部 150 檔標的準備標準指標包並存成工具（若尚無）：近 5/20/60/120 日報酬、20/60 日波動度、"
            "收盤相對 MA20/MA50/MA120、MA20>MA50 趨勢旗標、20 日平均成交值、52 週高點距離，"
            "以及各 segment 的中位數動能與站上 MA50 比例。回覆時說明工具名稱與欄位。"), run_id)
        if q.status == "ok":
            h.bb.put_artifact(run_id, "quant", "quant_pack", "day0", q.result)
        summary["quant"] = q.status

        # 3. bull & bear on every stock
        stocks = [u for u in universe() if not tickers or u["code"] in tickers]
        items = [(u["code"], f"針對 {u['code']} {u['name']}（{u['segment']}）撰寫報告。", {"stock": u})
                 for u in stocks]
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
            "（read_artifact kind=bull_report/bear_report），必要時查資料或請 Quant 計算。"), run_id,
            context={"bull_bear_digest": digest})
        if t.status != "ok":
            raise RuntimeError(f"trader failed: {t.result}")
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
            "不調整就回傳空的 changes 並說明理由。"), run_id, context={"major_changes": major}, schema="TradeDecision")
        if t.status != "ok":
            raise RuntimeError(f"trader failed: {t.result}")
        h.bb.put_artifact(run_id, "trader", "trade_decision", as_of[:10], t.result)
        summary["decision"] = t.result
        h.bb.end_run(run_id, "ok")
    except Exception as e:
        log.exception("daily failed")
        summary["error"] = str(e)
        h.bb.end_run(run_id, "failed")
    return summary


def dump(summary: dict) -> str:
    return json.dumps(summary, ensure_ascii=False, indent=2, default=str)
