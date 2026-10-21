"""What the Discord bot calls. The Concierge is read-only: questions and uploads never reach the decision agents
as opinions; uploads become data (DataPack, document store) and fulfilled data requests."""
from __future__ import annotations

import json

from . import datapack
from .agent import Harness
from .config import ROOT, iso, path, settings, universe
from .data import docs

WORKFLOW_KINDS = ("day0", "daily")


async def _run(h: Harness, task: str, context: dict | None, meta: dict) -> str:
    run_id = h.start_run("concierge", iso(), meta)
    res = await h.run_agent("concierge", task, run_id, context=context)
    h.bb.end_run(run_id, res.status)
    if res.status != "ok":
        return f"⚠️ 管家沒有完成回答（{res.status}）。"
    return res.result.get("answer") or "（空白回覆）"


async def ask(h: Harness, question: str, history: list[dict] | None = None) -> str:
    ctx = {"recent_conversation": history} if history else None
    return await _run(h, question, ctx, {"source": "discord", "type": "question"})


async def summarize_run(h: Harness, run_id: int) -> str:
    run = h.bb.get_run(run_id)
    if run is None:
        return f"找不到 run #{run_id}。"
    ctx = {"run": run, "agents": h.bb.agent_runs(run_id), "artifacts": h.bb.list_artifacts(run_id=run_id, limit=300),
           "pending_human_requests": pending_requests(h)}
    return await _run(h, (
        f"用 Discord 訊息摘要 run #{run_id}（{run['kind']}，as_of {run['as_of']}，狀態 {run['status']}）的工作："
        "各 Agent 做了什麼、主要產出（方向報告、持股、交易決策、哨兵判斷）、失敗或異常、還缺哪些補充資料。"
        "需要細節時用 read_artifact 讀取。只陳述事實，不加入投資意見。"), ctx,
        {"source": "discord", "type": "summary", "run_id": run_id})


def pending_requests(h: Harness) -> list[dict]:
    """Unanswered data requests, with stock names so nobody has to guess them from a code."""
    names = {u["code"]: u["name"] for u in universe()}
    rows = h.bb.human_requests("open") + h.bb.human_requests("notified")
    for r in rows:
        r["ticker_names"] = {t: names.get(t, "?") for t in json.loads(r["tickers"] or "[]")}
    return rows


def latest_workflow_run(h: Harness) -> dict | None:
    rows = h.bb._all(f"SELECT * FROM runs WHERE kind IN ({','.join('?' * len(WORKFLOW_KINDS))}) "
                     "ORDER BY id DESC LIMIT 1", WORKFLOW_KINDS)
    return rows[0] if rows else None


def status_text(h: Harness) -> str:
    lines = ["**最近的流程**"]
    runs = h.bb._all(f"SELECT * FROM runs WHERE kind IN ({','.join('?' * len(WORKFLOW_KINDS))}) "
                     "ORDER BY id DESC LIMIT 5", WORKFLOW_KINDS)
    lines += [f"- #{r['id']} {r['kind']} as_of {r['as_of'][:16]} → {r['status']}" for r in runs] or ["- （尚無）"]
    try:  # short read-only connection: never block the fetchers' writes
        import duckdb
        con = duckdb.connect(str(path("market_db")), read_only=True)
        try:
            last = con.execute("SELECT tf, max(ts) FROM bars GROUP BY tf ORDER BY tf").fetchall()
        finally:
            con.close()
        lines.append("**市場資料最新K棒** " + "、".join(f"{tf}: {str(v)[:16]}" for tf, v in last))
    except Exception as e:  # the bot must keep working without the market DB
        lines.append(f"市場資料庫：讀取失敗（{type(e).__name__}）")
    dp = datapack.latest()
    lines.append(f"**最新 DataPack** trade_date {dp['trade_date']}（部位日 {dp['as_of_date'] or '尚無結算'}）" if dp
                 else "**最新 DataPack** 尚未上傳")
    port = h.bb.get_artifact("portfolio", "current")
    if port:
        hs = port["content"]["holdings"]
        lines.append(f"**目標持股** v{port['version']}：{len(hs)} 檔，現金目標 {port['content'].get('cash_target')}")
    reqs = pending_requests(h)
    lines.append(f"**待補資料** {len(reqs)} 筆" + ("（`!requests` 查看）" if reqs else ""))
    lines.append(f"**研究報告/新聞庫** {docs.count()} 份")
    lines.append(f"team_id：{settings()['team_id']}")
    return "\n".join(lines)


def dplan_files() -> list:
    d = ROOT / settings()["paths"]["dplan_dir"]
    return sorted(d.glob("D-Plan_*.json")) if d.exists() else []


def strategy_files() -> list:
    d = ROOT / settings()["paths"]["strategy_dir"]
    return sorted(d.glob("*.pdf"), key=lambda p: p.stat().st_mtime) if d.exists() else []


def datapack_text(dp: dict, errors: list[str], warnings: list[str], saved: str | None) -> str:
    s = datapack.summary(dp)
    out = [("✅ DataPack 已存檔" if saved else "❌ DataPack 無法使用") + f"：trade_date **{s['trade_date']}**，"
           f"部位日 {s['as_of_date'] or '尚無結算'}，前日委託 {s['prev_orders']}"]
    if s["nav_tradable"] is not None:
        cr = s["cash_ratio"]
        out.append(f"nav_tradable {s['nav_tradable']:,.0f}，現金比 {cr:.2%}" if cr is not None
                   else f"nav_tradable {s['nav_tradable']:,.0f}，現金比 n/a")
        out.append(f"持股 {s['holdings_count']} 檔" + ("；前五大 " + "、".join(f"{c} {w:.1%}" for c, w in s["top_weights"])
                                                     if s["top_weights"] else ""))
    out.append(f"違規天數 {s['violations']}、異常提示 {s['notices']}")
    out += [f"❌ {e}" for e in errors] + [f"⚠️ {w}" for w in warnings]
    if s["recent_incidents"]:
        out.append("最近紀錄：" + json.dumps(s["recent_incidents"], ensure_ascii=False))
    return "\n".join(out)
