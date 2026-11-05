"""Shared SQLite blackboard: runs, agent runs, messages, artifacts, tool calls, human data requests.

Everything agents say or do lands here. It is the audit trail for the D-Plan and what the Concierge reads.
"""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import timedelta
from difflib import SequenceMatcher
from typing import Any

from .config import iso, now_tpe, path

REQUEST_MEMORY_DAYS = 30
UNAVAILABLE = re.compile(r"報價|合約價|現貨價|TrendForce|DRAMeXchange|Prismark|集邦|contract price|spot price|"
                         r"price quote", re.I)   # no source on the team
REQUEST_TOPICS = {"estimates": r"EPS|consensus|共識|預估|目標價|評等|target price|rating|estimate",
                  "call": r"法說|逐字稿|transcript|earnings call|conference call|investor conference|guidance",
                  "filing": r"財報|季報|年報|quarterly report|annual report|financial statement",
                  "customers": r"客戶|訂單|供應鏈|customer|supplier|supply chain|SPLC|order"}


def _topics(what: str) -> set[str]:
    return {k for k, rx in REQUEST_TOPICS.items() if re.search(rx, what, re.I)}

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY, kind TEXT, as_of TEXT, status TEXT, meta TEXT,
  code_version TEXT, started_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS agent_runs (
  id INTEGER PRIMARY KEY, run_id INTEGER, agent TEXT, parent_id INTEGER, depth INTEGER,
  task TEXT, status TEXT, result TEXT, model TEXT, input_tokens INTEGER, output_tokens INTEGER,
  llm_calls INTEGER, tool_calls INTEGER, started_at TEXT, ended_at TEXT);
CREATE TABLE IF NOT EXISTS tool_calls (
  id INTEGER PRIMARY KEY, run_id INTEGER, agent_run_id INTEGER, agent TEXT, tool TEXT,
  args TEXT, ok INTEGER, result TEXT, sources TEXT, duration_ms INTEGER, created_at TEXT);
CREATE TABLE IF NOT EXISTS messages (
  id INTEGER PRIMARY KEY, run_id INTEGER, sender TEXT, recipient TEXT, subject TEXT, body TEXT,
  created_at TEXT, read_at TEXT);
CREATE TABLE IF NOT EXISTS artifacts (
  id INTEGER PRIMARY KEY, run_id INTEGER, agent TEXT, kind TEXT, key TEXT, version INTEGER,
  content TEXT, created_at TEXT, UNIQUE(kind, key, version));
CREATE TABLE IF NOT EXISTS human_requests (
  id INTEGER PRIMARY KEY, run_id INTEGER, agent TEXT, what TEXT, why TEXT, tickers TEXT,
  status TEXT DEFAULT 'open', notified_at TEXT, created_at TEXT);
