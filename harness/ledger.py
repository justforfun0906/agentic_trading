"""Our own account book. The contest is over: no DataPack arrives any more, so the book is our own estimate.

    book for trade date T = seed account + every D-Plan for the days seed_date ≤ d < T, filled at day d's VWAP
                            (fees 0.1425% each side + 0.3% sell tax), valued at the T-1 closes.

The seed (`data/book/seed.json`) is written once from the last settled DataPack: the contest's final official
account, plus the official closing NAVs and the compliance record for the history chart. After that no code reads a
DataPack. With no seed and no DataPack (a fresh clone) the book starts at NT$1B cash on `ops.prelim_start`.

VWAP per (day, ticker), best source first (the source is kept with every fill):
  fugle  the day's average price (Fugle `avgPrice`) captured by the fund site during the session
  60m    Σ typical price × volume / Σ volume over the day's 60-minute bars
  hlc3   (high + low + close) / 3 of the daily bar
  close  the daily close (last resort)
A fill is skipped (and noted) only when there is no bar at all for that day yet.

    python -m harness.ledger seed [--force]   write the seed from the last settled DataPack
    python -m harness.ledger show [--date T]  print the book for T (default: the next trade date)
"""
from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass, field

import pandas as pd

from .config import ROOT, iso, settings

log = logging.getLogger(__name__)

DIR = ROOT / "data" / "book"
SEED = DIR / "seed.json"
FEE, TAX = 0.001425, 0.003
START_CASH = 1_000_000_000.0


@dataclass
class Position:
    trade_date: str
    cash: float
    holdings: dict[str, int]
    base: str                                     # what the book started from
    applied: list[str] = field(default_factory=list)
    fills: list[dict] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    def note(self) -> str:
        srcs = sorted({f["src"] for f in self.fills})
        s = (f"own book for {self.trade_date}: {self.base} plus the D-Plans for {self.applied or 'no later day'}, "
             f"filled at the day's VWAP ({'/'.join(srcs) or 'no fills'})")
        return s + (f"; skipped (no bar yet): {self.skipped[:5]}" if self.skipped else "")


# --- seed ------------------------------------------------------------------------------------------------
def _datapacks() -> list[dict]:
    d = ROOT / "data" / "datapacks"
    out = []
    for p in sorted(d.glob(f"DataPack_{settings()['team_id']}_*.json")) if d.exists() else []:
        try:
            out.append(json.loads(p.read_text()))
        except ValueError:
            continue
    return out


def make_seed(force: bool = False) -> dict | None:
    """One time: the last settled DataPack → data/book/seed.json. None when there is no DataPack at all."""
    if SEED.exists() and not force:
        return json.loads(SEED.read_text())
    packs = [p for p in _datapacks() if p.get("account") and p.get("as_of_date")]
    if not packs:
        return None
    last = packs[-1]
    seed = {"trade_date": last["trade_date"], "as_of_date": last["as_of_date"],
            "source": f"contest DataPack {last['trade_date']} (final official account)", "created_at": iso(),
            "cash": float(last["account"]["cash"]), "nav": float(last["account"]["nav_tradable"]),
            "holdings": {h["code"]: int(h["shares"]) for h in last.get("holdings") or [] if h.get("shares")},
            "official_close_nav": {p["as_of_date"]: float(p["account"]["nav_tradable"]) for p in packs},
            "compliance": last.get("compliance") or {}}
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = SEED.with_suffix(".tmp")
    tmp.write_text(json.dumps(seed, ensure_ascii=False, indent=2))
    tmp.replace(SEED)
    log.info("seed written from %s", seed["source"])
    return seed


def seed() -> dict | None:
    return json.loads(SEED.read_text()) if SEED.exists() else make_seed()


def official_close_nav(day: str) -> float | None:
    """The contest's own closing NAV for `day` (only days up to the end of the contest)."""
    s = seed()
    return (s or {}).get("official_close_nav", {}).get(day)


def official_compliance() -> dict:
    return (seed() or {}).get("compliance") or {}


# --- VWAP ------------------------------------------------------------------------------------------------
def _fugle_vwaps(day: str) -> dict[str, float]:
    f = ROOT / "data" / "fundsite" / "days" / f"{day}.json"
    if not f.exists():
        return {}
    px = json.loads(f.read_text()).get("px") or {}
    out = {}
    for t, v in px.items():
        src = v.get("vwap_src")
        # older frozen files have no vwap_src: a vwap different from the last trade can only be Fugle's avgPrice
        if v.get("vwap") and (src == "fugle" or (src is None and v["vwap"] != v.get("last"))):
            out[t] = float(v["vwap"])
    return out


