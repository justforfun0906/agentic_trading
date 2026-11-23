"""Scheduled operations: data fetches, Run A, Run B, the weekly Director, reminders and the bot keepalive.

    python -m harness.ops fetch                  after-close data (cron, Sun–Fri 17:30; Sun–Thu 23:15 for the
                                                 margin balances, published ~21:30)
    python -m harness.ops run-a [--force]        Run A for the next trade date, never before 23:30 (RUN_A_START)
                                                 unless --force: 23:30 after the DataPack download, 23:35 on a
                                                 DataPack dropped in Discord; cron 00:30 / 02:00 runs it anyway
                                                 (estimated book)
    python -m harness.ops run-b                  Run B, Mon–Fri 07:00 (before the open): US close, the full TX night
                                                 session, the morning news digest; Sentinel + Trader re-check
    python -m harness.ops director               weekly direction refresh (Sun 18:30)
    python -m harness.ops remind                 Mon–Fri 00:15: nudge when the DataPack has not arrived
    python -m harness.ops remind-submit          Mon–Fri 01:00: auto-submit if the portal is configured, else tag the
                                                 uploaders to upload the D-Plan and press 送出
    python -m harness.ops pull-datapack          23:30–02:50 every 10 min: download the DataPack from the
                                                 backend (harness/portal.py), then Run A
    python -m harness.ops portal-check           log in and print today's backend status (read-only)
    python -m harness.ops submit [--final]       check + submit today's D-Plan (also after Run A / a new Run B
                                                 version); --final (08:15) submits even with red audit items
    python -m harness.ops news-collect           every 10 min: store new Yahoo股市 headlines (harness/news.py)
    python -m harness.ops keepalive              every 10 min: restart the Discord bot if it is not running
    python -m harness.ops site                   publish the public dashboard (every 10 min in session, then after
                                                 the DataPack, Run A and Run B)
    python -m harness.ops status | install-cron | rehearse --as-of 2026-10-22T20:00:00+08:00

The submission window for trade date T opens at 19:30 on the calendar day before T (so Monday's opens Sunday) and
closes at T 08:55. Every job takes one file lock, so at most one agent run is in flight. Each trade date's outcome
is the blackboard artifact `ops/<trade date>`; messages for people are `notice` artifacts that the bot posts
(mention=True tags the uploaders).
"""
from __future__ import annotations

import argparse
import asyncio
import fcntl
import hashlib
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .config import ROOT, TPE, iso, now_tpe, settings

log = logging.getLogger("ops")
PY = ROOT / ".venv-linux" / "bin" / "python"
LOG_DIR = ROOT / "data" / "logs"
CRON_MARK = "# >>> agentic_trading ops >>>"
CRON_END = "# <<< agentic_trading ops <<<"
CRON = """\
30 17 * * 0-5  {run} fetch
15 23 * * 0-4  {run} fetch
30 18 * * 0    {run} director
30-59/10 23 * * 0-4  {run} pull-datapack
*/10 0-2 * * 1-5     {run} pull-datapack
35 23 * * 0-4  {run} run-a --fallback --need-datapack
15 0 * * 1-5   {run} remind
30 0 * * 1-5   {run} run-a --fallback
0 2 * * 1-5    {run} run-a --fallback
0 1 * * 1-5    {run} remind-submit
15 8 * * 1-5   {run} submit --final
0 7 * * 1-5    {run} run-b
*/10 * * * *   {run} news-collect
*/10 * * * *   {run} keepalive
*/10 9-13 * * 1-5  {run} site
0 18 * * 1-5   {run} site
50 21 * * 0-4  {run} site
10 6 * * 1-5   {run} site
"""


def prelim_start() -> str:
    return str(settings().get("ops", {}).get("prelim_start", "2026-10-26"))


def rehearsal() -> bool:
    return bool(settings().get("ops", {}).get("rehearsal"))


