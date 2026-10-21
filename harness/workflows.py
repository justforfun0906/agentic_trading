"""Workflows: the initial build (Day 0) and daily maintenance. Compliance/D-Plan assembly plugs in after these."""
from __future__ import annotations

import asyncio
import json
import logging

from .agent import AgentResult, Harness
import yaml

from .config import ROOT, code_version, path, settings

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


STRATEGY_TASK = """撰寫本基金要繳交給主辦單位的「ETF 投資策略說明文件」（StrategyDoc）。
主辦單位會在初賽期間比對我們每天的交易，是否與文件宣告的投資主題、理念與主要選股因子有合理關聯；長期偏離會被要求
改善，甚至取消資格。所以只能寫系統**真的會做**的事（見背景資料的 system_facts），不要承諾做不到的事。

格式規則（程式會檢查，不符會退回）：
- name：以「主動」開頭、20 字內、只能用中文或英文字母（不可有數字或符號）。
- theme：一句話、50 字內（含標點）。
- philosophy：100–300 字（含標點），建議 220–290 字；說明為何選此主題、投資邏輯（選股、權重、輪動、風控）與追求的目標。
- selection_factors：3–7 項，每項寫具體因子與「怎麼用」；尚未上線的資料源可以寫「預計於初賽期間納入」。
- portfolio_rules：3–8 條具體、有數字的建構與風控紀律，必須與 system_facts 的規則一致。
內容只能描述 system_facts 列出的機制與資料；data_planned_in_prelims 的項目在理念與因子中都要明確寫成「預計納入」，
不可寫成已在使用；也不要寫 system_facts 沒有的方法（例如波動度加權、停損比例、目標報酬數字）。
不要寫內部工具或程式名稱（讀者是主辦單位），也不要自行加上 system_facts 沒有的條件式承諾（例如「平時零配置」）。
selection_factors 要有一項列出 data_planned_in_prelims，並寫明「預計於初賽期間納入」。
請用你自己的話撰寫。不需要查市場資料；若引用任何數字，必須來自工具結果或 system_facts。"""


def strategy_facts() -> dict:
    """What the system actually does, so the declared strategy can't promise more than the code delivers."""
    cfg, fund = settings(), settings()["fund"]
    seg = {k: len(v) for k, v in yaml.safe_load(path("segments").read_text()).items()}
    return {
        "fund_name_draft": fund["name"],
        "system_facts": {
            "universe": "官方 150 檔；依次產業分類 " + json.dumps(seg, ensure_ascii=False),
            "ai_segments": [k for k in seg if k not in cfg["screen"]["ai_segments_exclude"]],
            "defensive_segments": cfg["screen"]["defensive_segments"],
            "never_bought": "off_theme（塑化、鋼鐵、航運、水泥等非主題類股）不會買進",
            "uptrend_screen": ("新買進只能來自分析名單：收盤 > MA50、MA20 > MA50、MA50 較 10 日前上升、"
                               "20 日平均成交值 ≥ 3 億的 AI 供應鏈與防禦股，加上核心權值股 "
                               f"{cfg['screen']['core_exempt']}"),
            "sleeves": ("核心（台積電與流動性佳的 AI 龍頭）/ 衛星（動能最強的 AI 次產業）/ 防禦（金融、電信與民生必需）/ "
                        "現金；各部位的比例區間由主管 Agent 依市場 regime（risk_on / neutral / risk_off）決定，"
                        "市場轉弱時提高防禦與現金"),
            "process": ("主管 Agent 依總經、美股與費半、次產業輪動決定各部位方向與比例；看多與看空研究員 Agent 對名單內"
                        "每檔撰寫報告；交易員 Agent 決定持股權重並為每檔寫下 thesis 與監控條件；哨兵 Agent 每日比對新資料"
                        "與 thesis，重大變化才觸發調整；所有數字來自記錄在案的工具呼叫"),
            "data_now": "台股 60 分/日/週 K 價量、美股指數與 AI 個股（NVDA、AMD、AVGO、MU、TSM ADR 等）、美債殖利率、匯率",
            "data_planned_in_prelims": "三大法人買賣超、月營收（11/10 前公布）、第三季財報（11/14 前）、本益比、研究報告評等與 EPS 修正、新聞",
            "targets_soft": fund["guidance"],
            "hard_limits": "持股 20–30 檔、現金 0–25%、台積電 ≤ 25%、其他個股 ≤ 10%、整張、只做多、"
                           "對每檔主動式 ETF 前 15 大持股的 Active Share ≥ 15%",
            "ai_sleeves_min": "核心 + 衛星合計 ≥ 60%",
        }}


async def strategy_doc(h: Harness, as_of: str) -> dict:
    """Director writes the ETF strategy document; code validates it, renders the PDF and checks it reads back."""
    from .schemas import StrategyDoc
    from .strategy_pdf import check_pdf, render
    run_id = h.start_run("strategy_doc", as_of)
    summary: dict = {"run_id": run_id}
    try:
        d = await h.run_agent("director", STRATEGY_TASK, run_id, context=strategy_facts(), schema="StrategyDoc")
        if d.status != "ok":
            raise RuntimeError(f"director failed: {d.result}")
        doc = StrategyDoc.model_validate(d.result)
        team = settings()["team_id"]
        team_label = "" if str(team).endswith("XXX") else team
        out = ROOT / settings()["paths"]["strategy_dir"] / f"ETF投資策略說明文件_{team_label or 'TEAM'}_{as_of[:10]}.pdf"
        ref = f"run #{run_id} / agent run #{d.agent_run_id} / {code_version()}"
        render(doc, out, team_label, as_of, ref)
        chk = check_pdf(out, doc)
        if not all(chk["fields_found"].values()) or chk["ink_ratio"] < 0.005:
            raise RuntimeError(f"rendered PDF failed the read-back check: {chk}")
        h.bb.put_artifact(run_id, "director", "strategy_doc", "current",
                          {**doc.model_dump(mode="json"), "pdf": str(out), "check": chk, "team_label": team_label,
                           "generated_ref": ref})
        summary.update({"pdf": str(out), "check": chk, "doc": doc.model_dump(mode="json"),
                        "tokens": [d.usage.input_tokens, d.usage.output_tokens]})
        h.bb.end_run(run_id, "ok")
    except Exception as e:
        log.exception("strategy_doc failed")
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
