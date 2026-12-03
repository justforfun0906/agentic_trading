"""D-Plan v4.3: order derivation, validation and file output. Code owns every number, id and reference here.

Validation follows docs/official/D-Plan_撰寫指南_v4.3.md and D-Plan.schema_v4.3.json:
schema → id numbering → reference chain → coverage → orders vs the official formula → round lots / oversell →
posture (net flow) → cash range → funding_for gap → filename. `validate()` must pass the organiser's positive example
(TEAM_042) and catch the three defects of the negative one (TEAM_043); tests/test_dplan.py checks both.
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from .config import ROOT, settings, universe

SCHEMA_FILE = ROOT / "docs" / "official" / "D-Plan.schema_v4.3.json"
HOLD_TOLERANCE = 0.02          # |buy − sell| ≤ 2% NAV for posture "hold" (server default)
LOT = 1000
LAYERS = (("sources", "source_id", "S"), ("observations", "obs_id", "O"), ("inferences", "inf_id", "I"),
          ("decisions", "decision_id", "D"))


@dataclass
class Book:
    """The account the orders are derived from: our own book (harness/ledger.py) + T-1 exchange closes."""
    team_id: str
    trade_date: str
    nav: float                                   # cash + shares at the T-1 closes (denominator of every weight)
    cash: float
    holdings: dict[str, int] = field(default_factory=dict)       # code -> sellable shares
    prev_close: dict[str, float] = field(default_factory=dict)   # code -> T-1 exchange close (raw)


@dataclass
class Issue:
    code: str
    message: str

    def __str__(self):
        return f"[{self.code}] {self.message}"


# --- order formula ---------------------------------------------------------------------------------------
def target_shares(weight: float, nav: float, price: float) -> int:
    """Official: floor(w × nav / prev_close / 1000) × 1000. A tiny epsilon absorbs float noise like 14.999999."""
    return int(math.floor(weight * nav / price / LOT + 1e-9)) * LOT


def derive_orders(decisions: list[dict], book: Book) -> list[dict]:
    """decisions → orders by the official algorithm; zero-share results produce no order."""
    out = []
    for d in decisions:
        t = d["ticker"]
        if t not in book.prev_close:
            raise KeyError(f"no T-1 close for {t}")
        held = book.holdings.get(t, 0)
        delta = target_shares(d["target_weight"], book.nav, book.prev_close[t]) - held
        if delta == 0:
            continue
        side = "BUY" if delta > 0 else "SELL"
        shares = abs(delta)
        if shares % LOT:        # odd lots (e.g. from a stock dividend) can't be traded: round toward no trade
            shares -= shares % LOT
            if not shares:
                continue
        out.append({"ticker": t, "side": side, "shares": shares, "decision_ref": d["decision_id"],
                    "derivation_detail": (f"target = floor({d['target_weight']:.4f}×{book.nav:,.0f} / "
                                          f"{book.prev_close[t]:g} / 1000)×1000 = "
                                          f"{target_shares(d['target_weight'], book.nav, book.prev_close[t]):,}；"
                                          f"現持 {held:,} → {side} {shares:,}")})
    return out


def flows(orders: list[dict], book: Book) -> tuple[float, float]:
    """(buy amount, sell amount) at T-1 closes."""
    buy = sum(o["shares"] * book.prev_close[o["ticker"]] for o in orders if o["side"] == "BUY")
    sell = sum(o["shares"] * book.prev_close[o["ticker"]] for o in orders if o["side"] == "SELL")
    return buy, sell


def cash_after(orders: list[dict], book: Book) -> float:
    buy, sell = flows(orders, book)
    return (book.cash - buy + sell) / book.nav


def posture_of(orders: list[dict], book: Book) -> str:
    buy, sell = flows(orders, book)
    net = (buy - sell) / book.nav
    return "hold" if abs(net) <= HOLD_TOLERANCE else ("increase" if net > 0 else "reduce")


def post_positions(orders: list[dict], book: Book) -> dict[str, int]:
    pos = dict(book.holdings)
    for o in orders:
        pos[o["ticker"]] = pos.get(o["ticker"], 0) + (o["shares"] if o["side"] == "BUY" else -o["shares"])
    return {k: v for k, v in pos.items() if v > 0}


# --- validation ------------------------------------------------------------------------------------------
@lru_cache
def _schema() -> dict:
    return json.loads(SCHEMA_FILE.read_text())


def schema_issues(plan: dict) -> list[Issue]:
    import jsonschema
    v = jsonschema.Draft202012Validator(_schema(), format_checker=jsonschema.FormatChecker())
    return [Issue("schema", f"{'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message[:200]}")
            for e in sorted(v.iter_errors(plan), key=lambda e: list(map(str, e.absolute_path)))]


def validate(plan: dict, book: Book | None = None, filename: str | None = None,
             check_holdings: bool = True) -> list[Issue]:
    """All the organiser's checks we can run. `book` enables the order/posture/cash/coverage checks."""
    issues = schema_issues(plan)
    get = lambda k: plan.get(k) or []

    # ids: from 1, consecutive, no leading zeros, unique within a layer
    ids: dict[str, set[str]] = {}
    for layer, key, prefix in LAYERS:
        seq = [x.get(key, "") for x in get(layer)]
        ids[prefix] = set(seq)
        if seq != [f"{prefix}{i}" for i in range(1, len(seq) + 1)]:
            issues.append(Issue("id_sequence", f"{layer} ids must be {prefix}1..{prefix}{len(seq)} in order: {seq}"))

    def refs(where: str, values, prefix: str, code: str):
        for r in values or []:
            if r not in ids[prefix]:
                issues.append(Issue(code, f"{where} → {r} does not exist"))

    for o in get("observations"):
        refs(f"{o.get('obs_id')}.source_ref", o.get("source_ref"), "S", "ref_broken")
    mv = plan.get("market_view") or {}
    refs("market_view.basis_refs", mv.get("basis_refs"), "O", "ref_broken")
    for i in get("inferences"):
        refs(f"{i.get('inf_id')}.premise_refs", i.get("premise_refs"), "O", "ref_broken")
    for d in get("decisions"):
        refs(f"{d.get('decision_id')}.inference_refs", d.get("inference_refs"), "I", "orphan_decision")
        refs(f"{d.get('decision_id')}.funding_for", d.get("funding_for"), "D", "ref_broken")
    for n in get("no_trade_decisions"):
        refs(f"no_trade {n.get('ticker')}.reason_refs", n.get("reason_refs"), "I", "ref_broken")
    for o in get("orders"):
        refs(f"order {o.get('ticker')}.decision_ref", [o.get("decision_ref")], "D", "ref_broken")

    # one decision per ticker; decisions and no-trade disjoint
    dec_t = [d.get("ticker") for d in get("decisions")]
    nt_t = [n.get("ticker") for n in get("no_trade_decisions")]
    for t in {t for t in dec_t if dec_t.count(t) > 1}:
        issues.append(Issue("coverage", f"{t} appears in several decisions"))
    for t in {t for t in nt_t if nt_t.count(t) > 1}:
        issues.append(Issue("coverage", f"{t} appears in no_trade_decisions more than once"))
    for t in set(dec_t) & set(nt_t):
        issues.append(Issue("coverage", f"{t} is in both decisions and no_trade_decisions"))

    # funding_for must point at same-day BUY/ADD and sit on a TRIM/SELL_ALL
    by_id = {d.get("decision_id"): d for d in get("decisions")}
    for d in get("decisions"):
        for f in d.get("funding_for") or []:
            if d.get("action") not in ("TRIM", "SELL_ALL"):
                issues.append(Issue("funding_for", f"{d['decision_id']} has funding_for but is {d.get('action')}"))
            if f in by_id and by_id[f].get("action") not in ("BUY", "ADD"):
                issues.append(Issue("funding_for", f"{d['decision_id']}.funding_for → {f} is not a BUY/ADD"))

    for o in get("orders"):
        if o.get("shares", 0) % LOT or o.get("shares", 0) <= 0:
            issues.append(Issue("round_lot", f"order {o.get('ticker')} shares {o.get('shares')} not a positive lot"))
        d = by_id.get(o.get("decision_ref"))
        if d and d.get("ticker") != o.get("ticker"):
            issues.append(Issue("order_mismatch", f"order {o.get('ticker')} points at {d['decision_id']} for "
                                                  f"{d.get('ticker')}"))

    if filename is not None:
        want = f"D-Plan_{plan.get('team_id')}_{plan.get('trade_date')}.json"
        if Path(filename).name != want:
            issues.append(Issue("filename", f"file is {Path(filename).name}, must be {want}"))

    meta = plan.get("agent_metadata") or {}
    if meta.get("run_started_at", "") > meta.get("run_completed_at", "~"):
        issues.append(Issue("metadata", "run_started_at is after run_completed_at"))

    if book is None:
        return issues
    if plan.get("team_id") != book.team_id or plan.get("trade_date") != book.trade_date:
        issues.append(Issue("identity", f"plan {plan.get('team_id')}/{plan.get('trade_date')} ≠ book "
                                        f"{book.team_id}/{book.trade_date}"))

    # every T-1 holding exactly once
    covered = set(dec_t) | set(nt_t)
    for t in sorted(set(book.holdings) - covered):
        issues.append(Issue("coverage", f"holding {t} is in neither decisions nor no_trade_decisions"))

    # action matches the book
    for d in get("decisions"):
        held = book.holdings.get(d.get("ticker"), 0)
        a = d.get("action")
        if a == "BUY" and held:
            issues.append(Issue("action", f"{d['decision_id']} BUY {d['ticker']} but {held} shares are held (ADD)"))
        if a in ("ADD", "TRIM", "SELL_ALL") and not held:
            issues.append(Issue("action", f"{d['decision_id']} {a} {d['ticker']} but nothing is held"))
        if a == "SELL_ALL" and d.get("target_weight", 0) != 0:
            issues.append(Issue("action", f"{d['decision_id']} SELL_ALL with target_weight {d['target_weight']}"))

    # orders vs the official derivation (ticker / side / shares)
    try:
        want = {(o["ticker"], o["side"], o["shares"], o["decision_ref"]) for o in derive_orders(get("decisions"), book)}
    except KeyError as e:
        issues.append(Issue("price", str(e)))
        return issues
    have = {(o.get("ticker"), o.get("side"), o.get("shares"), o.get("decision_ref")) for o in get("orders")}
    for w in sorted(want - have):
        got = [h for h in have if h[0] == w[0]]
        issues.append(Issue("order_mismatch", f"{w[0]}: formula gives {w[1]} {w[2]:,} ({w[3]}), plan has "
                                              f"{[f'{g[1]} {g[2]:,}' for g in got] or 'no order'}"))
    for h in sorted(have - want, key=str):
        if not any(w[0] == h[0] for w in want):
            issues.append(Issue("order_mismatch", f"{h[0]}: plan orders {h[1]} {h[2]} but the formula gives none"))

    orders = [o for o in get("orders") if o.get("ticker") in book.prev_close]
    for o in orders:
        if o["side"] == "SELL" and o["shares"] > book.holdings.get(o["ticker"], 0):
            issues.append(Issue("oversell", f"sell {o['ticker']} {o['shares']:,} > held "
                                            f"{book.holdings.get(o['ticker'], 0):,}"))

    # posture and cash, at T-1 closes, with the orders as submitted
    posture = (mv.get("posture") or {})
    intent, rng = posture.get("net_exposure_intent"), posture.get("target_cash_pct_range") or [0, 0.25]
    actual = posture_of(orders, book)
    if intent and actual != intent:
        buy, sell = flows(orders, book)
        issues.append(Issue("posture", f"declared {intent} but orders net {(buy - sell) / book.nav:+.2%} of NAV "
                                       f"(buy {buy:,.0f}, sell {sell:,.0f}) → {actual}"))
    ca = cash_after(orders, book)
    if not rng[0] <= ca <= rng[1]:
        issues.append(Issue("cash_range", f"cash after orders {ca:.2%} outside declared {rng}"))
    if not 0 <= ca <= 0.25:
        issues.append(Issue("cash_limit", f"cash after orders {ca:.2%} outside 0–25%"))

    # funding_for: without every funding sell, cash must fall below the declared lower bound
    funding = {d["decision_id"] for d in get("decisions") if d.get("funding_for")}
    if funding:
        rest = [o for o in orders if o.get("decision_ref") not in funding]
        if cash_after(rest, book) >= rng[0]:
            issues.append(Issue("funding_gap", f"without the funding sells {sorted(funding)} cash would be "
                                               f"{cash_after(rest, book):.2%} ≥ lower bound {rng[0]:.2%}: no gap"))

    if check_holdings:
        pos = post_positions(orders, book)
        if not 20 <= len(pos) <= 30:
            issues.append(Issue("holdings_count", f"{len(pos)} holdings after orders (must be 20–30)"))
        added = {o["ticker"] for o in orders if o["side"] == "BUY"}
        for t, sh in pos.items():
            w = sh * book.prev_close.get(t, 0) / book.nav
            cap = 0.25 if t == "2330" else 0.10
            if w > cap:
                issues.append(Issue("weight_cap" if t in added else "weight_cap_passive",
                                    f"{t} at {w:.2%} > {cap:.0%}" + ("" if t in added else " (not added today)")))
        uni = {u["code"] for u in universe()}
        for t in sorted(set(pos) - uni):
            issues.append(Issue("universe", f"{t} is not in the 150-stock list"))
    return issues


# --- output ----------------------------------------------------------------------------------------------
def filename(team_id: str, trade_date: str) -> str:
    return f"D-Plan_{team_id}_{trade_date}.json"


def write(plan: dict) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", plan["team_id"]):
        raise ValueError(f"bad team_id {plan['team_id']!r}")
    out = ROOT / settings()["paths"]["dplan_dir"] / filename(plan["team_id"], plan["trade_date"])
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(plan, ensure_ascii=False, indent=2))
    return out
