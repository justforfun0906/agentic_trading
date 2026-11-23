"""Compliance on the Trader's target portfolio, before any order exists.

Hard rules (contest) and the limits our strategy document declares are both enforced here, so trades can't drift
from the declaration: 20–30 names from the 150 list, cash 0–25% (kept inside a buffer), 2330 ≤ 25%, others ≤ 10%,
no off_theme names, new buys only from the analysis list, the Director's concentrated bet (at least 60% of NAV in
its focus segments, everything else small lots that only fill the 20-name minimum),
and Active Share ≥ 15% against every active ETF's top 15 when their holdings are known.

`check()` lists violations (the Trader gets them back to fix); `repair()` is the deterministic last resort.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import settings, universe

TSMC = "2330"
HARD_TSMC, HARD_NAME = 0.25, 0.10
BUFFER = 0.005                 # stay this far inside hard caps: fills at VWAP move weights
CASH_BAND = (0.03, 0.23)       # inside the 0–25% hard band; a one-day rebuild fills at T VWAP, not the T-1 closes
OFFENSE_CASH_MIN = 0.01        # offense: the contest ends 11-27 and ranks on final NAV, so cash can go this low
FOCUS_MIN = 0.60               # the focus segments carry at least this much of NAV
FILLER_CAP = 0.015             # a name outside the focus segments: enough to count towards 20 holdings, no more
ACTIVE_SHARE_MIN = 0.15


@dataclass
class Violation:
    code: str
    message: str

    def __str__(self):
        return f"[{self.code}] {self.message}"


def segments() -> dict[str, str]:
    return {u["code"]: u["segment"] for u in universe()}


def ai_segment(seg: str) -> bool:
    return seg not in settings()["screen"]["ai_segments_exclude"]


def active_share(ours: dict[str, float], etf: dict[str, float], top: int = 15) -> float:
    """½ Σ|w_ours − w_etf| over both top-15 lists. The rules don't say whether the top-15 weights are renormalised,
    so compute it both ways and return the smaller (the stricter reading)."""
    a = dict(sorted(ours.items(), key=lambda kv: -kv[1])[:top])
    b = dict(sorted(etf.items(), key=lambda kv: -kv[1])[:top])
    raw = 0.5 * sum(abs(a.get(k, 0) - b.get(k, 0)) for k in set(a) | set(b))
    sa, sb = sum(a.values()) or 1, sum(b.values()) or 1
    norm = 0.5 * sum(abs(a.get(k, 0) / sa - b.get(k, 0) / sb) for k in set(a) | set(b))
    return min(raw, norm)


def cash_band(focus: dict | None) -> tuple[float, float]:
    """Allowed cash: down to OFFENSE_CASH_MIN when the Director's bet is offense, else CASH_BAND."""
    return (OFFENSE_CASH_MIN, CASH_BAND[1]) if focus and focus.get("mode") == "offense" else CASH_BAND


def name_cap(t: str, seg: dict[str, str], focus: dict | None, lot: dict[str, float] | None) -> float:
    """Largest weight allowed for one name: the contest cap, or the filler cap (at least one lot) outside the focus."""
    hard = (HARD_TSMC if t == TSMC else HARD_NAME) - BUFFER
    if not focus or seg.get(t) in focus["segments"]:
        return hard
    return min(hard, max(FILLER_CAP, (lot or {}).get(t, 0) * 1.05))


def focus_capacity(listed: set[str]) -> dict[str, dict]:
    """What each segment can carry: the names we may own (analysis list) at their caps. A bet on a segment with too
    few of them can't reach FOCUS_MIN whatever the Trader does."""
    out: dict[str, dict] = {}
    for t, s in segments().items():
        if t in listed:
            e = out.setdefault(s, {"names": [], "capacity": 0.0})
            e["names"].append(t)
            e["capacity"] = round(e["capacity"] + (HARD_TSMC if t == TSMC else HARD_NAME) - BUFFER, 4)
    return out


def focus_shortfall(focus: dict, capacity: dict[str, dict]) -> str | None:
    """Why this bet can't be built, or None."""
    room = sum(capacity.get(s, {}).get("capacity", 0) for s in focus["segments"])
    if room < focus["weight_range"][0]:
        n = sum(len(capacity.get(s, {}).get("names", [])) for s in focus["segments"])
        return f"focus {focus['segments']} 可買標的只有 {n} 檔，依單檔上限最多 {room:.1%}，低於下限 {focus['weight_range'][0]:.0%}"
    return None