# --- plumbing ----------------------------------------------------------------------------------------------
@contextmanager
def lock(wait_s: float = 3600):
    """One agent job at a time. Waits for a running job (e.g. the bot's Run A while cron fires the fallback)."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    name = "ops-rehearsal.lock" if rehearsal() else "ops.lock"
    f = open(ROOT / "data" / name, "w")
    t0 = time.time()
    while True:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            if time.time() - t0 > wait_s:
                f.close()
                raise TimeoutError("another ops job still holds the lock")
            time.sleep(10)
    try:
        f.write(f"{os.getpid()} {iso()}\n")
        f.flush()
        yield
    finally:
        fcntl.flock(f, fcntl.LOCK_UN)
        f.close()


def _bb():
    from .blackboard import Blackboard
    return Blackboard()


def notice(text: str, mention: bool = False):
    if rehearsal():
        text = "［演練］" + text
    _bb().put_artifact(None, "ops", "notice", iso(), {"text": text, "mention": mention})
    log.info("notice: %s", text.replace("\n", " | "))


def record(trade_date: str, phase: str, data: dict) -> dict:
    bb = _bb()
    cur = (bb.get_artifact("ops", trade_date) or {}).get("content") or {}
    cur[phase] = {**data, "at": iso()}
    bb.put_artifact(None, "ops", "ops", trade_date, cur)
    return cur


def ops_record(trade_date: str) -> dict:
    return (_bb().get_artifact("ops", trade_date) or {}).get("content") or {}


def trade_date_for(now: datetime) -> str:
    from .dplan_build import next_trade_date
    return next_trade_date(iso(now))


def window(trade_date: str) -> tuple[datetime, datetime]:
    d = datetime.fromisoformat(trade_date).replace(tzinfo=TPE)
    return d - timedelta(days=1) + timedelta(hours=19, minutes=30), d + timedelta(hours=8, minutes=55)


def in_window(now: datetime, trade_date: str) -> bool:
    a, b = window(trade_date)
    return a <= now < b


RUN_A_START = timedelta(hours=23, minutes=30)   # after the margin balances (融資餘額, ~21:30) and the 23:15 fetch


def run_a_start(trade_date: str) -> datetime:
    """Earliest automatic Run A (and DataPack download) for `trade_date`: 23:30 on the evening the window opens."""
    return window(trade_date)[0].replace(hour=0, minute=0) + RUN_A_START


def run_a_open(now: datetime, trade_date: str) -> bool:
    return in_window(now, trade_date) and now >= run_a_start(trade_date)


def datapack_sha(trade_date: str) -> str | None:
    from . import datapack
    p = datapack.DIR / f"DataPack_{settings()['team_id']}_{trade_date}.json"
    if not p.exists():
        return None
    raw = p.read_bytes()
    try:
        json.loads(raw)
    except ValueError:   # empty or cut short (e.g. written on a full disk): treat as not received, so it is re-pulled
        log.warning("DataPack %s is unreadable (%d bytes): ignoring it", p.name, len(raw))
        return None
    return hashlib.sha256(raw).hexdigest()[:12]


def latest_bar_date() -> str | None:
    import duckdb
    from . import marketdb
    q = "SELECT max(ts) FROM bars WHERE symbol='2330' AND tf='1d'"
    if marketdb._db is not None:       # this process already writes the DB (after a fetch): reuse that connection
        r = marketdb._db._cur().execute(q).fetchone()[0]
    else:
        con = duckdb.connect(str(ROOT / settings()["paths"]["market_db"]), read_only=True)
        try:
            r = con.execute(q).fetchone()[0]
        finally:
            con.close()
    return str(r)[:10] if r else None


def prev_trade_date(trade_date: str) -> str:
    from .dplan_build import is_trading_day
    d = datetime.fromisoformat(trade_date).date() - timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d.isoformat()


def dplan_path(trade_date: str) -> Path:
    from .dplan import filename
    return ROOT / settings()["paths"]["dplan_dir"] / filename(settings()["team_id"], trade_date)


def first_day(trade_date: str, dp: dict | None) -> bool:
    """day0 (build the book) when the account holds nothing yet; otherwise daily maintenance."""
    if dp and dp.get("account") is not None:
        return not any(h.get("shares") for h in dp.get("holdings") or [])
    plans = [p for p in dplan_path(trade_date).parent.glob(f"D-Plan_{settings()['team_id']}_*.json")
             if prelim_start() <= p.stem.rsplit("_", 1)[1] < trade_date]
    return not plans


def _brief(summary: dict) -> str:
    d = summary.get("dplan") or {}
    if summary.get("decision") == "keep_run_a":
        return "交易員檢查隔夜資料後維持 Run A 版本"
    parts = []
    if summary.get("news") is not None or summary.get("reviewed"):
        parts.append(f"新聞摘要 {summary.get('news')} 則；多空研究員檢討 {summary.get('reviewed', 0)} 檔")
    if summary.get("major"):
        parts.append("重大變化：" + "；".join(f"{a}（{b[:40]}）" for a, b in summary["major"][:5]))
    if d:
        posture = d.get('posture')
        posture = posture.get('net_exposure_intent') if isinstance(posture, dict) else posture
        parts.append(f"{'不交易' if d.get('no_trade') else '調整持股'}，{d.get('n_orders', 0)} 筆委託，posture {posture}")
        if d.get("failure") and d.get("no_trade"):
            parts.append(f"原因：{d['failure']}")
    if summary.get("error"):
        parts.append(f"錯誤：{summary['error'][:200]}")
    return "\n".join(parts) or "（無摘要）"


# --- jobs --------------------------------------------------------------------------------------------------
def job_fetch(locked: bool = False):
    """Cron's fetch waits for a running job (it writes the DB the agents read); inside a job it runs directly."""
    if not locked:
        with lock(wait_s=1800):
            return job_fetch(locked=True)
    from . import fetch, marketdb
    try:
        fetch.daily()
    except Exception as e:
        log.exception("fetch failed")
        notice(f"⚠️ 收盤資料更新失敗：`{type(e).__name__}: {str(e)[:200]}`。Run A 會再試一次。", mention=True)
        return
    finally:
        marketdb.close()
    log.info("market data through %s", latest_bar_date())