CREATE INDEX IF NOT EXISTS ix_art ON artifacts(kind, key, version);
CREATE INDEX IF NOT EXISTS ix_msg ON messages(recipient, read_at);
CREATE INDEX IF NOT EXISTS ix_tc ON tool_calls(run_id, agent_run_id);
"""


def _j(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False, default=str)


class Blackboard:
    def __init__(self, db_path=None):
        self.conn = sqlite3.connect(db_path or path("blackboard"), check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(human_requests)")}
        for c in ("note", "fulfilled_at", "prompt_en"):    # added after the table existed
            if c not in cols:
                self.conn.execute(f"ALTER TABLE human_requests ADD COLUMN {c} TEXT")
        self.lock = threading.Lock()

    def _exec(self, sql: str, params=()) -> int:
        with self.lock:
            cur = self.conn.execute(sql, params)
            self.conn.commit()
            return cur.lastrowid

    def _all(self, sql: str, params=()) -> list[dict]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    # --- runs -------------------------------------------------------------------------------------------
    def start_run(self, kind: str, as_of: str, code_version: str, meta: dict | None = None) -> int:
        return self._exec("INSERT INTO runs(kind, as_of, status, meta, code_version, started_at) VALUES (?,?,?,?,?,?)",
                          (kind, as_of, "running", _j(meta or {}), code_version, iso()))

    def end_run(self, run_id: int, status: str):
        self._exec("UPDATE runs SET status=?, ended_at=? WHERE id=?", (status, iso(), run_id))

    def get_run(self, run_id: int) -> dict | None:
        rows = self._all("SELECT * FROM runs WHERE id=?", (run_id,))
        return rows[0] if rows else None

    def recent_runs(self, limit: int = 10) -> list[dict]:
        return self._all("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,))

    def start_agent_run(self, run_id, agent, task, parent_id, depth, model) -> int:
        return self._exec(
            "INSERT INTO agent_runs(run_id, agent, parent_id, depth, task, status, model, started_at) "
            "VALUES (?,?,?,?,?,?,?,?)", (run_id, agent, parent_id, depth, task, "running", model, iso()))

    def end_agent_run(self, agent_run_id, status, result, usage, n_tool_calls):
        self._exec("UPDATE agent_runs SET status=?, result=?, input_tokens=?, output_tokens=?, llm_calls=?, "
                   "tool_calls=?, ended_at=? WHERE id=?",
                   (status, _j(result), usage.input_tokens, usage.output_tokens, usage.calls, n_tool_calls,
                    iso(), agent_run_id))

    def agent_runs(self, run_id: int) -> list[dict]:
        return self._all("SELECT id, agent, parent_id, depth, status, substr(task,1,200) AS task, model, "
                         "input_tokens, output_tokens, llm_calls, tool_calls, started_at, ended_at "
                         "FROM agent_runs WHERE run_id=? ORDER BY id", (run_id,))

    # --- tool calls (evidence trail) --------------------------------------------------------------------
    def log_tool_call(self, run_id, agent_run_id, agent, tool, args, ok, result_text, sources, duration_ms) -> int:
        return self._exec(
            "INSERT INTO tool_calls(run_id, agent_run_id, agent, tool, args, ok, result, sources, duration_ms, "
            "created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (run_id, agent_run_id, agent, tool, _j(args), int(ok), result_text, _j(sources), duration_ms, iso()))

    def get_tool_call(self, call_id: int) -> dict | None:
        rows = self._all("SELECT * FROM tool_calls WHERE id=?", (call_id,))
        return rows[0] if rows else None

    # --- messages ---------------------------------------------------------------------------------------
    def post_message(self, run_id, sender, recipient, subject, body) -> int:
        return self._exec("INSERT INTO messages(run_id, sender, recipient, subject, body, created_at) "
                          "VALUES (?,?,?,?,?,?)", (run_id, sender, recipient, subject, body, iso()))

    def inbox(self, agent: str, mark_read: bool = True, limit: int = 20, run_id: int | None = None) -> list[dict]:
        """Unread direct messages, plus broadcasts from this run only: a broadcast is never marked read, so an old
        one (e.g. a past run's 'DB locked') would otherwise reach every later run as if it were current."""
        rows = self._all("SELECT id, sender, recipient, subject, body, created_at FROM messages "
                         "WHERE (recipient = ? OR (recipient = 'all' AND run_id IS ?)) AND sender != ? "
                         "AND read_at IS NULL ORDER BY id LIMIT ?",
                         (agent, run_id, agent, limit))
        if mark_read and rows:
            ids = [r["id"] for r in rows if r["recipient"] == agent]
            if ids:
                self._exec(f"UPDATE messages SET read_at=? WHERE id IN ({','.join('?' * len(ids))})", (iso(), *ids))
        return rows

    # --- artifacts --------------------------------------------------------------------------------------
    def put_artifact(self, run_id, agent, kind, key, content) -> int:
        with self.lock:
            v = self.conn.execute("SELECT COALESCE(MAX(version), 0) + 1 FROM artifacts WHERE kind=? AND key=?",
                                  (kind, key)).fetchone()[0]
            self.conn.execute("INSERT INTO artifacts(run_id, agent, kind, key, version, content, created_at) "
                              "VALUES (?,?,?,?,?,?,?)", (run_id, agent, kind, key, v, _j(content), iso()))
            self.conn.commit()
        return v

    def get_artifact(self, kind, key, version: int | None = None) -> dict | None:
        q = "SELECT * FROM artifacts WHERE kind=? AND key=? " + ("AND version=?" if version else "ORDER BY version DESC LIMIT 1")
        rows = self._all(q, (kind, key, version) if version else (kind, key))
        if not rows:
            return None
        r = rows[0]
        r["content"] = json.loads(r["content"])
        return r

    def list_artifacts(self, kind: str | None = None, key_prefix: str | None = None, run_id: int | None = None,
                       limit: int = 200) -> list[dict]:
        q = ("SELECT kind, key, MAX(version) AS version, agent, MAX(created_at) AS created_at FROM artifacts "
             "WHERE (? IS NULL OR kind=?) AND (? IS NULL OR key LIKE ?) AND (? IS NULL OR run_id=?) "
             "GROUP BY kind, key ORDER BY kind, key LIMIT ?")
        return self._all(q, (kind, kind, key_prefix, f"{key_prefix}%", run_id, run_id, limit))

    # --- human data requests ----------------------------------------------------------------------------
    def add_human_request(self, run_id, agent, what, why, tickers) -> int:
        """`what` is the English prompt for Bloomberg's built-in AI agent; the team pastes it there and returns
        the answer with `!provide`. It is also kept as `prompt_en` (older rows got theirs translated later)."""
        return self._exec("INSERT INTO human_requests(run_id, agent, what, why, tickers, created_at, prompt_en) "
                          "VALUES (?,?,?,?,?,?,?)", (run_id, agent, what, why, _j(tickers or []), iso(), what))

    def request_data(self, run_id, agent, what, why, tickers, per_run_cap: int = 6) -> tuple[int | None, str]:
        """add_human_request with the checks agents need. Refused: industry price quotes (the team has no source).
        Against every request of the last REQUEST_MEMORY_DAYS, answered or not: the same kind of data for the same
        stocks is a repeat (stocks already covered are dropped, and it is sent only for the rest), and so is
        near-identical text. A run asks for at most `per_run_cap`."""
        tickers = list(tickers or [])
        if UNAVAILABLE.search(what):
            return None, "unavailable: the team cannot obtain price quotes (TrendForce, DRAMeXchange, Prismark, …)"
        since = (now_tpe() - timedelta(days=REQUEST_MEMORY_DAYS)).isoformat()
        topics = _topics(what)
        for r in self._all("SELECT id, agent, what, tickers, status FROM human_requests WHERE created_at >= ? "
                           "ORDER BY id DESC", (since,)):
            past = set(json.loads(r["tickers"] or "[]"))
            overlap = past & set(tickers)
            near = SequenceMatcher(None, r["what"], what).ratio() > 0.6
            if (near and (overlap or past == set(tickers))) or (overlap and topics & _topics(r["what"])):
                tickers = [t for t in tickers if t not in past]
                if not tickers:
                    return r["id"], f"already requested (#{r['id']} by {r['agent']}, {r['status']}): {r['what'][:60]}"
        n = self._all("SELECT count(*) AS n FROM human_requests WHERE run_id IS ? AND agent=?", (run_id, agent))[0]["n"]
        if n >= per_run_cap:
            return None, "limit reached for this run"
        return self.add_human_request(run_id, agent, what, why, tickers), "sent"

    def human_requests(self, status: str | None = "open") -> list[dict]:
        return self._all("SELECT * FROM human_requests WHERE (? IS NULL OR status=?) ORDER BY id", (status, status))

    def requests_for(self, ticker: str, days: int = 30) -> dict:
        """Data the team supplied for one stock (and what is still pending), for the Bull/Bear brief."""
        since = (now_tpe() - timedelta(days=days)).isoformat()
        rows = self._all("SELECT id, agent, what, status, note, fulfilled_at, created_at FROM human_requests "
                         "WHERE tickers LIKE ? AND created_at >= ? ORDER BY id", (f'%"{ticker}"%', since))
        return {"supplied": [{k: r[k] for k in ("id", "what", "note", "fulfilled_at")} for r in rows
                             if r["status"] == "fulfilled"],
                "unavailable": [{k: r[k] for k in ("id", "what", "note")} for r in rows if r["status"] == "dismissed"],
                "pending": [{k: r[k] for k in ("id", "agent", "what", "created_at")} for r in rows
                            if r["status"] in ("open", "notified")]}

    def get_human_request(self, req_id: int) -> dict | None:
        rows = self._all("SELECT * FROM human_requests WHERE id=?", (req_id,))
        return rows[0] if rows else None

    def fulfil_human_request(self, req_id: int, note: str) -> dict:
        """Mark a request fulfilled and tell the requesting agent where the data is (data only, no opinions)."""
        req = self.get_human_request(req_id)
        if req is None:
            raise KeyError(f"no human request #{req_id}")
        self.set_human_request(req_id, "fulfilled")
        self._exec("UPDATE human_requests SET note=?, fulfilled_at=? WHERE id=?", (note, iso(), req_id))
        if not json.loads(req["tickers"] or "[]"):
            # stock-specific data reaches the right Bull/Bear run through its brief (human_data); a message would
            # be read by whichever of the parallel runs starts first
            self.post_message(req["run_id"], "operator", req["agent"], f"資料已提供（request #{req_id}）", note)
        return req

    def set_human_request(self, req_id: int, status: str = "notified"):
        col = "notified_at=?," if status == "notified" else ""
        params = (iso(), status, req_id) if col else (status, req_id)
        self._exec(f"UPDATE human_requests SET {col} status=? WHERE id=?", params)