def vwaps(sdk, day: str, tickers: list[str]) -> dict[str, tuple[float, str]]:
    """{ticker: (price, source)} for session `day`; tickers without any bar that day are left out."""
    tickers = sorted(set(tickers))
    out: dict[str, tuple[float, str]] = {t: (p, "fugle") for t, p in _fugle_vwaps(day).items() if t in tickers}
    rest = [t for t in tickers if t not in out]
    if rest:
        h = sdk.bars_many(rest, "60m", start=day, end=f"{day} 23:59:59", adjusted=False)
        if not h.empty:
            h = h[pd.to_datetime(h.ts).dt.strftime("%Y-%m-%d") == day]
            h = h.assign(tp=(h.high + h.low + h.close) / 3 * h.volume)
            g = h.groupby("symbol")[["tp", "volume"]].sum()
            for t, r in g.iterrows():
                if r.volume > 0:
                    out[t] = (float(r.tp / r.volume), "60m")
    rest = [t for t in tickers if t not in out]
    if rest:
        d = sdk.bars_many(rest, "1d", start=day, end=day, adjusted=False)
        for r in d.itertuples() if not d.empty else []:
            if str(pd.Timestamp(r.ts).date()) != day:
                continue
            if r.high and r.low and r.close:
                out[r.symbol] = (float((r.high + r.low + r.close) / 3), "hlc3")
            elif r.close:
                out[r.symbol] = (float(r.close), "close")
    return out


# --- the book --------------------------------------------------------------------------------------------
def _plans(start: str, before: str) -> list[tuple[str, dict]]:
    team = settings()["team_id"]
    out = []
    for f in sorted((ROOT / settings()["paths"]["dplan_dir"]).glob(f"D-Plan_{team}_*.json")):
        d = f.stem.rsplit("_", 1)[1]
        if start <= d < before:
            out.append((d, json.loads(f.read_text())))
    return out


def position(sdk, trade_date: str) -> Position:
    """Shares and cash at the open of `trade_date` (before its own orders)."""
    s = seed()
    if s:
        hold, cash, base = dict(s["holdings"]), float(s["cash"]), s["trade_date"]
        label = s["source"]
    else:
        base = str(settings().get("ops", {}).get("prelim_start", "2026-10-26"))
        hold, cash, label = {}, START_CASH, "the starting book (NT$1B cash)"
    pos = Position(trade_date, cash, hold, label)
    for d, plan in _plans(base, trade_date):
        orders = plan.get("orders") or []
        px = vwaps(sdk, d, [o["ticker"] for o in orders])
        for o in orders:
            t, q = o["ticker"], int(o["shares"])
            if t not in px:
                pos.skipped.append(f"{d}:{t}")
                continue
            p, src = px[t]
            if o["side"] == "BUY":
                pos.holdings[t] = pos.holdings.get(t, 0) + q
                pos.cash -= q * p * (1 + FEE)
            else:
                q = min(q, pos.holdings.get(t, 0))      # never sell more than the book holds
                pos.holdings[t] = pos.holdings.get(t, 0) - q
                pos.cash += q * p * (1 - FEE - TAX)
            pos.fills.append({"date": d, "ticker": t, "side": o["side"], "shares": q, "price": round(p, 4), "src": src})
        pos.applied.append(d)
    pos.holdings = {k: v for k, v in pos.holdings.items() if v > 0}
    return pos


def weights(sdk, trade_date: str) -> dict[str, float]:
    """Book weights at the T-1 closes (what the D-Plan's order formula uses)."""
    from .dplan_build import book_from
    book, _ = book_from(sdk, trade_date, [])
    return {t: sh * book.prev_close[t] / book.nav for t, sh in book.holdings.items() if t in book.prev_close}


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["seed", "show"])
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--date")
    a = ap.parse_args()
    if a.cmd == "seed":
        s = make_seed(force=a.force)
        print(json.dumps({k: v for k, v in (s or {}).items() if k != "compliance"}, ensure_ascii=False, indent=1)[:2000]
              if s else "no DataPack: the book starts from NT$1B cash")
        return
    from .dplan_build import book_from, next_trade_date
    from .tools_core import _sdk
    td = a.date or next_trade_date(iso())
    sdk = _sdk(type("Ctx", (), {"as_of": iso()}))
    book, notes = book_from(sdk, td, [])
    print(f"trade date {td}: NAV {book.nav:,.0f}, cash {book.cash:,.0f} ({book.cash / book.nav:.2%}), "
          f"{len(book.holdings)} holdings")
    for n in notes:
        print(" -", n)
    for t, sh in sorted(book.holdings.items(), key=lambda kv: -kv[1] * book.prev_close.get(kv[0], 0)):
        print(f"  {t} {sh:>9,} × {book.prev_close.get(t, 0):>9,.2f} = {sh * book.prev_close.get(t, 0) / book.nav:6.2%}")


if __name__ == "__main__":
    main()