def refresh_live() -> None:
    """Right before an agent run: the night session as of now (the run reads it through the market DB)."""
    from . import fetch, marketdb
    try:
        log.info("TX night live rows: %s", fetch.tx_night_live(marketdb.db()))
    except Exception as e:
        log.warning("TX night live failed: %s", e)
    finally:
        marketdb.close()


def job_news_collect():
    from . import news
    log.info("news: %s new", news.collect(_bb()))


def ensure_fresh(trade_date: str, allow_fetch: bool = True):
    want = prev_trade_date(trade_date)
    have = latest_bar_date()
    if have and have >= want:
        return
    if allow_fetch:
        log.info("market data through %s, need %s: fetching", have, want)
        job_fetch(locked=True)
        have = latest_bar_date()
    if not have or have < want:
        notice(f"⚠️ 市場資料只到 {have}，交易日 {trade_date} 需要 {want} 的收盤；照現有資料繼續。", mention=True)


def job_run_a(force: bool = False, fallback: bool = False, now: datetime | None = None, fetch: bool = True,
              need_datapack: bool = False) -> dict | None:
    """fallback=True (cron): run only if no Run A exists yet for this trade date. A DataPack arriving after a
    Run A made without one (estimated book) triggers a rerun on the real account."""
    from .agent import Harness
    from .dplan_build import load_datapack
    from .workflows import day0, daily
    now = now or now_tpe()
    td = trade_date_for(now)
    if not force and not in_window(now, td):
        log.info("outside the submission window for %s: nothing to do", td)
        return None
    if not force and now < run_a_start(td):
        log.info("Run A for %s waits until %s (margin balances)", td, f"{run_a_start(td):%H:%M}")
        return None
    if need_datapack and not datapack_sha(td):
        log.info("no DataPack for %s yet: waiting for the upload (or the 00:30 fallback)", td)
        return None
    with lock():
        rec = ops_record(td).get("run_a")
        sha = datapack_sha(td)
        if rec and rec.get("status") == "ok" and not force:
            if fallback or rec.get("datapack") == sha or sha is None:
                log.info("Run A for %s already done (%s)", td, rec.get("run_id"))
                return rec
        ensure_fresh(td, fetch)
        if fetch:
            refresh_live()
        dp = load_datapack(td)
        wf = "day0" if first_day(td, dp) else "daily"
        notice(f"▶️ Run A 開始：交易日 {td}（{wf}，"
               + ("使用 DataPack" if dp else "尚未收到 DataPack，帳戶用推估值") + "）")
        h = Harness()
        as_of = iso(now)
        summary = asyncio.run(day0(h, as_of) if wf == "day0" else daily(h, as_of))
        d = summary.get("dplan") or {}
        ok = bool(d.get("file"))
        rec = record(td, "run_a", {"status": "ok" if ok else "failed", "run_id": summary.get("run_id"), "workflow": wf,
                                   "datapack": sha, "file": d.get("file"), "no_trade": d.get("no_trade"),
                                   "summary": _brief(summary)})["run_a"]
        a, b = window(td)
        n_req = _bb()._all("SELECT count(*) AS n FROM human_requests WHERE run_id=?", (summary.get("run_id"),))[0]["n"]
        if n_req:
            summary["requests_note"] = (f"這次流程產生 {n_req} 件要問 Bloomberg AI Agent 的 prompt（見通知或 `!requests`），"
                                       "回答貼回後下一次流程會用到。")
        if ok:
            notice(f"✅ **Run A 完成：交易日 {td} 的 D-Plan 已產生**\n{_brief(summary)}\n"
                   + (summary["requests_note"] + "\n" if n_req else "")
                   + ("接著自動送出到後台。" if auto_submit() else f"請上傳後台並按「送出」（{b:%m-%d %H:%M} 前）。")
                   + ("" if dp else "\n⚠️ 這版沒有 DataPack，帳戶是推估的；把 DataPack 丟進 Discord 後會自動重跑。"),
                   mention=True)
        else:
            notice(f"❌ **Run A 失敗：交易日 {td} 沒有產生 D-Plan**\n{_brief(summary)}\n請通知開發者。", mention=True)
    if ok and auto_submit():
        job_submit(now_tpe())
    return rec


