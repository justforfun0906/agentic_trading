"""Yahoo股市 news: a collector that keeps every headline, and the reads the news agent (newsdesk) uses.

Each RSS feed holds only its latest 50 items (one to two hours on a busy day), so `collect` runs every 10 minutes
from cron and stores everything in the blackboard table `news`. The newsdesk agent reads the stored headlines twice
a day (before Run A and in Run B, before the open), opens the articles that matter (`read`) and writes a digest
for the other agents. Article text is fetched on demand and cached.

    python -m harness.news collect     one pass over the feeds (cron, every 10 min)
"""
from __future__ import annotations

import html
import logging
import re
import time
from datetime import datetime, timedelta
from email.utils import parsedate_to_datetime

import requests

from .config import TPE, iso, universe

log = logging.getLogger(__name__)

RSS = "https://tw.stock.yahoo.com/rss?category={}"
FEEDS = {"news": "最新新聞", "tw-market": "台股盤勢", "tw-market-news": "台股新聞", "intl-markets": "國際財經",
         "us-market": "美股", "tech": "科技", "research": "研究報告"}
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
SOURCE_NAME = "Yahoo股市新聞"

SCHEMA = """
CREATE TABLE IF NOT EXISTS news (
  id INTEGER PRIMARY KEY, link TEXT UNIQUE, title TEXT, summary TEXT, published_at TEXT, feeds TEXT,
  tickers TEXT, fetched_at TEXT, body TEXT, body_fetched_at TEXT);
CREATE INDEX IF NOT EXISTS ix_news_pub ON news(published_at);
"""


def _clean(s: str) -> str:
    s = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", s, flags=re.S)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", s))).strip()


def parse_rss(xml: str) -> list[dict]:
    """RSS items → [{link, title, summary, published_at (ISO +08:00)}]."""
    out = []
    for it in re.findall(r"<item>(.*?)</item>", xml, re.S):
        get = lambda tag: (m.group(1) if (m := re.search(rf"<{tag}>(.*?)</{tag}>", it, re.S)) else "")
        link, title = _clean(get("link")), _clean(get("title"))
        if not link or not title:
            continue
        try:
            pub = iso(parsedate_to_datetime(get("pubDate").strip()).astimezone(TPE))
        except (TypeError, ValueError):
            pub = iso()
        out.append({"link": link, "title": title, "summary": _clean(get("description"))[:400], "published_at": pub})
    return out


_names: list[tuple[str, str]] | None = None


def tag_tickers(text: str) -> list[str]:
    """Universe stocks named in `text` (by code or by name)."""
    global _names
    if _names is None:
        _names = sorted(((u["code"], u["name"]) for u in universe()), key=lambda x: -len(x[1]))
    found = []
    for code, name in _names:
        if (len(name) >= 2 and name in text) or re.search(rf"(?<!\d){code}(?!\d)", text):
            found.append(code)
    return sorted(set(found))


def _ensure(bb) -> None:
    bb.conn.executescript(SCHEMA)


def collect(bb, feeds: dict[str, str] | None = None) -> int:
    """Fetch every feed once and store new items. Returns the number of new rows."""
    _ensure(bb)
    new = 0
    for cat in feeds or FEEDS:
        try:
            r = requests.get(RSS.format(cat), headers=UA, timeout=20)
            r.raise_for_status()
            items = parse_rss(r.text)
        except Exception as e:
            log.warning("news feed %s: %s", cat, e)
            continue
        for x in items:
            row = bb._all("SELECT id, feeds FROM news WHERE link=?", (x["link"],))
            if row:
                if cat not in (row[0]["feeds"] or "").split(","):
                    bb._exec("UPDATE news SET feeds=? WHERE id=?", (f"{row[0]['feeds']},{cat}", row[0]["id"]))
                continue
            tickers = tag_tickers(f"{x['title']} {x['summary']}")
            bb._exec("INSERT OR IGNORE INTO news (link, title, summary, published_at, feeds, tickers, fetched_at) "
                     "VALUES (?,?,?,?,?,?,?)", (x["link"], x["title"], x["summary"], x["published_at"], cat,
                                                ",".join(tickers), iso()))
            new += 1
        time.sleep(0.5)
    return new


