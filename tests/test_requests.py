import asyncio
from types import SimpleNamespace

from harness.blackboard import Blackboard
from harness.tools_core import HumanDataArgs, request_human_data


def _ctx(bb, agent="bull", run_id=1):
    return SimpleNamespace(harness=SimpleNamespace(bb=bb), run_id=run_id, agent=SimpleNamespace(name=agent))


def _call(ctx, **kw):
    fn = getattr(request_human_data, "__wrapped__", request_human_data)
    out = asyncio.run(fn(ctx, HumanDataArgs(**kw)))
    return out.result if hasattr(out, "result") else out


def test_request_dedup_and_delivery(tmp_path):
    bb = Blackboard(tmp_path / "bb.sqlite")
    a = _call(_ctx(bb), what="凱基 2383 台光電 2026Q3 法說會簡報", why="確認 CCL 報價", tickers=["2383"])
    b = _call(_ctx(bb, "bear"), what="凱基 2383 台光電 2026Q3 法說會簡報 PDF", why="風險", tickers=["2383"])
    assert a["request_id"] and b["request_id"] == a["request_id"] and "already requested" in b["status"]
    c = _call(_ctx(bb), what="10 月全球雲端業者資本支出彙整", why="AI 需求", tickers=[])
    assert c["request_id"] != a["request_id"]

    view = bb.requests_for("2383")
    assert [p["id"] for p in view["pending"]] == [a["request_id"]] and not view["supplied"]

    bb.fulfil_human_request(a["request_id"], "doc #170")
    view = bb.requests_for("2383")
    assert view["supplied"][0]["note"] == "doc #170" and not view["pending"]
    assert not bb.inbox("bull")                       # stock data goes through the brief, not a shared inbox
    bb.fulfil_human_request(c["request_id"], "doc #171")
    assert [m["subject"] for m in bb.inbox("bull")] == [f"資料已提供（request #{c['request_id']}）"]


def test_price_quotes_are_refused(tmp_path):
    bb = Blackboard(tmp_path / "bb.sqlite")
    for what in ("TrendForce 10 月 PCB/CCL 報告", "Prismark 高階 CCL 趨勢", "DRAM 合約價", "ABF 載板最新報價"):
        rid, how = bb.request_data(1, "bull", what, "x", ["1815"])
        assert rid is None and "unavailable" in how
    assert bb.human_requests(None) == []


def test_repeats_across_wording_stocks_and_answered_requests(tmp_path):
    bb = Blackboard(tmp_path / "bb.sqlite")
    first, _ = bb.request_data(1, "director", "CMoney EPS consensus revisions", "x", ["2330", "1815"])
    bb.fulfil_human_request(first, "doc #1")
    same, how = bb.request_data(2, "bear", "券商對 1815 的 EPS 預估修正", "y", ["1815"])   # other wording, answered
    assert same == first and "already requested" in how
    part, how = bb.request_data(3, "bull", "EPS 預估", "z", ["1815", "2317"])              # only 2317 is new
    assert how == "sent" and bb.get_human_request(part)["tickers"] == '["2317"]'
    other, how = bb.request_data(4, "bull", "最新法說會逐字稿", "z", ["1815"])              # other kind of data
    assert how == "sent" and other != first
    miss, _ = bb.request_data(5, "bull", "全球雲端業者資本支出彙整", "z", [])
    bb.set_human_request(miss, "dismissed")
    again, how = bb.request_data(6, "bear", "全球雲端業者資本支出彙整 2026", "z", [])
    assert again == miss and "already requested" in how


def test_bloomberg_prompts_consolidate(tmp_path):
    from harness import bloomberg
    bb = Blackboard(tmp_path / "bb.sqlite")
    a, _ = bb.request_data(1, "bull", "Consensus EPS revisions, rating and target price for 2330 TT Equity", "x", ["2330"])
    b, _ = bb.request_data(1, "bear", "Analyst EPS estimates and target price for 2882 TT Equity", "y", ["2882", "2317"])
    c, _ = bb.request_data(1, "bear", "For 2882 TT Equity, summarize the latest earnings call: net interest margin", "z",
                           ["2882"])
    d, _ = bb.request_data(2, "trader", "For 2882 TT Equity, summarize the latest earnings call: net interest margin",
                           "z", ["2882"])
    assert d == c                                              # same prompt again: not sent twice
    rows = bb.human_requests("open")
    assert all(r["prompt_en"] == r["what"] for r in rows)
    ps = bloomberg.agent_prompts(rows, "2026-11-02")
    assert [p["ids"] for p in ps] == [[a, b], [c]]
    est = ps[0]["text"]
    assert "2330 TT Equity, 2882 TT Equity, 2317 TT Equity" in est and "BEST_EPS" in est
    assert est.startswith(f"[Request #{a}, #{b} | as of 2026-11-02]")
    assert "net interest margin" in ps[1]["text"] and "BEST_EPS" not in ps[1]["text"]


def test_english_requests_repeat_by_topic(tmp_path):
    bb = Blackboard(tmp_path / "bb.sqlite")
    first, how = bb.request_data(1, "bull", "Consensus EPS for 2330 TT Equity", "x", ["2330"])
    again, how2 = bb.request_data(2, "bear", "券商對 2330 的目標價與評等", "y", ["2330"])
    assert how == "sent" and again == first and "already requested" in how2
    rid, how = bb.request_data(3, "bull", "DRAM contract price trend from TrendForce", "z", [])
    assert rid is None and "unavailable" in how