def job_run_b(now: datetime | None = None, fetch: bool = True) -> dict | None:
    from . import fetch as fetch_mod
    from .agent import Harness
    from .marketdb import close as close_db, db
    from .workflows import daily
    now = now or now_tpe()
    td = trade_date_for(now)
    if td != now.date().isoformat() or not in_window(now, td):
        log.info("Run B only runs on a trade-date morning before 08:55")
        return None
    rec_a = ops_record(td).get("run_a")
    if not rec_a or rec_a.get("status") != "ok":
        notice(f"⚠️ 交易日 {td} 沒有成功的 Run A，Run B 改跑完整的 Run A。", mention=True)
        return job_run_a(force=True, now=now, fetch=fetch)
    with lock():
        if fetch:
            try:
                mdb = db()
                log.info("US rows: %s", fetch_mod.yf_us_daily(mdb, "5d"))
                log.info("TX rows: %s", fetch_mod.taifex_tx(mdb, 2))
                try:
                    log.info("TX night live rows: %s", fetch_mod.tx_night_live(mdb))
                except Exception:
                    log.exception("TX night live failed")
                try:   # last evening's 融資融券 (published ~21:30, after Run A); optional
                    log.info("margin rows: %s", fetch_mod.margin(mdb, 2))
                except Exception:
                    log.exception("margin fetch failed")
            except Exception as e:
                log.exception("overnight fetch failed")
                notice(f"⚠️ Run B 隔夜資料抓取失敗（`{type(e).__name__}`），維持 Run A 版本，不用重新上傳。", mention=True)
                return record(td, "run_b", {"status": "failed", "error": str(e)[:300]})["run_b"]
            finally:
                close_db()
        target = dplan_path(td)
        keep = target.parent / "versions" / f"{target.stem}.runA.json"
        if target.exists():
            keep.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, keep)
        summary = asyncio.run(daily(Harness(), iso(now), overnight=True, run_a=rec_a))
        d = summary.get("dplan") or {}
        if d.get("file") and d.get("no_trade") and d.get("failure") and not rec_a.get("no_trade") and keep.exists():
            # the narrative failed and fell back to no-trade: Run A's trade plan is the better submission
            shutil.copy2(keep, target)
            d = {**d, "file": None, "restored": True}
        new = bool(d.get("file"))
        rec = record(td, "run_b", {"status": "failed" if summary.get("error") else "ok", "run_id": summary.get("run_id"),
                                   "new_version": new, "summary": _brief(summary)})["run_b"]
        if new:
            notice(f"🔁 **Run B 產生新版 D-Plan（交易日 {td}）**\n{_brief(summary)}\n"
                   + ("接著自動送出到後台（以最後一次送出為準）。" if auto_submit()
                      else "請在 08:55 前重新上傳並按「送出」（以最後一次送出為準）。"), mention=not auto_submit())
        elif summary.get("error") or d.get("restored"):
            notice(f"⚠️ Run B 沒有完成（{_brief(summary)[:200]}），維持 Run A 版本，不用重新上傳。")
        else:
            notice(f"🌅 Run B：交易員檢查隔夜美股、夜盤與開盤前新聞後，維持 Run A 版本，不用重新上傳。（交易日 {td}）")
    if new and auto_submit():
        job_submit(now_tpe())
    return rec


