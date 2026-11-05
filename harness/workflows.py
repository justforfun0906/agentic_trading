"""Workflows: the initial build (Day 0) and daily maintenance. Compliance/D-Plan assembly plugs in after these."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta

from . import compliance
from .agent import AgentResult, Harness
import yaml

from .config import ROOT, code_version, iso, now_tpe, path, settings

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
    started = iso()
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
        sig, sig_call = run_signals(h, run_id, as_of, [r["code"] for r in listed])
        items = [(r["code"], f"針對 {r['code']} {r['name']}（{r['segment']}）撰寫報告。", ctx)
                 for r in listed for ctx in [stock_brief(h, scr, scr_call, r, {**sig.get(r["code"], {}),
                                                                               "evidence_call": sig_call})]]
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
        listed_set = {k for k, _, _ in items}
        try:
            weights, cnotes = enforce_compliance(h, run_id, t.result, set(), listed_set, as_of)
        except RuntimeError as e:     # one chance for the Trader to fix what needs judgment
            t = await h.run_agent("trader", (
                f"你的初始投資組合未通過合規檢查：{e}。請修正後重新提交完整的投資組合（只能從分析名單選股）。"), run_id,
                context={"bull_bear_digest": digest, "analysis_list": sorted(listed_set),
                         "previous": t.result})
            if t.status != "ok":
                raise RuntimeError(f"trader failed on the compliance retry: {t.result}")
            weights, cnotes = enforce_compliance(h, run_id, t.result, set(), listed_set, as_of)
        summary["compliance_notes"] = cnotes
        h.bb.put_artifact(run_id, "trader", "portfolio", "current", t.result)
        for hold in t.result["holdings"]:
            h.bb.put_artifact(run_id, "trader", "thesis", hold["ticker"], hold["thesis"])
        summary["portfolio"] = [(x["ticker"], x["sleeve"], weights.get(x["ticker"])) for x in t.result["holdings"]]
        summary["cash_target"] = round(1 - sum(weights.values()), 4)
        summary["dplan"] = await make_dplan(h, run_id, as_of, weights, tuple(d.result["cash_range"]), started)
        h.bb.end_run(run_id, "ok" if summary["dplan"]["file"] else "failed")
    except Exception as e:
        log.exception("day0 failed")
        summary["error"] = str(e)
        try:   # still leave a validated plan behind if one is possible
            summary["dplan"] = await make_dplan(h, run_id, as_of, None, (0.0, 0.25), started, failure=str(e)[:80])
        except Exception as e2:
            summary["dplan_error"] = str(e2)
        h.bb.end_run(run_id, "failed")
    return summary


OVERNIGHT_TASK = ("隔夜檢查（Run B）：昨晚 Run A 之後新增的資料只有美股收盤與台指期夜盤。判斷它們是否對持股或市場方向"
                  "構成重大變化；門檻比 Run A 高，只有明顯衝擊（例如費半或輝達大跌、夜盤大幅偏離）才算 major。"
                  "Run A 的決定在背景資料 run_a。")


async def daily(h: Harness, as_of: str, overnight: bool = False, run_a: dict | None = None) -> dict:
    """Sentinel → (major changes) Bull/Bear refresh → Trader decision. An empty decision = no-trade day.
    overnight=True is Run B: with no major change it writes nothing, so Run A's D-Plan stays the submitted one."""
    run_id = h.start_run("daily", as_of, {"phase": "B" if overnight else "A"})
    started = iso()
    summary: dict = {"run_id": run_id, "phase": "B" if overnight else "A"}
    try:
        port = h.bb.get_artifact("portfolio", "current")
        if port is None:
            raise RuntimeError("no current portfolio; run day0 first")
        from . import datapack
        fixed_port, drift = reconcile(port["content"], datapack.latest())
        if drift:
            summary["drift"] = [(i["scope"], i["reason"]) for i in drift]
            log.warning("target portfolio differs from the DataPack: %s", [i["scope"] for i in drift])
        held = [x["ticker"] for x in fixed_port["holdings"]]
        listed = {r["code"] for r in run_screen(h, run_id, as_of, held)[0] if r["in_list"]}
        s = await h.run_agent("sentinel", OVERNIGHT_TASK if overnight else "檢查今天的新資料是否對持股或市場方向構成重大變化。",
                              run_id, context={"holdings": held, **({"run_a": run_a} if overnight else {})})
        if s.status != "ok":
            raise RuntimeError(f"sentinel failed: {s.result}")
        h.bb.put_artifact(run_id, "sentinel", "sentinel_report", as_of[:10] + ("B" if overnight else ""), s.result)
        major = [i for i in s.result["items"] if i["level"] == "major"]
        d = h.bb.get_artifact("direction_report", "current")
        new_direction = bool(d and d["created_at"] > port["created_at"])
        if not overnight and not new_direction and any(i["scope"] == "market" for i in major):
            # the book is one concentrated bet: a market-level change can't wait for the weekly Director
            summary["director"] = await director_refresh(h, as_of)
            d = h.bb.get_artifact("direction_report", "current")
            new_direction = bool(d and d["created_at"] > port["created_at"])
        focus = (d["content"] if d else {}).get("focus")
        if not overnight and new_direction:
            # the Trader reviews the book against the new direction
            major.append({"scope": "market", "level": "major", "reason": "持股方向報告已更新，請依新的主力押注重建持股與現金"})
        if not overnight:   # Run A re-decides trades that never happened; Run B only watches the real book
            major += [i for i in drift if i["scope"] not in {m["scope"] for m in major}]
        summary["major"] = [(i["scope"], i["reason"]) for i in major]
        if not major and overnight:
            summary["decision"] = "keep_run_a"
            h.bb.end_run(run_id, "ok")
            return summary
        if not major:
            summary["decision"] = "no_trade"
            summary["dplan"] = await make_dplan(h, run_id, as_of, None, (0.0, 0.25), started,
                                                failure="哨兵判斷無重大變化")
            h.bb.end_run(run_id, "ok")
            return summary

        tick = [i["scope"] for i in major if i["scope"] != "market"]
        items = [(k, f"{k} 出現重大變化，請更新報告。", {"change": next(i for i in major if i["scope"] == k)})
                 for k in tick]
        if not overnight and new_direction and focus:   # the names the new bet will buy need current reports
            seg = compliance.segments()
            items += [(k, f"{k} 屬於新的主力押注族群 {focus['segments']}，請更新報告。", {"change": focus})
                      for k in sorted(listed - set(tick)) if seg.get(k) in focus["segments"]]
        await asyncio.gather(_fan_out(h, "bull", items, run_id, "bull_report"),
                             _fan_out(h, "bear", items, run_id, "bear_report"))
        t = await h.run_agent("trader", (
            "哨兵回報重大變化（見背景資料）。閱讀更新後的多空報告與相關 thesis，決定是否調整持股；"
            "不調整就回傳空的 changes 並說明理由。新買進（BUY）只能從分析名單（analysis_list）挑選。"), run_id,
            context={"major_changes": major, "analysis_list": sorted(listed), "focus": focus}, schema="TradeDecision")
        if t.status != "ok":
            raise RuntimeError(f"trader failed: {t.result}")
        current = current_weights(port["content"])

        def targets_of(decision: dict) -> dict[str, float]:
            targets = dict(current)
            for c in decision["changes"]:
                targets[c["ticker"]] = 0.0 if c.get("action") == "SELL_ALL" else float(c.get("target_weight") or 0)
            return targets

        if t.result["changes"]:
            try:   # rebuilding into a concentrated book is easy to get wrong: one chance to fix it, as in day0
                fake = {"holdings": [{"ticker": k, "target_weight": v} for k, v in targets_of(t.result).items() if v > 0]}
                enforce_compliance(h, run_id, fake, set(held), listed, as_of)
            except RuntimeError as e:
                t = await h.run_agent("trader", (
                    f"你的調整未通過合規檢查：{e}。請修正後重新提交完整的 changes。"), run_id,
                    context={"major_changes": major, "analysis_list": sorted(listed), "focus": focus,
                             "previous": t.result}, schema="TradeDecision")
                if t.status != "ok":
                    raise RuntimeError(f"trader failed on the compliance retry: {t.result}")
        outside = [c.get("ticker") for c in t.result["changes"] if c.get("action") == "BUY" and c.get("ticker") not in listed]
        if outside:
            raise RuntimeError(f"trader bought stocks outside the analysis list: {outside}")
        h.bb.put_artifact(run_id, "trader", "trade_decision", as_of[:10], t.result)
        for u in t.result.get("thesis_updates", []):
            if u.get("ticker") and u.get("thesis"):
                h.bb.put_artifact(run_id, "trader", "thesis", u["ticker"], u["thesis"])
        summary["decision"] = t.result
        if not t.result["changes"] and overnight:
            summary["decision"] = "keep_run_a"     # Run A's plan already holds everything as is
        elif not t.result["changes"]:
            summary["dplan"] = await make_dplan(h, run_id, as_of, None, (0.0, 0.25), started,
                                                failure="交易員判斷維持現有部位")
            if drift and summary["dplan"]["file"]:   # the Trader accepted the real book: make it the target
                h.bb.put_artifact(run_id, "code", "portfolio", "current", fixed_port)
        else:
            targets = targets_of(t.result)
            fake = {"holdings": [{"ticker": k, "target_weight": v} for k, v in targets.items() if v > 0]}
            weights, cnotes = enforce_compliance(h, run_id, fake, set(held), listed, as_of)
            weights.update({k: 0.0 for k, v in targets.items() if v == 0})
            summary["compliance_notes"] = cnotes
            summary["dplan"] = await make_dplan(h, run_id, as_of, weights, (0.0, 0.25), started)
            if summary["dplan"]["file"] and not summary["dplan"]["no_trade"]:
                h.bb.put_artifact(run_id, "trader", "portfolio", "current",
                                  updated_portfolio(fixed_port, weights, t.result))
        h.bb.end_run(run_id, "ok" if summary.get("decision") == "keep_run_a" or summary["dplan"]["file"] else "failed")
    except Exception as e:
        log.exception("daily failed")
        summary["error"] = str(e)
        if overnight:      # Run B never replaces Run A's plan with a fallback
            h.bb.end_run(run_id, "failed")
            return summary
        try:
            summary["dplan"] = await make_dplan(h, run_id, as_of, None, (0.0, 0.25), started, failure=str(e)[:80])
        except Exception as e2:
            summary["dplan_error"] = str(e2)
        h.bb.end_run(run_id, "failed")
    return summary


