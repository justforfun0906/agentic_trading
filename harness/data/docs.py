"""Document store for research reports and news: SQLite + FTS5 (trigram tokenizer, works for Chinese)."""
from __future__ import annotations

import hashlib
import json
import sqlite3

from ..config import iso, path

SCHEMA = """
CREATE TABLE IF NOT EXISTS docs (
  id INTEGER PRIMARY KEY, kind TEXT, title TEXT, publisher TEXT, authority TEXT, url TEXT, archive_url TEXT,
  published_at TEXT, tickers TEXT, sha256 TEXT UNIQUE, fields TEXT, content TEXT, ingested_at TEXT);
CREATE VIRTUAL TABLE IF NOT EXISTS docs_fts USING fts5(title, content, content='docs', content_rowid='id',
  tokenize='trigram');
CREATE TRIGGER IF NOT EXISTS docs_ai AFTER INSERT ON docs BEGIN
  INSERT INTO docs_fts(rowid, title, content) VALUES (new.id, new.title, new.content); END;
"""


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(path("docs_db"), check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def add_doc(kind: str, title: str, content: str, publisher: str, authority: str, url: str,
            published_at: str, tickers: list[str], archive_url: str | None = None,
            fields: dict | None = None) -> int | None:
    """Insert a document; returns its id, or None if identical content was already stored."""
    sha = hashlib.sha256(content.encode()).hexdigest()
    con = connect()
    try:
        cur = con.execute(
            "INSERT INTO docs(kind, title, publisher, authority, url, archive_url, published_at, tickers, sha256, "
            "fields, content, ingested_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (kind, title, publisher, authority, url, archive_url, published_at, json.dumps(tickers), sha,
             json.dumps(fields or {}, ensure_ascii=False), content, iso()))
        con.commit()
        return cur.lastrowid
    except sqlite3.IntegrityError:
        return None
    finally:
        con.close()


def search(query: str | None, ticker: str | None, kind: str | None, since: str | None, limit: int) -> list[dict]:
    con = connect()
    where, params = ["1=1"], []
    if query:
        # trigram needs ≥3 characters per term; shorter terms fall back to LIKE
        terms = query.split()
        long_terms = [t for t in terms if len(t) >= 3]
        if long_terms:
            where.append("d.id IN (SELECT rowid FROM docs_fts WHERE docs_fts MATCH ?)")
            params.append(" OR ".join('"' + t.replace('"', "") + '"' for t in long_terms))
        for t in terms:
            if len(t) < 3:
                where.append("(d.title LIKE ? OR d.content LIKE ?)")
                params += [f"%{t}%", f"%{t}%"]
    if ticker:
        where.append("d.tickers LIKE ?")
        params.append(f'%"{ticker}"%')
    if kind:
        where.append("d.kind = ?")
        params.append(kind)
    if since:
        where.append("d.published_at >= ?")
        params.append(since)
    rows = con.execute(
        f"SELECT d.id, d.kind, d.title, d.publisher, d.authority, d.url, d.published_at, d.tickers, d.fields, "
        f"substr(d.content, 1, 300) AS preview FROM docs d WHERE {' AND '.join(where)} "
        f"ORDER BY d.published_at DESC LIMIT ?", (*params, limit)).fetchall()
    con.close()
    out = [dict(r) for r in rows]
    for r in out:
        if is_restricted(r):
            r["preview"] = RESTRICTED_NOTE
    return out


# Copyrighted material (e.g. broker reports) stays local: agents see metadata and extracted `fields`, not the text,
# until the licensing terms allow sending it to the LLM API (CLAUDE.md).
RESTRICTED_NOTE = "(restricted: full text is not sent to the LLM; use the metadata and extracted fields)"


def is_restricted(doc: dict) -> bool:
    f = doc.get("fields")
    f = json.loads(f) if isinstance(f, str) else (f or {})
    return bool(f.get("restricted"))


def count() -> int:
    con = connect()
    n = con.execute("SELECT count(*) FROM docs").fetchone()[0]
    con.close()
    return n


def read(doc_id: int) -> dict | None:
    con = connect()
    r = con.execute("SELECT * FROM docs WHERE id=?", (doc_id,)).fetchone()
    con.close()
    return dict(r) if r else None


def delete(doc_id: int) -> bool:
    con = connect()
    r = con.execute("SELECT title, content FROM docs WHERE id=?", (doc_id,)).fetchone()
    if r:
        con.execute("INSERT INTO docs_fts(docs_fts, rowid, title, content) VALUES ('delete', ?, ?, ?)",
                    (doc_id, r["title"], r["content"]))
        con.execute("DELETE FROM docs WHERE id=?", (doc_id,))
        con.commit()
    con.close()
    return r is not None


def update(doc_id: int, *, kind: str | None = None, tickers: list[str] | None = None,
           fields: dict | None = None) -> bool:
    """Correct an upload's classification (type, tickers, restricted flag, ...). Content stays as is."""
    d = read(doc_id)
    if d is None:
        return False
    f = {**json.loads(d["fields"] or "{}"), **(fields or {})}
    con = connect()
    con.execute("UPDATE docs SET kind=?, tickers=?, fields=? WHERE id=?",
                (kind or d["kind"], json.dumps(tickers) if tickers is not None else d["tickers"],
                 json.dumps(f, ensure_ascii=False), doc_id))
    con.commit()
    con.close()
    return True


def for_ticker(code: str, since: str | None = None, limit: int = 8) -> dict:
    """Uploaded material on one stock for the Bull/Bear brief: recent docs (metadata and extracted fields only)
    and each broker's estimate history, so upward or downward revisions are visible at a glance."""
    hits = [h for h in search(None, code, None, since, 200) if h["authority"] == "human_upload"]
    recent, hist = [], {}
    for h in hits:
        f = json.loads(h["fields"] or "{}")
        est = [e for e in f.get("estimates", []) if e["ticker"] == code]
        if len(recent) < limit:
            recent.append({"doc_id": h["id"], "type": h["kind"], "title": h["title"], "broker": f.get("broker"),
                           "published": (h["published_at"] or "")[:10], "rating": f.get("rating"),
                           "target_price": f.get("target_price"), "n_estimates": len(est),
                           "restricted": bool(f.get("restricted"))})
        for e in est:
            key = f"{f.get('broker') or '?'}|{e['item']}|{e['period']}"
            hist.setdefault(key, []).append({"date": (h["published_at"] or "")[:10], "value": e["value"],
                                             "doc_id": h["id"]})
    revisions = {}
    for key, vals in hist.items():
        vals.sort(key=lambda v: v["date"])
        if len(vals) >= 2:
            revisions[key] = {"values": vals, "change_pct": (vals[-1]["value"] / vals[0]["value"] - 1) * 100
                              if vals[0]["value"] else None}
    latest = {k: v[-1] for k, v in hist.items() if k.split("|")[1] in ("eps", "revenue")}
    return {"docs": recent, "estimate_revisions": revisions, "latest_estimates": dict(list(latest.items())[:20])}