def job_director(now: datetime | None = None):
    from .agent import Harness
    from .workflows import director_refresh
    with lock():
        r = asyncio.run(director_refresh(Harness(), iso(now or now_tpe())))
    if r["status"] == "ok":
        notice(f"🧭 每週方向報告已更新：regime {r['regime']}、stance {r['stance']}、現金 {r['cash_range']}。"
               "今晚的 Run A 會請交易員依新方向檢視持股。")
    else:
        notice(f"⚠️ 每週方向報告更新失敗（run {r['run_id']}），沿用上一版。", mention=True)


def job_remind(now: datetime | None = None):
    now = now or now_tpe()
    td = trade_date_for(now)
    if not in_window(now, td) or datapack_sha(td):
        return
    notice(f"⏰ 還沒收到交易日 {td} 的 DataPack。請到後台下載後丟進 Discord；"
           "00:30 前沒收到，會先用推估帳戶跑 Run A，收到後再自動重跑。", mention=True)


def auto_submit() -> bool:
    from . import portal
    return bool(settings().get("portal", {}).get("auto_submit", True)) and portal.configured()


def _settled(dp: dict) -> bool:
    return bool(dp.get("account")) and "prev_settlement" not in (dp.get("missing") or []) and bool(dp.get("as_of_date"))


def job_pull_datapack(now: datetime | None = None) -> bool:
    """Download today's DataPack from the backend; a new one starts Run A (on the real account)."""
    from . import datapack, portal
    now = now or now_tpe()
    td = trade_date_for(now)
    if not portal.configured() or not settings().get("portal", {}).get("auto_datapack", True):
        return False
    if not run_a_open(now, td):   # download and Run A together, from 23:30
        return False
    if datapack_sha(td) and _settled(json.loads((datapack.DIR / f"DataPack_{settings()['team_id']}_{td}.json").read_text())):
        return False
    try:
        dp = portal.Portal().datapack()
    except portal.PortalError as e:
        log.info("DataPack not available yet: %s", e)
        return False
    if dp.get("trade_date") != td:
        log.info("backend DataPack is for %s, waiting for %s", dp.get("trade_date"), td)
        return False
    if not _settled(dp):   # served before settlement: no account, no holdings. Using it would empty the book
        log.info("backend DataPack for %s is not settled yet (missing %s)", td, dp.get("missing"))
        return False
    errors, warnings = datapack.validate(dp)
    if errors:
        notice(f"⚠️ 從後台下載的 DataPack（{td}）驗證失敗：{errors[:3]}。請手動檢查。", mention=True)
        return False
    p = datapack.save(dp)
    _bb().put_artifact(None, "operator", "datapack", td, {"file": str(p), "summary": datapack.summary(dp),
                                                          "warnings": warnings, "source": "portal"})
    notice(f"📥 已自動從後台下載交易日 {td} 的 DataPack" + (f"（注意：{'；'.join(warnings[:3])}）" if warnings else "")
           + "，開始 Run A。")
    job_run_a(now=now)
    return True


