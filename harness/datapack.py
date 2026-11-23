"""DataPack (organiser spec v4.3, docs/official/DataPack_規格書_v4.3.md): validate, store, summarise.

The DataPack is the only source of our real account and positions. It arrives by hand (Discord upload), is checked
here, saved under data/datapacks/ (gitignored) and recorded on the blackboard as artifact kind=datapack key=trade_date.
"""
from __future__ import annotations

import json
from pathlib import Path

from .config import ROOT, settings

DIR = ROOT / "data" / "datapacks"
TOP = ["schema_version", "doc_type", "team_id", "trade_date", "as_of_date", "generated_at", "missing",
       "prev_day_orders", "account", "holdings", "compliance"]
ACCOUNT = ["cash", "cash_ratio_tradable", "nav_tradable", "aum", "receivable_cash", "holdings_count"]
HOLDING = ["code", "shares", "receivable_shares", "close_price", "tradable_weight"]


def validate(dp: dict) -> tuple[list[str], list[str]]:
    """(errors, warnings). Errors mean the file can't be used; warnings are worth a human look."""
    err, warn = [], []
    if not isinstance(dp, dict) or dp.get("doc_type") != "DataPack":
        return ["not a DataPack (doc_type != 'DataPack')"], []
    err += [f"missing field `{k}`" for k in TOP if k not in dp]
    team = settings().get("team_id")
    if team and not str(team).endswith("XXX") and dp.get("team_id") != team:
        err.append(f"team_id {dp.get('team_id')!r} ≠ config {team!r}")
    elif str(team).endswith("XXX"):
        warn.append(f"config team_id is still {team}; DataPack says {dp.get('team_id')}")
    missing = dp.get("missing") or []
    acct, hold = dp.get("account"), dp.get("holdings")
    if "prev_settlement" in missing:
        warn.append("prev_settlement missing: account/holdings are null, download again after settlement")
    else:
        if acct is None:
            err.append("account is null but prev_settlement is not listed in missing")
        else:
            err += [f"account.{k} missing" for k in ACCOUNT if k not in acct]
        if hold is None:
            err.append("holdings is null but prev_settlement is not listed in missing")
        else:
            for h in hold:
                err += [f"holding {h.get('code')}: `{k}` missing" for k in HOLDING if k not in h]
                if h.get("close_price") is None and h.get("shares"):
                    warn.append(f"{h.get('code')}: close_price null (counted as 0 in nav_tradable)")
            if acct and acct.get("holdings_count") != sum(1 for h in hold if h.get("shares", 0) > 0):
                warn.append("account.holdings_count ≠ number of holdings with shares > 0")
    if "prev_close" in missing:
        warn.append("prev_close missing: some upload checks will be skipped")
    pdo = dp.get("prev_day_orders") or {}
    if pdo.get("outcome") == "voided":
        warn.append(f"previous orders VOIDED: {pdo.get('void_reasons')}")
    if pdo.get("excluded_codes"):
        warn.append(f"excluded (unfilled) codes: {pdo['excluded_codes']}")
    comp = dp.get("compliance") or {}
    if comp.get("violations"):
        warn.append(f"⚠️ {comp['violations']} violation day(s) on record (3 = disqualified)")
    return err, warn


def save(dp: dict) -> Path:
    DIR.mkdir(parents=True, exist_ok=True)
    p = DIR / f"DataPack_{dp['team_id']}_{dp['trade_date']}.json"
    tmp = p.with_suffix(".json.tmp")
    try:   # write then rename: a failed write (full disk) never leaves an empty or partial DataPack behind
        tmp.write_text(json.dumps(dp, ensure_ascii=False, indent=2))
        tmp.replace(p)
    finally:
        tmp.unlink(missing_ok=True)
    return p


def latest() -> dict | None:
    files = sorted(DIR.glob("DataPack_*.json")) if DIR.exists() else []
    return json.loads(files[-1].read_text()) if files else None


def summary(dp: dict) -> dict:
    acct = dp.get("account") or {}
    hold = dp.get("holdings") or []
    top = sorted((h for h in hold if h.get("tradable_weight")), key=lambda h: -h["tradable_weight"])[:5]
    comp = dp.get("compliance") or {}
    return {"trade_date": dp.get("trade_date"), "as_of_date": dp.get("as_of_date"), "missing": dp.get("missing"),
            "prev_orders": (dp.get("prev_day_orders") or {}).get("outcome"),
            "nav_tradable": acct.get("nav_tradable"), "cash_ratio": acct.get("cash_ratio_tradable"),
            "holdings_count": acct.get("holdings_count"),
            "top_weights": [(h["code"], h["tradable_weight"]) for h in top],
            "violations": comp.get("violations"), "notices": comp.get("notices"),
            "recent_incidents": (comp.get("incidents") or [])[-3:]}
