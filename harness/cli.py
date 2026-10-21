"""Command line entry point.

    python -m harness.cli data backfill|daily|status       market DB (see harness/fetch.py)
    python -m harness.cli agent quant "task..."            run one agent ad hoc
    python -m harness.cli tools                            list core + agent-built tools
    python -m harness.cli day0 --as-of 2026-10-23T20:00:00+08:00 [--tickers 2330,2454]
    python -m harness.cli daily --as-of ...
    python -m harness.cli supply-chain [--codes 2383,3017] [--force]   annual reports → profiles; price relations
    python -m harness.cli strategy-doc                     Director writes the ETF strategy PDF (out/strategy/)
    python -m harness.cli runs | run <id>                  inspect the blackboard
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging

from .config import iso


def main():
    ap = argparse.ArgumentParser(prog="harness")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("data")
    d.add_argument("what", choices=["backfill", "daily", "status"])
    a = sub.add_parser("agent")
    a.add_argument("name")
    a.add_argument("task")
    a.add_argument("--as-of", default=None)
    sub.add_parser("tools")
    for wf in ("day0", "daily"):
        w = sub.add_parser(wf)
        w.add_argument("--as-of", default=None)
        w.add_argument("--tickers", default=None)
    sc = sub.add_parser("supply-chain")
    sc.add_argument("--codes", default=None)
    sc.add_argument("--force", action="store_true")
    sc.add_argument("--relations-only", action="store_true")
    sd = sub.add_parser("strategy-doc")
    sd.add_argument("--as-of", default=None)
    sub.add_parser("runs")
    r = sub.add_parser("run")
    r.add_argument("id", type=int)
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)

    if args.cmd == "data":
        from . import fetch
        from .marketdb import db
        if args.what == "backfill":
            fetch.backfill()
        elif args.what == "daily":
            fetch.daily()
        print(db().coverage().to_string())
        return

    from .agent import Harness
    from .workflows import daily, day0, dump

    if args.cmd == "tools":
        from .registry import Registry
        for t in Registry().tools.values():
            print(f"{t.origin:9} {t.name:28} {t.description[:90]}")
    elif args.cmd == "agent":
        async def go():
            h = Harness()
            run_id = h.start_run("adhoc", args.as_of or iso(), {"agent": args.name})
            res = await h.run_agent(args.name, args.task, run_id)
            h.bb.end_run(run_id, res.status)
            print(json.dumps({"run_id": run_id, "status": res.status, "result": res.result,
                              "tokens": [res.usage.input_tokens, res.usage.output_tokens]},
                             ensure_ascii=False, indent=2))
        asyncio.run(go())
    elif args.cmd in ("day0", "daily"):
        tickers = args.tickers.split(",") if getattr(args, "tickers", None) else None
        h = Harness()
        coro = day0(h, args.as_of or iso(), tickers) if args.cmd == "day0" else daily(h, args.as_of or iso())
        print(dump(asyncio.run(coro)))
    elif args.cmd == "supply-chain":
        from . import supply_chain
        from .tools_core import _sdk
        h = Harness()
        rel = supply_chain.price_relations(_sdk(type("Ctx", (), {"as_of": iso()})))
        h.bb.put_artifact(None, "code", "relations", "latest", rel)
        print("price relations:", len(rel["stocks"]), "stocks")
        if not args.relations_only:
            codes = args.codes.split(",") if args.codes else None
            print(dump(asyncio.run(supply_chain.build_profiles(h, codes, force=args.force))))
    elif args.cmd == "strategy-doc":
        from .workflows import strategy_doc
        print(dump(asyncio.run(strategy_doc(Harness(), args.as_of or iso()))))
    elif args.cmd == "runs":
        from .blackboard import Blackboard
        for r in Blackboard().recent_runs(20):
            print(r["id"], r["kind"], r["status"], r["as_of"], r["started_at"], r["code_version"])
    elif args.cmd == "run":
        from .blackboard import Blackboard
        bb = Blackboard()
        print(json.dumps({"run": bb.get_run(args.id), "agents": bb.agent_runs(args.id)},
                         ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