async def director_refresh(h: Harness, as_of: str) -> dict:
    """Weekly: the Director rewrites the direction report; the next Run A has the Trader review against it."""
    run_id = h.start_run("director", as_of)
    port = h.bb.get_artifact("portfolio", "current")
    held = [x["ticker"] for x in port["content"]["holdings"]] if port else []
    capacity = compliance.focus_capacity({r["code"] for r in run_screen(h, run_id, as_of, held)[0] if r["in_list"]})
    context = {"previous": (h.bb.get_artifact("direction_report", "current") or {}).get("content"),
               "focus_capacity": capacity}
    d = await h.run_agent("director", "每週更新：根據最新資料重寫本基金的持股方向報告（regime、stance、各部位權重區間、"
                                      "現金區間）。與上一版差異大時，在 change_triggers 說明原因。", run_id, context=context)
    short = compliance.focus_shortfall(d.result["focus"], capacity) if d.status == "ok" else None
    if short:      # the Trader can't build this: it would end in a no-trade plan
        d = await h.run_agent("director", f"你的方向報告無法執行：{short}。請依背景資料 focus_capacity 改選或加入族群"
                                          "（最多 2 個），重新提交完整報告。", run_id, context={**context, "previous": d.result})
        short = compliance.focus_shortfall(d.result["focus"], capacity) if d.status == "ok" else None
        if short:
            log.error("director: %s", short)
            d = AgentResult(d.agent_run_id, "failed", {"error": short}, d.usage)
    if d.status == "ok":
        h.bb.put_artifact(run_id, "director", "direction_report", "current", d.result)
    h.bb.end_run(run_id, d.status)
    return {"run_id": run_id, "status": d.status,
            **({k: d.result[k] for k in ("regime", "stance", "cash_range")} if d.status == "ok" else {})}