def job_submit(now: datetime | None = None, final: bool = False) -> dict | None:
    """Check today's D-Plan with the backend, then submit it (= 送出). Skips a file already received unchanged.
    Red audit items (the day's trades would be voided) block the submission and alert the team, except with
    final=True (08:15): a missing D-Plan is a sure warning, so then it goes in anyway."""
    from . import portal
    now = now or now_tpe()
    td = trade_date_for(now)
    if not portal.configured() or not in_window(now, td):
        return None
    path = dplan_path(td)
    if not path.exists():
        notice(f"🚨 交易日 {td} 的 D-Plan 還沒產生，無法自動送出！請馬上看 `!status`／重跑 Run A。", mention=True)
        return None
    raw = path.read_bytes()
    sha = hashlib.sha256(raw).hexdigest()[:12]
    plan = json.loads(raw)
    prev = ops_record(td).get("submit") or {}
    try:
        p = portal.Portal()
        if prev.get("sha") == sha and portal.dplan_status(p.today()) == "received":
            log.info("D-Plan %s already submitted and received", path.name)
            return prev
        v = p.validate(plan)
        bad, warn = portal.audit_counts(v)
        if v.get("ok") is False:
            raise portal.PortalError(f"structure check failed: {(v.get('checks') or v.get('missing'))}"[:300])
        if bad and not final:
            notice(f"🚨 交易日 {td} 的 D-Plan 後台檢核有 {bad} 項未通過（送出的話當日交易會整批作廢），"
                   "先不自動送出。請開發者檢查；08:15 若仍沒有可用版本，會照樣送出以免漏交。", mention=True)
            return record(td, "submit", {"status": "blocked", "sha": sha, "bad": bad, "warn": warn,
                                         "checks": str(v.get("audit") or v)[:800]})["submit"]
        res = p.submit(plan)
        bad, warn = portal.audit_counts(res) if (res.get("counts") or res.get("audit")) else (bad, warn)
        today = p.today()
    except portal.PortalError as e:
        log.exception("submit failed")
        notice(f"🚨 交易日 {td} 的 D-Plan 自動送出失敗：{str(e)[:200]}。請手動上傳 `{path.name}` 並按「送出」"
               "（08:55 前）。", mention=True)
        return record(td, "submit", {"status": "failed", "sha": sha, "error": str(e)[:300]})["submit"]
    status = portal.dplan_status(today)
    d = today.get("dplan") or {}
    rec = record(td, "submit", {"status": status, "sha": sha, "file": path.name, "bad": bad, "warn": warn,
                                "attempts_used": d.get("attempts_used"), "final": final})["submit"]
    if status == "received":
        notice(f"📮 已自動送出交易日 {td} 的 D-Plan（`{path.name}`），後台狀態：已繳交"
               + (f"；{warn} 項警告" if warn else "") + (f"；⚠️ {bad} 項未通過，當日交易會作廢" if bad else "")
               + f"。今日已送出 {d.get('attempts_used', '?')}/25 次。", mention=bool(bad))
    else:
        notice(f"🚨 交易日 {td} 的 D-Plan 已送出，但後台狀態是「{status}」。請登入後台確認，必要時手動送出。",
               mention=True)
    return rec


def job_remind_submit(now: datetime | None = None):
    """Midnight before trade date T: a missed submission is a warning (3 = disqualified). With the portal
    configured the plan is submitted (again, if it changed); otherwise tag the uploaders with the file."""
    now = now or now_tpe()
    td = trade_date_for(now)
    if not in_window(now, td):
        return
    if auto_submit():
        job_submit(now)
        return
    p = dplan_path(td)
    if not p.exists():
        notice(f"🚨 交易日 {td} 的 D-Plan 還沒產生！請馬上看 `!status`／重跑 Run A，08:55 前一定要上傳並按「送出」。"
               "漏交會被記警告（累積 3 次取消資格）。", mention=True)
        return
    a = ops_record(td).get("run_a") or {}
    notice(f"📮 繳交提醒：請現在把 `{p.name}` 上傳後台並按「送出」（期限 {td} 08:55）。"
           f"內容：{(a.get('summary') or '').splitlines()[0] if a.get('summary') else '見檔案'}。"
           "漏交會被記警告（累積 3 次取消資格）。07:00 的 Run B 若有新版本會另外通知，沒醒來也沒關係，"
           "已送出的這一版仍然有效。", mention=True)


