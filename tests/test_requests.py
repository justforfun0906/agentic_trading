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
    c = _call(_ctx(bb), what="TrendForce 10 月 DRAM 合約價", why="記憶體", tickers=[])
    assert c["request_id"] != a["request_id"]

    view = bb.requests_for("2383")
    assert [p["id"] for p in view["pending"]] == [a["request_id"]] and not view["supplied"]

    bb.fulfil_human_request(a["request_id"], "doc #170")
    view = bb.requests_for("2383")
    assert view["supplied"][0]["note"] == "doc #170" and not view["pending"]
    assert not bb.inbox("bull")                       # stock data goes through the brief, not a shared inbox
    bb.fulfil_human_request(c["request_id"], "doc #171")
    assert [m["subject"] for m in bb.inbox("bull")] == [f"資料已提供（request #{c['request_id']}）"]