def updated_portfolio(port: dict, weights: dict[str, float], decision: dict) -> dict:
    """The target portfolio after a daily trade: new weights, sold names dropped, bought names added."""
    theses = {u["ticker"]: u["thesis"] for u in decision.get("thesis_updates", []) if u.get("ticker")}
    sleeve = {c["ticker"]: c.get("sleeve") for c in decision["changes"] if c.get("ticker")}
    old = {x["ticker"]: x for x in port["holdings"]}
    holdings = []
    for t, w in sorted(weights.items(), key=lambda kv: -kv[1]):
        if w <= 0:
            continue
        x = dict(old.get(t) or {"ticker": t, "sleeve": sleeve.get(t) or "satellite"})
        x["target_weight"] = w
        if t in theses:
            x["thesis"] = theses[t]
        holdings.append(x)
    return {**port, "holdings": holdings, "cash_target": max(0.0, 1 - sum(x["target_weight"] for x in holdings)),
            "rationale": decision.get("rationale", port.get("rationale"))}


def reconcile(port: dict, dp: dict | None) -> tuple[dict, list[dict]]:
    """Compare the target portfolio with the DataPack's actual holdings. They differ when a D-Plan was not
    submitted or its orders were voided: the target already assumes the trade happened. Returns the target
    portfolio corrected to what is really held (actual weights for names missing from it, unfilled buys dropped)
    and one major item per mismatched ticker so the Trader decides again."""
    if not dp or dp.get("holdings") is None:
        return port, []
    actual = {x["code"]: float(x.get("tradable_weight") or 0) for x in dp["holdings"] if x.get("shares")}
    target = {x["ticker"]: x for x in port["holdings"]}
    outcome = (dp.get("prev_day_orders") or {}).get("outcome")
    why = f"（前一日委託結果：{outcome}，可能是 D-Plan 未繳交或委託無效）" if outcome else ""
    items = []
    for t in sorted(set(actual) - set(target)):
        items.append({"scope": t, "level": "major", "reason": (
            f"{t} 仍實際持有（權重 {actual[t]:.2%}），但目標持股已不含它：先前的賣出沒有生效{why}。"
            "請重新判斷是否賣出。")})
    for t in sorted(set(target) - set(actual)):
        items.append({"scope": t, "level": "major", "reason": (
            f"{t} 在目標持股中（目標權重 {float(target[t].get('target_weight') or 0):.2%}），但實際沒有持有："
            f"先前的買進沒有生效{why}。請重新判斷是否買進。")})
    if not items:
        return port, []
    holdings = [dict(target[t]) for t in target if t in actual]
    for t in sorted(set(actual) - set(target)):
        holdings.append({"ticker": t, "sleeve": "satellite", "target_weight": actual[t]})
    fixed = {**port, "holdings": holdings,
             "cash_target": max(0.0, 1 - sum(float(x.get("target_weight") or 0) for x in holdings))}
    return fixed, items