def job_keepalive():
    r = subprocess.run(["pgrep", "-f", "discord_bot.bot"], capture_output=True, text=True)
    if r.stdout.strip():
        return
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    out = open(LOG_DIR / "bot.log", "a")
    subprocess.Popen([str(PY), "-m", "discord_bot.bot"], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                     start_new_session=True)
    log.warning("discord bot was not running: started")


def spawn(*args: str) -> None:
    """Start an ops job in the background (used by the bot), logging to data/logs/ops-<date>.log."""
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    out = open(LOG_DIR / f"ops-{now_tpe():%Y%m%d}.log", "a")
    subprocess.Popen([str(PY), "-m", "harness.ops", *args], cwd=ROOT, stdout=out, stderr=subprocess.STDOUT,
                     start_new_session=True, env={**os.environ})


def status_text(days: int = 4) -> str:
    bb = _bb()
    rows = bb._all("SELECT key, MAX(version) AS v FROM artifacts WHERE kind='ops' GROUP BY key ORDER BY key DESC LIMIT ?",
                   (days,))
    now = now_tpe()
    td = trade_date_for(now)
    a, b = window(td)
    lines = [f"下一個交易日 {td}：繳交時段 {a:%m-%d %H:%M} → {b:%m-%d %H:%M}"
             + ("（現在開放中）" if a <= now < b else ""),
             f"DataPack：{'已收到' if datapack_sha(td) else '尚未收到'}；市場資料到 {latest_bar_date()}"]
    for r in rows:
        c = bb.get_artifact("ops", r["key"])["content"]
        for ph in ("run_a", "run_b"):
            x = c.get(ph)
            if x:
                lines.append(f"`{r['key']}` {ph.replace('_', ' ').upper()} {x.get('status')} @ {x['at'][5:16]}"
                             f"（run {x.get('run_id')}）{(x.get('summary') or '').splitlines()[0][:60] if x.get('summary') else ''}")
    busy = (ROOT / "data" / "ops.lock").exists() and _locked(ROOT / "data" / "ops.lock")
    lines.append("目前有流程在跑" if busy else "目前沒有流程在跑")
    return "\n".join(lines)


def _locked(p: Path) -> bool:
    if not p.exists():
        return False
    with open(p) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(f, fcntl.LOCK_UN)
            return False
        except BlockingIOError:
            return True


def job_site():
    """Publish the GitHub Pages dashboard. Takes the ops lock (DuckDB: no reader while a job writes) but never queues
    behind a long job: the next run is 10 minutes away."""
    from . import fundsite
    try:
        with lock(wait_s=300):
            log.info("site: %s", fundsite.publish())
    except TimeoutError:
        log.info("site: another ops job holds the lock; skipped")
    except Exception:
        log.exception("site publish failed")