def _norm(title: str) -> str:
    return re.sub(r"[\W_]+", "", title)[:24]


def search(bb, since: str, until: str, query: str | None = None, tickers: list[str] | None = None,
           announcements: bool = True, offset: int = 0, limit: int = 150) -> dict:
    """Headlines published in [since, until], newest first, near-duplicate titles folded into one row."""
    _ensure(bb)
    sql, params = "SELECT id, title, summary, published_at, feeds, tickers FROM news WHERE published_at >= ? " \
                  "AND published_at <= ?", [since, until]
    if query:
        terms = [t for t in re.split(r"[\s,，|]+", query) if t]
        sql += " AND (" + " OR ".join("title LIKE ? OR summary LIKE ?" for _ in terms) + ")"
        params += [p for t in terms for p in (f"%{t}%", f"%{t}%")]
    if tickers:
        sql += " AND (" + " OR ".join("(',' || tickers || ',') LIKE ?" for _ in tickers) + ")"
        params += [f"%,{t},%" for t in tickers]
    if not announcements:
        sql += " AND title NOT LIKE '【公告】%'"
    rows = bb._all(sql + " ORDER BY published_at DESC", params)
    seen, folded = {}, []
    for r in rows:
        k = _norm(r["title"])
        if k in seen:
            seen[k]["n_similar"] += 1
            continue
        r = {"id": r["id"], "at": r["published_at"][5:16].replace("T", " "), "title": r["title"],
             "tickers": [t for t in (r["tickers"] or "").split(",") if t], "n_similar": 0,
             **({"summary": r["summary"][:160]} if query or tickers else {})}
        seen[k] = r
        folded.append(r)
    page = folded[offset: offset + limit]
    return {"since": since, "until": until, "total": len(folded), "offset": offset, "returned": len(page),
            "next_offset": offset + len(page) if offset + len(page) < len(folded) else None, "items": page}


def article_text(page: str) -> str:
    """Paragraphs of a Yahoo article page, without the related-links tail."""
    i = page.find('class="atoms"')
    seg = page[i:] if i >= 0 else page
    out = []
    for p in re.findall(r"<p[^>]*>(.*?)</p>", seg, re.S):
        t = _clean(p)
        if not t:
            continue
        if t.startswith(("更多", "檢視留言", "相關內容")) or "提醒您" in t[:30]:
            break
        out.append(t)
    return "\n".join(out)


def get(bb, news_id: int, fetch: bool = True) -> dict | None:
    """One stored item; with fetch=True the article text is downloaded once and cached."""
    _ensure(bb)
    rows = bb._all("SELECT * FROM news WHERE id=?", (news_id,))
    if not rows:
        return None
    r = rows[0]
    if fetch and not r["body"]:
        try:
            resp = requests.get(r["link"], headers=UA, timeout=20)
            resp.raise_for_status()
            body = article_text(resp.text)[:12000]
        except Exception as e:
            body = ""
            log.warning("news %s: %s", news_id, e)
        if body:
            bb._exec("UPDATE news SET body=?, body_fetched_at=? WHERE id=?", (body, iso(), news_id))
            r["body"] = body
    return r


def text_of(bb, ids: list[int]) -> str:
    """Everything stored for these items (titles, summaries, bodies): what extracted figures are checked against."""
    if not ids:
        return ""
    rows = bb._all(f"SELECT title, summary, body FROM news WHERE id IN ({','.join('?' * len(ids))})", ids)
    return "\n".join(f"{r['title']}\n{r['summary'] or ''}\n{r['body'] or ''}" for r in rows)


def figure_in_text(value: float, text: str) -> bool:
    """True when the number appears in the text as written (1960, 1,960, 900.56, 4.94, -0.66 → 0.66)."""
    v = abs(value)
    nums = {float(m.replace(",", "")) for m in re.findall(r"\d[\d,]*(?:\.\d+)?", text)}
    return any(abs(n - v) <= 1e-9 * max(1.0, v) for n in nums)


def default_since(as_of: datetime, hours: int = 16) -> str:
    return iso(as_of - timedelta(hours=hours))


if __name__ == "__main__":
    import sys

    from .blackboard import Blackboard
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if sys.argv[1:] == ["collect"]:
        print("new items:", collect(Blackboard()))