def current_weights(port: dict) -> dict[str, float]:
    """Actual weights from the latest DataPack when there is one, else the last target portfolio."""
    from . import datapack
    dp = datapack.latest()
    if dp and dp.get("holdings"):
        return {x["code"]: x["tradable_weight"] for x in dp["holdings"] if x.get("tradable_weight")}
    return {x["ticker"]: x["target_weight"] for x in port["holdings"]}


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
凡是描述新買進條件的地方（理念、因子、規則），都要同時寫明核心權值股豁免（列出代號），否則買進未達多頭排列的核心股會與文件矛盾。
philosophy 請控制在 200–270 字，保留緩衝。不要使用英文內部代號（例如 ballast、off_theme、segment 名稱）。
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
            "uptrend_screen": ("新買進只能來自分析名單：均線多頭排列（5 日 > 20 日 > 50 日均線）且"
                               "20 日平均成交值 ≥ 3 億的 AI 供應鏈與防禦股，加上核心權值股 "
                               f"{cfg['screen']['core_exempt']}"),
            "sleeves": ("核心（台積電與流動性佳的 AI 龍頭）/ 衛星（動能最強的 AI 次產業）/ 防禦（金融、電信與民生必需）/ "
                        "現金；主管 Agent 依市場 regime（risk_on / neutral / risk_off）選定單一主力族群集中押注，"
                        "市場轉弱時改押防禦族群並提高現金"),
            "process": ("主管 Agent 依總經、美股與費半、次產業輪動決定各部位方向與比例；看多與看空研究員 Agent 對名單內"
                        "每檔撰寫報告；交易員 Agent 決定持股權重並為每檔寫下 thesis 與監控條件；哨兵 Agent 每日比對新資料"
                        "與 thesis，重大變化才觸發調整；所有數字來自記錄在案的工具呼叫"),
            "data_now": "台股 60 分/日/週 K 價量、美股指數與 AI 個股（NVDA、AMD、AVGO、MU、TSM ADR 等）、美債殖利率、匯率",
            "data_planned_in_prelims": "三大法人買賣超、月營收（11/10 前公布）、第三季財報（11/14 前）、本益比、研究報告評等與 EPS 修正、新聞",
            "targets_soft": fund["guidance"],
            "hard_limits": "持股 20–30 檔、現金 0–25%、台積電 ≤ 25%、其他個股 ≤ 10%、整張、只做多、"
                           "對每檔主動式 ETF 前 15 大持股的 Active Share ≥ 15%",
            "concentration": "主力押注 1–2 個族群、占淨值 ≥ 60%；其餘持股每檔 ≤ 1.5%，僅滿足檔數下限；防禦時改押與科技股反向的電信民生或金融",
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