def install_cron() -> str:
    """Replace our block in the user's crontab (other entries are kept). Cron runs in the system zone, Asia/Taipei."""
    run = f"cd {ROOT} && {PY} -m harness.ops"
    block = "\n".join(f"{line} >> {LOG_DIR}/ops-cron.log 2>&1" for line in CRON.format(run=run).strip().splitlines())
    cur = subprocess.run(["crontab", "-l"], capture_output=True, text=True).stdout
    if CRON_MARK in cur:
        head, _, rest = cur.partition(CRON_MARK)
        cur = head + rest.partition(CRON_END)[2].lstrip("\n")
    new = cur.rstrip("\n") + ("\n" if cur.strip() else "") + f"{CRON_MARK}\n{block}\n{CRON_END}\n"
    subprocess.run(["crontab", "-"], input=new, text=True, check=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    return new


def rehearse(as_of: str, with_b: bool = True):
    """Run A (and Run B the next morning) against a copy of the blackboard, writing D-Plans to out/rehearsal/.
    Data is not fetched; the market DB is only read. The bot does not see any of it."""
    base = ROOT / "data" / "rehearsal"
    base.mkdir(parents=True, exist_ok=True)
    import sqlite3
    (base / "harness.sqlite").unlink(missing_ok=True)
    src, dst = sqlite3.connect(ROOT / settings()["paths"]["blackboard"]), sqlite3.connect(base / "harness.sqlite")
    src.backup(dst)      # consistent copy while the bot is writing
    src.close()
    dst.close()
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    out = ROOT / "out" / "rehearsal" / "dplan"
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for p in (ROOT / cfg["paths"]["dplan_dir"]).glob("D-Plan_*.json"):   # earlier plans: the book is projected from them
        shutil.copy2(p, out / p.name)
    # during the prelims the real start applies (earlier plans are dry runs); before them, replay the dry runs
    td = trade_date_for(datetime.fromisoformat(as_of))
    first = prelim_start() if td >= prelim_start() else \
        min((p.stem.rsplit("_", 1)[1] for p in out.glob("D-Plan_*.json")), default=as_of[:10])
    cfg["paths"] |= {"blackboard": str((base / "harness.sqlite").relative_to(ROOT)), "dplan_dir": str(out.relative_to(ROOT))}
    cfg["ops"] = {**cfg.get("ops", {}), "rehearsal": True, "prelim_start": first}
    (base / "config.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True))
    env = {**os.environ, "HARNESS_CONFIG": str(base / "config.yaml")}
    t_a = datetime.fromisoformat(as_of)
    cmds = [["run-a", "--force", "--no-fetch", "--now", t_a.isoformat()]]
    if with_b:
        td = trade_date_for(t_a)
        cmds.append(["run-b", "--no-fetch", "--now", f"{td}T07:00:00+08:00"])
    for c in cmds:
        log.info("rehearsal: %s", " ".join(c))
        subprocess.run([str(PY), "-m", "harness.ops", *c], cwd=ROOT, env=env, check=False)
    print(subprocess.run([str(PY), "-m", "harness.ops", "status"], cwd=ROOT, env=env, capture_output=True,
                         text=True).stdout)
    print("D-Plans:", sorted(p.name for p in out.rglob("*.json")))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    ap = argparse.ArgumentParser(prog="harness.ops")
    ap.add_argument("job", choices=["fetch", "run-a", "run-b", "director", "remind", "remind-submit", "pull-datapack", "submit", "portal-check", "keepalive", "status", "news-collect",
                                    "install-cron", "rehearse", "site"])
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--fallback", action="store_true")
    ap.add_argument("--final", action="store_true")
    ap.add_argument("--no-fetch", action="store_true")
    ap.add_argument("--need-datapack", action="store_true")
    ap.add_argument("--now", default=None, help="pretend clock (ISO, +08:00)")
    ap.add_argument("--as-of", default=None)
    ap.add_argument("--no-b", action="store_true")
    a = ap.parse_args()
    now = datetime.fromisoformat(a.now) if a.now else None
    if a.job == "fetch":
        job_fetch()
    elif a.job == "run-a":
        print(json.dumps(job_run_a(force=a.force, fallback=a.fallback, now=now, fetch=not a.no_fetch,
                                   need_datapack=a.need_datapack),
                         ensure_ascii=False, indent=1, default=str))
    elif a.job == "run-b":
        print(json.dumps(job_run_b(now=now, fetch=not a.no_fetch), ensure_ascii=False, indent=1, default=str))
    elif a.job == "director":
        job_director(now)
    elif a.job == "remind":
        job_remind(now)
    elif a.job == "remind-submit":
        job_remind_submit(now)
    elif a.job == "pull-datapack":
        job_pull_datapack(now)
    elif a.job == "portal-check":     # log in and read today's status: never downloads or submits
        from . import portal
        t = portal.Portal().today()
        print(json.dumps({"window": t.get("window"), "dplan": t.get("dplan"), "daily": t.get("daily")},
                         ensure_ascii=False, indent=1, default=str))
    elif a.job == "submit":
        print(json.dumps(job_submit(now, final=a.final), ensure_ascii=False, indent=1, default=str))
    elif a.job == "keepalive":
        job_keepalive()
    elif a.job == "news-collect":
        job_news_collect()
    elif a.job == "site":
        job_site()
    elif a.job == "status":
        print(status_text())
    elif a.job == "install-cron":
        print(install_cron())
    elif a.job == "rehearse":
        rehearse(a.as_of or iso(), with_b=not a.no_b)


if __name__ == "__main__":
    sys.exit(main())
