import asyncio
import json

from harness import news

RSS = """<?xml version="1.0" encoding="utf-8"?><rss version="2.0"><channel><title>Yahoo股市</title>
<item><title><![CDATA[外資賣超台股逾900億元　調節聯電、台積電]]></title>
<link>https://tw.stock.yahoo.com/news/a-111.html</link><pubDate>Mon, 09 Nov 2026 11:11:00 GMT</pubDate>
<description><![CDATA[國安基金護盤，台股今天收漲1,960.06點，外資賣超900.56億元]]></description></item>
<item><title><![CDATA[外資賣超台股逾900億元 調節聯電、台積電]]></title>
<link>https://tw.stock.yahoo.com/news/b-222.html</link><pubDate>Mon, 09 Nov 2026 11:05:00 GMT</pubDate>
<description><![CDATA[同一事件的另一篇]]></description></item>
<item><title><![CDATA[水泥漆價格差多少]]></title>
<link>https://tw.stock.yahoo.com/news/c-333.html</link><pubDate>Mon, 09 Nov 2026 10:00:00 GMT</pubDate>
<description><![CDATA[生活]]></description></item>
</channel></rss>"""


def test_parse_rss_in_taipei_time():
    items = news.parse_rss(RSS)
    assert len(items) == 3
    assert items[0]["published_at"] == "2026-11-09T19:11:00+08:00"
    assert items[0]["title"].startswith("外資賣超") and "900.56" in items[0]["summary"]


def test_figures_must_appear_in_the_text():
    text = "台股今天收漲1,960.06點，外資賣超900.56億元，跌幅-0.66%"
    assert news.figure_in_text(1960.06, text) and news.figure_in_text(900.56, text)
    assert news.figure_in_text(-0.66, text)
    assert not news.figure_in_text(900.0, text) and not news.figure_in_text(1961, text)


def test_article_text_stops_at_related_links():
    page = ('<header>x</header><div class="atoms"><p>第一段 <a href="#">連結</a></p><p></p><p>第二段</p>'
            '<p>◎《FTNN新聞網》提醒您：僅供參考</p><p>更多報導</p></div>')
    assert news.article_text(page) == "第一段 連結\n第二段"


def _bb(tmp_path):
    from harness.blackboard import Blackboard
    bb = Blackboard(tmp_path / "bb.sqlite")
    news._ensure(bb)
    for i, x in enumerate(news.parse_rss(RSS)):
        bb._exec("INSERT INTO news (link, title, summary, published_at, feeds, tickers, fetched_at) VALUES "
                 "(?,?,?,?,?,?,?)", (x["link"], x["title"], x["summary"], x["published_at"], "news",
                                     "2303,2330" if i < 2 else "", x["published_at"]))
    return bb


def test_search_folds_duplicates_and_respects_the_window(tmp_path):
    bb = _bb(tmp_path)
    r = news.search(bb, "2026-11-09T00:00:00+08:00", "2026-11-09T23:59:00+08:00")
    assert r["total"] == 2 and r["items"][0]["n_similar"] == 1 and r["items"][0]["tickers"] == ["2303", "2330"]
    assert news.search(bb, "2026-11-09T00:00:00+08:00", "2026-11-09T19:00:00+08:00")["total"] == 1   # no look-ahead
    assert news.search(bb, "2026-11-09T00:00:00+08:00", "2026-11-09T23:59:00+08:00", tickers=["2330"])["total"] == 1
    assert news.search(bb, "2026-11-09T00:00:00+08:00", "2026-11-09T23:59:00+08:00", query="水泥漆")["total"] == 1