def stock_brief(h: Harness, rows: list[dict], call_id: int, r: dict, signals: dict | None = None) -> dict:
    """Pre-assembled Bull/Bear context so the agent doesn't spend steps rediscovering it."""
    from statistics import median
    from .data import docs
    peers = [x for x in rows if x["segment"] == r["segment"] and x.get("r20") is not None]
    by_r20 = sorted(peers, key=lambda x: -x["r20"])
    d = h.bb.get_artifact("direction_report", "current")
    return {
        "note": (f"以下快照與同業統計來自 [call #{call_id}]（程式計算的多頭篩選），引用時 evidence 填 {call_id}，"
                 "不必重算。只在需要額外資料時才呼叫工具。"
                 + ("" if docs.count() else "研究報告/新聞庫目前是空的，不必 search_docs。")
                 + "uploaded_research 是團隊上傳資料的索引（評等、目標價、預估上修/下修）；要引用其中的數字，"
                   "先呼叫 ticker_docs 取得 call 編號。human_data 是向團隊要過的資料：supplied 已提供（note 寫了 doc 編號，"
                   "用 read_doc 讀），pending 還在等，不要重複要。"),
        "stock": r,
        "chips_valuation_revenue": signals,
        "supply_chain": supply_digest(h, r["code"]),
        "uploaded_research": docs.for_ticker(r["code"], since=(now_tpe() - timedelta(days=120)).date().isoformat()),
        "human_data": h.bb.requests_for(r["code"]),
        "segment_peers": {"n": len(peers), "median_r20": median(x["r20"] for x in peers) if peers else None,
                          "median_r60": median(x["r60"] for x in peers if x.get("r60") is not None) if peers else None,
                          "share_uptrend": sum(x["uptrend"] for x in peers) / len(peers) if peers else None,
                          "r20_rank": next((i + 1 for i, x in enumerate(by_r20) if x["code"] == r["code"]), None),
                          "top_by_r20": [x["code"] for x in by_r20[:5]]},
        "direction_report": ({k: d["content"].get(k) for k in ("regime", "stance", "rotation_summary", "core",
                                                                 "satellite", "defensive", "cash_range")}
                             if d else None),
    }


