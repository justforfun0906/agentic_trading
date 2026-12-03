"""Agent context and long-term memory: keeps long-running agents from forgetting (amnesia) and from treating stale
or half-read context as fact (hallucination).

Every agent run starts cold (system prompt + task + background JSON). Over weeks three things went wrong or could:
the background JSON was cut at a fixed length mid-object; a long tool loop kept every tool result, so the model's
window filled and early facts dropped out; and nothing carried over between runs except the latest artifacts, so the
team forgot what it decided last week and whether that worked. This module is the fix, in four parts:

1. pack_context(): the background JSON is shrunk to the budget structurally (long lists keep their head, long
   strings are clipped, the largest branch shrinks first), so it is always valid JSON, and the agent is told what was
   left out and how to fetch it. Nothing is cut silently.
2. compact_history(): inside a run, when the conversation passes `loop_budget_chars`, the oldest tool results are
   replaced by a stub naming the call id. The call stays citable as evidence and is re-read with `get_tool_result`.
3. A memory table on the blackboard, with four kinds:
     decision  code: every Trader change and every Director direction, with the reason (journal)
     outcome   code: 5 trading days after a decision, its return against TAIEX (the feedback loop; numbers by code)
     lesson    agent (`remember`): a reusable lesson; must cite tool calls of this run
     note      agent (`remember`): a short-lived working note (watch X next week)
   Each memory has an as_of date, an expiry (per kind) and a status; a near-duplicate on the same scope supersedes
   the older one, so memory does not pile up contradictions.
4. recall(): at the start of a run, the most relevant live memories (this run's tickers first, then market-wide,
   newest first, never later than the run's as_of) are injected as a 記憶 section with their age. The prompt rule:
   memory is past judgment, not today's data; any number must be fetched again with a tool.

`maintain()` (start of every Run A) expires old memories, scores due decisions and reports counts.
"""
from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timedelta
from difflib import SequenceMatcher

from .config import iso, settings

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS memories (
  id INTEGER PRIMARY KEY, agent TEXT, kind TEXT, scope TEXT, text TEXT, meta TEXT, evidence TEXT,
  as_of TEXT, run_id INTEGER, status TEXT DEFAULT 'active', superseded_by INTEGER, expires_at TEXT,
  created_at TEXT);