def check(weights: dict[str, float], *, held: set[str], analysis_list: set[str],
          etf_top15: dict[str, dict[str, float]] | None = None, focus: dict | None = None,
          lot: dict[str, float] | None = None) -> list[Violation]:
    """weights: ticker → target weight of nav_tradable (cash = 1 − Σ). focus: the Director's bet ({mode, segments}).
    lot: ticker → weight of one lot; a target below one lot would round to zero shares and lose a holding."""
    v: list[Violation] = []
    seg = segments()
    names = {t: w for t, w in weights.items() if w > 0}
    n = len(names)
    if not 20 <= n <= 30:
        v.append(Violation("holdings_count", f"{n} holdings (must be 20–30)"))
    for t in sorted(set(names) - set(seg)):
        v.append(Violation("universe", f"{t} is not in the 150-stock list"))
    for t, w in names.items():
        cap = name_cap(t, seg, focus, lot)
        if w > cap:
            v.append(Violation("weight_cap", f"{t} {w:.2%} > {cap:.2%}"))
        if lot and w < lot.get(t, 0):
            v.append(Violation("min_lot", f"{t} {w:.2%} is below one lot ({lot[t]:.2%})"))
    cash = 1 - sum(names.values())
    band = cash_band(focus)
    if not band[0] <= cash <= band[1]:
        v.append(Violation("cash", f"cash {cash:.2%} outside {band[0]:.0%}–{band[1]:.0%}"))
    by_seg: dict[str, float] = {}
    for t, w in names.items():
        by_seg[seg.get(t, "unknown")] = by_seg.get(seg.get(t, "unknown"), 0) + w
    for s, w in sorted(by_seg.items()):
        if s == "off_theme":
            v.append(Violation("off_theme", f"off_theme names {sorted(t for t in names if seg.get(t) == s)}"))
    if focus and sum(by_seg.get(s, 0) for s in focus["segments"]) < FOCUS_MIN:
        v.append(Violation("focus_min", f"focus {focus['segments']} "
                                        f"{sum(by_seg.get(s, 0) for s in focus['segments']):.2%} < {FOCUS_MIN:.0%} of NAV"))
    for t in sorted(set(names) - held - analysis_list):
        v.append(Violation("not_in_list", f"new buy {t} is not on today's analysis list"))
    for etf, top in (etf_top15 or {}).items():
        a = active_share(names, top)
        if a < ACTIVE_SHARE_MIN:
            v.append(Violation("active_share", f"Active Share vs {etf} {a:.1%} < 15%"))
    return v


def repair(weights: dict[str, float], *, held: set[str], analysis_list: set[str], focus: dict | None = None,
           lot: dict[str, float] | None = None) -> tuple[dict[str, float], list[str]]:
    """Deterministic fixes for what can be fixed without judgment. Returns (weights, notes). Holdings count, the focus
    minimum and Active Share need the Trader's call, so those stay violations."""
    seg = segments()
    notes = []
    w = {t: x for t, x in weights.items() if x > 0}
    for t in list(w):
        if t not in seg or seg[t] == "off_theme" or (t not in held and t not in analysis_list):
            notes.append(f"dropped {t} ({'not allowed' if t in seg else 'not in universe'})")
            w.pop(t)
    for t in w:
        cap = name_cap(t, seg, focus, lot)
        if w[t] > cap:
            notes.append(f"clipped {t} {w[t]:.2%} → {cap:.2%}")
            w[t] = cap
        if lot and w[t] < lot.get(t, 0):
            notes.append(f"raised {t} {w[t]:.2%} → one lot {lot[t]:.2%}")
            w[t] = lot[t] * 1.02        # the target must survive rounding down to whole lots
    total = sum(w.values())
    band = cash_band(focus)
    lo, hi = 1 - band[1], 1 - band[0]
    if total > hi:
        notes.append(f"scaled invested {total:.2%} → {hi - BUFFER:.2%} (cash floor)")
        w = {t: x * (hi - BUFFER) / total for t, x in w.items()}
    elif total < lo and total > 0:
        # scale up, but never through a cap: names at their cap stay there
        target = lo + BUFFER
        for _ in range(10):
            room = {t: name_cap(t, seg, focus, lot) - x for t, x in w.items()}
            free = sum(x for t, x in w.items() if room[t] > 1e-9)
            gap = target - sum(w.values())
            if gap <= 1e-9 or free <= 0:
                break
            for t in w:
                if room[t] > 1e-9:
                    w[t] = min(w[t] * (1 + gap / free), w[t] + room[t])
        notes.append(f"scaled invested {total:.2%} → {sum(w.values()):.2%} (cash ceiling)")
    return {t: round(x, 6) for t, x in w.items()}, notes