def supply_digest(h: Harness, code: str) -> dict | None:
    from .supply_chain import digest
    d = digest(h.bb, code)
    if d:
        d["note"] = "來自年報（MOPS）與價量計算；需要引用時呼叫 supply_chain 工具取得 call id"
    return d


def run_signals(h: Harness, run_id: int, as_of: str, codes: list[str]) -> tuple[dict[str, dict], int]:
    """Chips/valuation/revenue snapshot for `codes`, logged as a tool call so agents can cite it."""
    from .signals import snapshot
    from .tools_core import _sdk
    df = snapshot(_sdk(type("Ctx", (), {"as_of": as_of})), codes)
    rows = json.loads(df.to_json(orient="records", double_precision=6))
    call_id = h.bb.log_tool_call(run_id, None, "code", "stock_signals", {"symbols": codes}, True,
                                 json.dumps(rows, ensure_ascii=False), [{"kind": "signals"}], 0)
    return {x["code"]: x for x in rows}, call_id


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


# ======================================= compliance + D-Plan ==========================================
NARRATIVE_TASK = """為明天的 D-Plan 撰寫決策說明（DPlanNarrative）。持股權重已經決定（見背景資料 decisions / unchanged），
你只負責說明「為什麼」：
1. market_view：引用市場層級的事實（mkt:*、seg:*）判斷 regime 與 stance，logic 寫出推導，counter_evidence 寫反方訊號。
2. inferences：每一檔 decisions 與 unchanged 的股票都必須被至少一筆推論涵蓋（tickers 欄位）。相關股票可合併為一筆。
   premise_keys 只能使用 fact_book 裡存在的 key（stk:代號、seg:次產業、mkt:指標），logic 要連結事實與本基金宣告的
   投資理念與選股因子（趨勢篩選、次產業輪動、核心/衛星/防禦/現金），並參考 theses 的持有理由。
   SELL_ALL / TRIM 要說明為何減碼或讓位；BUY / ADD 要說明為何現在進場。
只能使用 fact_book 的數字；不得引用 fact_book 以外的數據。"""


def enforce_compliance(h: Harness, run_id: int, port: dict, held: set[str], listed: set[str],
                       as_of: str) -> tuple[dict, list[str]]:
    """Check the Trader's targets; repair what code may repair. Returns ({ticker: weight}, notes); raises if the
    portfolio still breaks a rule that needs judgment (holdings count, Active Share)."""
    from . import dplan_build
    from .signals import etf_top15
    from .tools_core import _sdk
    sdk = _sdk(type("Ctx", (), {"as_of": as_of}))
    tops = etf_top15(sdk)
    weights = {x["ticker"]: x["target_weight"] for x in port["holdings"]}
    d = h.bb.get_artifact("direction_report", "current")
    focus = (d["content"] if d else {}).get("focus")
    td = dplan_build.next_trade_date(as_of)
    book, _ = dplan_build.book_from(dplan_build.load_datapack(td), sdk, td, list(weights))
    lot = {t: 1000 * book.prev_close[t] / book.nav for t in weights if t in book.prev_close}
    rules = dict(focus=focus, lot=lot)
    v = compliance.check(weights, held=held, analysis_list=listed, etf_top15=tops, **rules)
    notes = [f"violation: {x}" for x in v] + ([] if tops else ["warning: no active-ETF holdings, Active Share unchecked"])
    if v:
        weights, fixes = compliance.repair(weights, held=held, analysis_list=listed, **rules)
        notes += [f"repair: {x}" for x in fixes]
        left = compliance.check(weights, held=held, analysis_list=listed, etf_top15=tops, **rules)
        if left:
            raise RuntimeError("compliance: " + "; ".join(map(str, left)))
    h.bb.put_artifact(run_id, "code", "compliance", "latest", {"weights": weights, "notes": notes})
    return weights, notes