CREATE INDEX IF NOT EXISTS ix_mem ON memories(status, scope, as_of);
"""
TTL_DAYS = {"decision": 45, "outcome": 90, "lesson": 60, "note": 10}
SHARED = {"decision", "outcome", "lesson"}      # notes stay with their author
OUTCOME_DAYS = 5                                # trading days after a decision before it is scored
DUP_RATIO = 0.75                                # text similarity that makes a new lesson/note replace an old one
TICKER = re.compile(r"(?<!\d)(\d{4})(?!\d)")


def cfg() -> dict:
    c = {"context_chars": 60000, "loop_budget_chars": 150000, "keep_recent_tool_results": 6,
         "inject_chars": {"default": 2500, "trader": 5000, "director": 5000, "sentinel": 3000, "newsdesk": 0},
         "max_lessons_per_run": 3}
    c.update(settings().get("memory") or {})
    return c


# --- 1. background context -------------------------------------------------------------------------------
def _size(x) -> int:
    return len(json.dumps(x, ensure_ascii=False, default=str))


def _shrink(x, path: str, omitted: list[str]):
    """One shrinking step on the largest part of x; returns the new x."""
    if isinstance(x, dict) and x:
        k = max(x, key=lambda k: _size(x[k]))
        return {**x, k: _shrink(x[k], f"{path}.{k}" if path else str(k), omitted)}
    if isinstance(x, list) and x:
        real = [v for v in x if not (isinstance(v, str) and v.startswith("…（省略"))]
        if len(real) > 1:
            keep = max(1, len(real) // 2)
            prev = next((int(m.group(1)) for v in x if isinstance(v, str)
                         and (m := re.match(r"…（省略 (\d+) 筆", v))), 0)
            omitted.append(f"{path}（{len(real) - keep} 筆）")
            return real[:keep] + [f"…（省略 {prev + len(real) - keep} 筆，需要時用工具查詢）"]
        i = max(range(len(x)), key=lambda i: _size(x[i]))
        return x[:i] + [_shrink(x[i], f"{path}[{i}]", omitted)] + x[i + 1:]
    if isinstance(x, str) and len(x) > 200:
        omitted.append(f"{path}（文字截斷）")
        return x[: len(x) // 2] + "…（截斷）"
    return None if path else x      # a scalar that is still too big: drop it


def pack_context(context: dict, budget: int | None = None) -> tuple[str, list[str]]:
    """JSON of `context` within `budget` chars, always valid; plus the paths that were shortened."""
    budget = budget or cfg()["context_chars"]
    omitted: list[str] = []
    x = json.loads(json.dumps(context, ensure_ascii=False, default=str))
    for _ in range(400):
        if _size(x) <= budget:
            break
        before = _size(x)
        x = _shrink(x, "", omitted)
        if _size(x) >= before:     # nothing left to shrink
            break
    seen, uniq = set(), []
    for p in omitted:              # report each path once (the deepest mention is enough)
        base = re.sub(r"（.*", "", p)
        if base not in seen:
            seen.add(base)
            uniq.append(p)
    return json.dumps(x, ensure_ascii=False, default=str), uniq


# --- 2. conversation compaction --------------------------------------------------------------------------
STUB = "［已壓縮］call #{cid}（{tool}）的結果已移出對話以節省脈絡。仍可在 evidence 引用 #{cid}；需要內容時用 get_tool_result(call_id={cid}) 重讀。"


def compact_history(messages: list[dict], calls: dict[str, tuple[int, str]], budget: int | None = None,
                    keep_recent: int | None = None) -> int:
    """Replace the oldest tool results with stubs until the conversation fits. `calls`: tool_call_id →
    (blackboard call id, tool name). Never touches the system prompt, the task or the last `keep_recent`
    results. Returns the number of results compacted."""
    c = cfg()
    budget, keep_recent = budget or c["loop_budget_chars"], c["keep_recent_tool_results"] if keep_recent is None else keep_recent
    total = sum(len(str(m.get("content") or "")) + len(json.dumps(m.get("tool_calls") or "", ensure_ascii=False))
                for m in messages)
    if total <= budget:
        return 0
    tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"
                and not str(m.get("content", "")).startswith("［已壓縮］") and m.get("tool_call_id") in calls]
    n = 0
    for i in tool_idx[: max(0, len(tool_idx) - keep_recent)]:
        if total <= budget:
            break
        cid, tool = calls[messages[i]["tool_call_id"]]
        old = len(messages[i]["content"])
        messages[i] = {**messages[i], "content": STUB.format(cid=cid, tool=tool)}
        total -= old - len(messages[i]["content"])
        n += 1
    return n


# --- 3. the memory store ---------------------------------------------------------------------------------
def _ensure(bb):
    if not getattr(bb, "_memory_ready", False):
        with bb.lock:
            bb.conn.executescript(SCHEMA)
            bb.conn.commit()
        bb._memory_ready = True


def _day(as_of: str) -> str:
    return str(as_of)[:10]


def remember(bb, agent: str, kind: str, scope: str, text: str, as_of: str, run_id: int | None = None,
             evidence: list[int] | None = None, meta: dict | None = None, ttl_days: int | None = None) -> int:
    """Store one memory. A lesson/note that nearly repeats a live one on the same scope by the same agent
    supersedes it (the newer wording wins)."""
    _ensure(bb)
    scope = (scope or "market").strip() or "market"
    text = re.sub(r"\s+", " ", text).strip()[:600]
    exp = (datetime.fromisoformat(_day(as_of)) + timedelta(days=ttl_days or TTL_DAYS[kind])).date().isoformat()
    mid = bb._exec("INSERT INTO memories(agent, kind, scope, text, meta, evidence, as_of, run_id, expires_at, created_at) "
                   "VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (agent, kind, scope, text, json.dumps(meta or {}, ensure_ascii=False),
                    json.dumps(evidence or []), as_of, run_id, exp, iso()))
    if kind in ("lesson", "note"):
        for r in bb._all("SELECT id, text FROM memories WHERE status='active' AND agent=? AND kind=? AND scope=? AND id<?",
                         (agent, kind, scope, mid)):
            if SequenceMatcher(None, r["text"], text).ratio() >= DUP_RATIO:
                bb._exec("UPDATE memories SET status='superseded', superseded_by=? WHERE id=?", (mid, r["id"]))
    return mid


def recall(bb, agent: str, as_of: str, scopes: list[str] | None = None, kinds: list[str] | None = None,
           query: str | None = None, limit: int = 30) -> list[dict]:
    """Live memories visible to `agent` as of `as_of` (no look-ahead), most relevant first: the given scopes,
    then market-wide, then the rest; newest first within each."""
    _ensure(bb)
    day = _day(as_of)
    rows = bb._all("SELECT * FROM memories WHERE status='active' AND substr(as_of,1,10) <= ? AND expires_at >= ? "
                   "AND (agent=? OR kind IN ('decision','outcome','lesson')) ORDER BY as_of DESC, id DESC LIMIT 2000",
                   (day, day, agent))
    if kinds:
        rows = [r for r in rows if r["kind"] in kinds]
    if query:
        q = query.lower()
        rows = [r for r in rows if q in r["text"].lower() or q in r["scope"].lower()]
    want = set(scopes or [])
    rank = lambda r: 0 if r["scope"] in want else (1 if r["scope"] == "market" else 2)   # noqa: E731
    rows.sort(key=lambda r: (rank(r), r["as_of"] and -datetime.fromisoformat(_day(r["as_of"])).toordinal()))
    if want:   # outside the run's scopes only lessons and market-wide items are worth the space
        rows = [r for r in rows if rank(r) < 2 or r["kind"] == "lesson"]
    for r in rows:
        r["meta"] = json.loads(r["meta"] or "{}")
        r["age_days"] = (datetime.fromisoformat(day) - datetime.fromisoformat(_day(r["as_of"]))).days
    return rows[:limit]


def render(rows: list[dict], budget: int) -> str:
    """The 記憶 section: one line per memory with its age, outcomes attached under their decision."""
    if not rows or budget <= 0:
        return ""
    out_of = {r["meta"].get("decision_id"): r for r in rows if r["kind"] == "outcome"}
    lines = []
    for r in rows:
        if r["kind"] == "outcome" and r["meta"].get("decision_id") in {x["id"] for x in rows}:
            continue                      # printed under its decision
        line = f"- [M{r['id']}｜{r['kind']}｜{r['scope']}｜{_day(r['as_of'])}，{r['age_days']} 天前｜{r['agent']}] {r['text']}"
        if r["kind"] == "decision" and r["id"] in out_of:
            line += f"\n  ↳ 結果：{out_of[r['id']]['text']}"
        if sum(len(x) + 1 for x in lines) + len(line) > budget:
            lines.append(f"- …（還有 {len(rows) - len(lines)} 筆，用 `recall` 查詢）")
            break
        lines.append(line)
    return ("\n## 記憶（過去的判斷與結果，不是今天的資料）\n"
            "以下是團隊過去寫下的決定、結果與教訓，附日期與天數。它們可能已經過時：引用任何數字前都要用工具重新查證，"
            "並在 evidence 放這次的 call id；與今天的資料衝突時以今天的資料為準。\n" + "\n".join(lines) + "\n")


def scopes_of(*objs) -> list[str]:
    """Tickers mentioned in the task/context (4-digit codes), in order of first mention, capped."""
    seen: dict[str, None] = {}
    for o in objs:
        for t in TICKER.findall(o if isinstance(o, str) else json.dumps(o, ensure_ascii=False, default=str)):
            seen.setdefault(t, None)
    return list(seen)[:60]


def brief(bb, agent: str, as_of: str, task: str, context: dict | None) -> str:
    budget = cfg()["inject_chars"].get(agent, cfg()["inject_chars"]["default"])
    if not budget:
        return ""
    try:
        return render(recall(bb, agent, as_of, scopes_of(task, context or {}), limit=40), budget)
    except Exception:                     # memory must never block a run
        log.exception("memory recall failed")
        return ""


# --- journal and outcomes (code-written) -----------------------------------------------------------------
def journal_trades(bb, run_id: int, as_of: str, trade_date: str, decision: dict, targets: dict[str, float]):
    """Trader changes → one decision memory per ticker (the weight is the final, compliance-checked one). A later
    plan for the same trade date (Run B, a rerun) supersedes the earlier entries for that date."""
    _ensure(bb)
    for r in bb._all("SELECT id, meta FROM memories WHERE kind='decision' AND agent='trader' AND status='active'"):
        if json.loads(r["meta"] or "{}").get("trade_date") == trade_date:
            bb._exec("UPDATE memories SET status='superseded' WHERE id=?", (r["id"],))
    for c in decision.get("changes") or []:
        t = c.get("ticker")
        if not t:
            continue
        w = targets.get(t, 0.0)
        reason = (c.get("reason") or decision.get("rationale") or "")[:300]
        remember(bb, "trader", "decision", t, f"{c.get('action')} 目標 {w:.1%}（交易日 {trade_date}）：{reason}", as_of,
                 run_id, evidence=[e for e in c.get("evidence") or [] if isinstance(e, int)],
                 meta={"trade_date": trade_date, "action": c.get("action"), "target": w})


def journal_direction(bb, run_id: int, as_of: str, report: dict):
    f = report.get("focus") or {}
    text = (f"方向 {f.get('mode')}：主力 {', '.join(f.get('segments') or [])}，regime {report.get('regime')}、"
            f"stance {report.get('stance')}、現金 {report.get('cash_range')}。{(f.get('thesis') or '')[:250]}")
    remember(bb, "director", "decision", "market", text, as_of, run_id,
             meta={"mode": f.get("mode"), "segments": f.get("segments"), "kind": "direction"})


def score_outcomes(bb, sdk, as_of: str) -> int:
    """Decisions whose trade date is ≥ OUTCOME_DAYS sessions old and not yet scored → an outcome memory:
    the stock's close-to-close return from the day before the trade date against TAIEX's."""
    import pandas as pd
    _ensure(bb)
    day = _day(as_of)
    done = {json.loads(r["meta"] or "{}").get("decision_id") for r in bb._all("SELECT meta FROM memories WHERE kind='outcome'")}
    todo = [r for r in bb._all("SELECT * FROM memories WHERE kind='decision' AND scope != 'market' AND status='active'")
            if r["id"] not in done]
    n = 0
    for r in todo:
        m = json.loads(r["meta"] or "{}")
        td = m.get("trade_date")
        if not td or td > day:
            continue
        start = (pd.Timestamp(td) - pd.Timedelta(days=12)).strftime("%Y-%m-%d")
        px = sdk.bars_many([r["scope"], "TAIEX"], "1d", start=start, end=day, adjusted=True)
        if px.empty:
            continue
        w = px.pivot_table(index="ts", columns="symbol", values="close").sort_index()
        before, after = w[w.index < pd.Timestamp(td)], w[w.index >= pd.Timestamp(td)]
        if before.empty or len(after) < OUTCOME_DAYS or r["scope"] not in w or "TAIEX" not in w:
            continue
        p0, p1 = before.iloc[-1], after.iloc[OUTCOME_DAYS - 1]
        ret, mkt = p1[r["scope"]] / p0[r["scope"]] - 1, p1["TAIEX"] / p0["TAIEX"] - 1
        act = m.get("action") or ""
        good = bool(ret - mkt > 0) if act in ("BUY", "ADD") else bool(ret - mkt < 0) if act in ("TRIM", "SELL_ALL") else None
        verdict = "" if good is None else ("（判斷正確）" if good else "（判斷錯誤）")
        remember(bb, "code", "outcome", r["scope"],
                 f"{act} 後 {OUTCOME_DAYS} 個交易日：個股 {ret:+.1%}，大盤 {mkt:+.1%}，超額 {ret - mkt:+.1%}{verdict}",
                 str(after.index[OUTCOME_DAYS - 1].date()), r["run_id"],
                 meta={"decision_id": r["id"], "ret": round(float(ret), 4), "mkt": round(float(mkt), 4),
                       "good": good})
        n += 1
    return n


def maintain(bb, sdk=None, as_of: str | None = None) -> dict:
    """Expire, score due decisions, count. Cheap: runs at the start of every Run A."""
    _ensure(bb)
    as_of = as_of or iso()
    bb._exec("UPDATE memories SET status='expired' WHERE status='active' AND expires_at < ?", (_day(as_of),))
    scored = 0
    if sdk is not None:
        try:
            scored = score_outcomes(bb, sdk, as_of)
        except Exception:
            log.exception("outcome scoring failed")
    counts = {f"{r['kind']}/{r['status']}": r["n"] for r in
              bb._all("SELECT kind, status, count(*) AS n FROM memories GROUP BY kind, status")}
    return {"scored": scored, "counts": counts}


def hit_rate(bb, days: int = 30, as_of: str | None = None) -> dict:
    """Share of scored decisions that beat (buys) or lagged (sells) the market, last `days` days."""
    _ensure(bb)
    since = (datetime.fromisoformat(_day(as_of or iso())) - timedelta(days=days)).date().isoformat()
    rows = [json.loads(r["meta"] or "{}") for r in
            bb._all("SELECT meta FROM memories WHERE kind='outcome' AND substr(as_of,1,10) >= ?", (since,))]
    graded = [r["good"] for r in rows if r.get("good") is not None]
    return {"n": len(graded), "hit_rate": sum(graded) / len(graded) if graded else None,
            "avg_excess": sum(r["ret"] - r["mkt"] for r in rows) / len(rows) if rows else None}


def backfill(bb, sdk, since: str) -> dict:
    """One time: journal past Trader decisions and Director directions from the blackboard's artifacts (the last
    version per trade date wins), then score them."""
    from .dplan_build import next_trade_date
    _ensure(bb)
    if bb._all("SELECT count(*) AS n FROM memories WHERE kind='decision'")[0]["n"]:
        return {"skipped": "memory already has decisions"}
    runs = {r["id"]: r for r in bb._all("SELECT id, as_of FROM runs")}
    n_t = n_d = 0
    rows = bb._all("SELECT run_id, key, content, created_at FROM artifacts WHERE kind='trade_decision' ORDER BY id")
    for r in rows:
        as_of = (runs.get(r["run_id"]) or {}).get("as_of") or r["created_at"]
        if _day(as_of) < since:
            continue
        dec = json.loads(r["content"])
        if not dec.get("changes"):
            continue
        targets = {c["ticker"]: (0.0 if c.get("action") == "SELL_ALL" else float(c.get("target_weight") or 0))
                   for c in dec["changes"] if c.get("ticker")}
        journal_trades(bb, r["run_id"], as_of, next_trade_date(as_of), dec, targets)
        n_t += 1
    prev = None
    for r in bb._all("SELECT run_id, content, created_at FROM artifacts WHERE kind='direction_report' ORDER BY id"):
        as_of = (runs.get(r["run_id"]) or {}).get("as_of") or r["created_at"]
        if _day(as_of) < since:
            continue
        rep = json.loads(r["content"])
        f = rep.get("focus") or {}
        sig = (f.get("mode"), tuple(f.get("segments") or []))
        if sig != prev:            # only changes of direction
            journal_direction(bb, r["run_id"], as_of, rep)
            n_d += 1
        prev = sig
    return {"trade_decisions": n_t, "directions": n_d, **maintain(bb, sdk, iso())}


def main():
    import argparse
    from .agent import Harness
    from .tools_core import _sdk
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(prog="harness.memory")
    ap.add_argument("cmd", choices=["backfill", "maintain", "show"])
    ap.add_argument("--since", default=str(settings().get("ops", {}).get("prelim_start", "2026-10-26")))
    ap.add_argument("--agent", default="trader")
    ap.add_argument("--scope", nargs="*")
    a = ap.parse_args()
    bb = Harness().bb
    sdk = _sdk(type("Ctx", (), {"as_of": iso()}))
    if a.cmd == "backfill":
        print(json.dumps(backfill(bb, sdk, a.since), ensure_ascii=False, indent=1))
    elif a.cmd == "maintain":
        print(json.dumps(maintain(bb, sdk), ensure_ascii=False, indent=1))
    else:
        print(render(recall(bb, a.agent, iso(), a.scope, limit=60), 20000) or "（沒有記憶）")
        print(json.dumps(hit_rate(bb, 30), ensure_ascii=False))


if __name__ == "__main__":
    main()
