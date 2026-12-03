import json

import pandas as pd

from harness import memory
from harness.blackboard import Blackboard


def test_pack_context_stays_valid_json_and_reports_what_it_shortened():
    ctx = {"news": [{"title": f"t{i}", "body": "x" * 500} for i in range(200)], "focus": {"mode": "defense"},
           "note": "y" * 5000}
    blob, omitted = memory.pack_context(ctx, budget=8000)
    assert len(blob) <= 8000
    out = json.loads(blob)                                  # never cut mid-object
    assert out["focus"] == {"mode": "defense"}              # small parts survive untouched
    assert any(p.startswith("news") for p in omitted)
    assert isinstance(out["news"][-1], str) and "省略" in out["news"][-1]
    small = {"a": 1}
    assert memory.pack_context(small, 100) == (json.dumps(small), [])


def test_compact_history_keeps_recent_results_and_citable_ids():
    msgs = [{"role": "system", "content": "S"}, {"role": "user", "content": "T"}]
    calls = {}
    for i in range(10):
        msgs.append({"role": "assistant", "content": "", "tool_calls": [{"id": f"c{i}"}]})
        msgs.append({"role": "tool", "tool_call_id": f"c{i}", "content": "z" * 1000})
        calls[f"c{i}"] = (100 + i, "get_bars")
    n = memory.compact_history(msgs, calls, budget=5000, keep_recent=3)
    tools = [m for m in msgs if m["role"] == "tool"]
    assert n > 0 and all(not m["content"].startswith("［已壓縮］") for m in tools[-3:])
    assert "call #100" in tools[0]["content"] and "get_tool_result(call_id=100)" in tools[0]["content"]
    assert msgs[0]["content"] == "S" and msgs[1]["content"] == "T"


def test_memory_lifecycle(tmp_path):
    bb = Blackboard(tmp_path / "bb.sqlite")
    a = memory.remember(bb, "trader", "lesson", "2383", "法說後量縮的強勢股容易在三天內回檔，追價前先看量能", "2026-11-20T23:40:00+08:00")
    b = memory.remember(bb, "trader", "lesson", "2383", "法說後量縮的強勢股容易在三天內回檔，追價前要先看量能", "2026-11-25T23:40:00+08:00")
    memory.remember(bb, "trader", "note", "2330", "下週看外資是否回補", "2026-11-25T23:40:00+08:00")
    rows = memory.recall(bb, "trader", "2026-11-26T23:40:00+08:00", ["2383"])
    assert [r["id"] for r in rows if r["kind"] == "lesson"] == [b]          # the near-repeat superseded the old one
    assert a not in {r["id"] for r in rows}
    assert memory.recall(bb, "bull", "2026-11-26T23:40:00+08:00", kinds=["note"]) == []   # notes stay private
    assert b not in {r["id"] for r in memory.recall(bb, "trader", "2026-11-22T23:40:00+08:00", ["2383"])}   # no look-ahead
    memory.maintain(bb, None, "2026-12-30T00:00:00+08:00")                # 10-day note expired
    assert all(r["kind"] != "note" for r in memory.recall(bb, "trader", "2026-12-30T00:00:00+08:00"))
    text = memory.render(memory.recall(bb, "trader", "2026-11-26T23:40:00+08:00", ["2383"]), 2000)
    assert "記憶" in text and "1 天前" in text


def test_decisions_are_journaled_and_scored(tmp_path):
    bb = Blackboard(tmp_path / "bb.sqlite")
    dec = {"changes": [{"ticker": "2383", "action": "BUY", "reason": "量價齊揚", "evidence": [5]}], "rationale": "r"}
    memory.journal_trades(bb, 1, "2026-11-23T23:40:00+08:00", "2026-11-24", dec, {"2383": 0.095})
    memory.journal_trades(bb, 2, "2026-11-24T07:00:00+08:00", "2026-11-24", dec, {"2383": 0.09})   # Run B replaces
    days = pd.bdate_range("2026-11-20", "2026-12-04")

    class Sdk:
        def bars_many(self, codes, tf, start, end, adjusted):
            rows = []
            for i, d in enumerate(days):
                if d <= pd.Timestamp(end):
                    rows += [("2383", d, 100 + 2 * i), ("TAIEX", d, 1000 + 5 * i)]
            return pd.DataFrame(rows, columns=["symbol", "ts", "close"])

    out = memory.maintain(bb, Sdk(), "2026-12-02T23:40:00+08:00")
    assert out["scored"] == 1
    rows = memory.recall(bb, "trader", "2026-12-02T23:40:00+08:00", ["2383"])
    dec_rows = [r for r in rows if r["kind"] == "decision"]
    assert len(dec_rows) == 1 and "9.0%" in dec_rows[0]["text"]
    o = next(r for r in rows if r["kind"] == "outcome")
    assert o["meta"]["decision_id"] == dec_rows[0]["id"] and o["meta"]["good"] is True
    assert "↳ 結果" in memory.render(rows, 3000)
    assert memory.maintain(bb, Sdk(), "2026-12-02T23:40:00+08:00")["scored"] == 0   # scored once
    assert memory.hit_rate(bb, 30, "2026-12-02T23:40:00+08:00")["hit_rate"] == 1.0