async def make_dplan(h: Harness, run_id: int, as_of: str, targets: dict[str, float] | None,
                     cash_range: tuple[float, float], started: str, failure: str | None = None) -> dict:
    """Build, validate and write the D-Plan. targets=None → the no-trade plan (keep everything)."""
    from . import dplan, dplan_build
    from .facts import FactBook
    from .screen import screen as run_screen_df
    from .tools_core import _sdk
    sdk = _sdk(type("Ctx", (), {"as_of": as_of}))
    trade_date = dplan_build.next_trade_date(as_of)
    dpk = dplan_build.load_datapack(trade_date)
    book, notes = dplan_build.book_from(dpk, sdk, trade_date, list(targets or {}))
    scr = run_screen_df(sdk, sorted(book.holdings))
    fb = FactBook(sdk)
    fb.market()
    if targets is None:
        decisions, unchanged = [], sorted(book.holdings)
    else:
        decisions, unchanged = dplan_build.plan_decisions(targets, book)
    tickers = sorted({d["ticker"] for d in decisions} | set(unchanged))
    from .signals import snapshot as signals_snapshot
    fb.stocks(scr, tickers, signals_snapshot(sdk, tickers) if tickers else None)
    seg_of = dict(zip(scr.code, scr.segment))
    fb.segments(scr, sorted({seg_of[t] for t in tickers if t in seg_of}))

    narrative = None
    if targets is not None and tickers:
        theses = {}
        for t in tickers:
            a = h.bb.get_artifact("thesis", t)
            if a:
                theses[t] = a["content"].get("why_hold")
        ctx = {"trade_date": trade_date, "decisions": decisions, "unchanged": unchanged, "theses": theses,
               "fact_book": fb.catalogue()}
        task = NARRATIVE_TASK
        for attempt in range(2):
            r = await h.run_agent("trader", task, run_id, context=ctx, schema="DPlanNarrative")
            if r.status != "ok":
                notes.append(f"narrative attempt {attempt + 1}: {r.status}")
                continue
            covered = {t for x in r.result["inferences"] for t in x["tickers"]}
            cited = {k for x in r.result["inferences"] for k in x["premise_keys"]} | set(r.result["market_view"]["basis_keys"])
            unknown = sorted(cited - set(fb.facts))
            missing = sorted(set(tickers) - covered)
            if not missing and not unknown:
                narrative = r.result
                break
            notes.append(f"narrative attempt {attempt + 1}: missing {missing}, unknown keys {unknown}")
            task = (NARRATIVE_TASK + f"\n\n上一版被退回：未涵蓋 {missing}；不存在的 key {unknown}。請修正後重交完整版本。")
    if narrative is None:
        if targets is not None:
            failure = failure or "決策說明未完成"
        decisions, unchanged = [], sorted(book.holdings)
        narrative = dplan_build.no_trade_narrative(fb, book, failure or "no-trade")
        notes.append(f"no-trade plan: {failure}")

    meta = dplan_build.metadata(h, run_id, started)
    plan, more = dplan_build.assemble(book, fb, narrative, decisions, unchanged, cash_range, meta)
    notes += more
    issues = dplan.validate(plan, book, dplan.filename(book.team_id, book.trade_date))
    out = None
    if not issues:
        out = str(dplan.write(plan))
    else:
        rej = ROOT / settings()["paths"]["dplan_dir"] / "rejected" / dplan.filename(book.team_id, book.trade_date)
        rej.parent.mkdir(parents=True, exist_ok=True)
        rej.write_text(json.dumps(plan, ensure_ascii=False, indent=2))
        notes.append(f"plan failed validation; saved to {rej}")
    record = {"trade_date": trade_date, "file": out, "issues": [str(i) for i in issues], "notes": notes,
              "n_orders": len(plan["orders"]), "posture": plan["market_view"]["posture"],
              "datapack": bool(dpk), "no_trade": not decisions, "failure": failure}
    h.bb.put_artifact(run_id, "code", "dplan", trade_date, {**record, "plan": plan})
    return record