def test_digest_keeps_only_checked_items(tmp_path, monkeypatch):
    from harness import workflows
    from harness.agent import AgentResult
    from harness.llm import Usage
    bb = _bb(tmp_path)
    monkeypatch.setattr(news, "collect", lambda bb: 0)
    monkeypatch.setattr("harness.ops.notice", lambda *a, **k: None)
    out = {"market_takeaway": "護盤但外資續賣", "watch_next": [], "data_gaps": [], "items": [
        {"news_ids": [1, 2], "headline": "外資賣超900億", "summary": "s", "why_it_matters": "w", "scope": "market",
         "tickers": ["2330", "NVDA"], "segments": [], "direction": "negative", "importance": 5,
         "figures": {"外資賣超_億元": 900.56, "編造": 123.0}, "evidence": []},
        {"news_ids": [99], "headline": "不存在的新聞", "summary": "s", "why_it_matters": "w", "scope": "market",
         "tickers": [], "segments": [], "direction": "unclear", "importance": 3, "figures": {}, "evidence": []}]}

    class H:
        def __init__(self):
            self.bb = bb

        async def run_agent(self, name, task, run_id, context=None, schema=None):
            assert name == "newsdesk" and context["n_headlines"] == 2
            return AgentResult(1, "ok", json.loads(json.dumps(out)), Usage())

    h = H()
    run_id = bb.start_run("daily", "2026-11-09T23:30:00+08:00", "t")
    d = asyncio.run(workflows.news_digest(h, run_id, "2026-11-09T23:30:00+08:00", "PM", ["2330"], None))
    assert [it["headline"] for it in d["items"]] == ["外資賣超900億"] and d["dropped"] == ["不存在的新聞"]
    it = d["items"][0]
    assert it["figures"] == {"外資賣超_億元": 900.56} and it["tickers"] == ["2330"] and len(it["articles"]) == 2
    assert bb.get_artifact("news_digest", "current")["content"]["cutoff"] == "2026-11-09T23:30:00+08:00"
    assert bb.get_tool_call(d["call_id"])["tool"] == "news_digest"
    v = workflows.news_view(d, {"2454"})
    assert len(v["items"]) == 1          # market-level items reach every stock's reviewers


def test_night_summary():
    from harness.fetch import night_summary
    quote = {"CLastPrice": "41205.00", "COpenPrice": "41240.00", "CHighPrice": "41335.00", "CLowPrice": "40715.00",
             "CRefPrice": "41478.00", "CTotalVolume": "21742"}
    ticks = [[f"{15 + (m // 60):02d}{m % 60:02d}00", "1", "1", "1", str(41000 + m), "1"] for m in range(1, 70)]
    v = night_summary(quote, ticks)
    assert v["change"] == -273 and v["change_pct"] == -0.66 and v["px_1600"] == 41060.0
    assert v["asof_hhmm"] == 1609 and v["chg_60m"] == 41205 - 41009 and v["minutes"] == 69


def test_rerun_of_the_same_slot_redoes_the_window(tmp_path, monkeypatch):
    from harness import workflows
    from harness.agent import AgentResult
    from harness.llm import Usage
    bb = _bb(tmp_path)
    monkeypatch.setattr(news, "collect", lambda bb: 0)
    monkeypatch.setattr("harness.ops.notice", lambda *a, **k: None)
    seen = []

    class H:
        def __init__(self):
            self.bb = bb

        async def run_agent(self, name, task, run_id, context=None, schema=None):
            seen.append((context["since"], context["n_headlines"], context["previous_digest"]))
            return AgentResult(1, "ok", {"market_takeaway": "x", "items": [], "watch_next": [], "data_gaps": []},
                               Usage())

    h = H()
    run_id = bb.start_run("daily", "2026-11-09T23:30:00+08:00", "t")
    asyncio.run(workflows.news_digest(h, run_id, "2026-11-09T07:00:00+08:00", "AM", [], None))
    asyncio.run(workflows.news_digest(h, run_id, "2026-11-09T23:30:00+08:00", "PM", [], None))
    asyncio.run(workflows.news_digest(h, run_id, "2026-11-09T23:50:00+08:00", "PM", [], None))
    assert seen[1][0] == seen[2][0] == "2026-11-09T07:00:00+08:00" and seen[2][1] == 2 and seen[2][2]
