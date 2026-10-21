"""Compliance on the Trader's target portfolio, before any order exists.

Hard rules (contest) and the limits our strategy document declares are both enforced here, so trades can't drift
from the declaration: 20–30 names from the 150 list, cash 0–25% (kept inside a buffer), 2330 ≤ 25%, others ≤ 10%,
AI supply-chain segments ≥ 60%, any one segment ≤ 30%, no off_theme names, new buys only from the analysis list,
and Active Share ≥ 15% against every active ETF's top 15 when their holdings are known.

`check()` lists violations (the Trader gets them back to fix); `repair()` is the deterministic last resort.
"""
from __future__ import annotations

from dataclasses import dataclass

from .config import settings, universe

TSMC = "2330"
HARD_TSMC, HARD_NAME = 0.25, 0.10
BUFFER = 0.005                 # stay this far inside hard caps: fills at VWAP move weights
CASH_BAND = (0.01, 0.23)       # inside the 0–25% hard band; posture checks use T-1 closes, fills use T VWAP
SEGMENT_CAP = 0.30             # declared in the strategy document
AI_MIN = 0.60                  # declared: core + satellite ≥ 60%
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


def check(weights: dict[str, float], *, held: set[str], analysis_list: set[str],
          etf_top15: dict[str, dict[str, float]] | None = None) -> list[Violation]:
    """weights: ticker → target weight of nav_tradable (cash = 1 − Σ)."""
    v: list[Violation] = []
    seg = segments()
    names = {t: w for t, w in weights.items() if w > 0}
    n = len(names)
    if not 20 <= n <= 30:
        v.append(Violation("holdings_count", f"{n} holdings (must be 20–30)"))
    for t in sorted(set(names) - set(seg)):
        v.append(Violation("universe", f"{t} is not in the 150-stock list"))
    for t, w in names.items():
        cap = (HARD_TSMC if t == TSMC else HARD_NAME) - BUFFER
        if w > cap:
            v.append(Violation("weight_cap", f"{t} {w:.2%} > {cap:.2%}"))
    cash = 1 - sum(names.values())
    if not CASH_BAND[0] <= cash <= CASH_BAND[1]:
        v.append(Violation("cash", f"cash {cash:.2%} outside {CASH_BAND[0]:.0%}–{CASH_BAND[1]:.0%}"))
    by_seg: dict[str, float] = {}
    for t, w in names.items():
        by_seg[seg.get(t, "unknown")] = by_seg.get(seg.get(t, "unknown"), 0) + w
    for s, w in sorted(by_seg.items()):
        if s == "off_theme":
            v.append(Violation("off_theme", f"off_theme names {sorted(t for t in names if seg.get(t) == s)}"))
        elif w > SEGMENT_CAP:
            v.append(Violation("segment_cap", f"{s} {w:.2%} > {SEGMENT_CAP:.0%}"))
    ai = sum(w for s, w in by_seg.items() if ai_segment(s))
    if ai < AI_MIN:
        v.append(Violation("ai_min", f"AI supply-chain segments {ai:.2%} < {AI_MIN:.0%} of NAV"))
    for t in sorted(set(names) - held - analysis_list):
        v.append(Violation("not_in_list", f"new buy {t} is not on today's analysis list"))
    for etf, top in (etf_top15 or {}).items():
        a = active_share(names, top)
        if a < ACTIVE_SHARE_MIN:
            v.append(Violation("active_share", f"Active Share vs {etf} {a:.1%} < 15%"))
    return v


def repair(weights: dict[str, float], *, held: set[str], analysis_list: set[str]) -> tuple[dict[str, float], list[str]]:
    """Deterministic fixes for what can be fixed without judgment. Returns (weights, notes). Holdings count and
    Active Share need new names, which is the Trader's call, so those stay violations."""
    seg = segments()
    notes = []
    w = {t: x for t, x in weights.items() if x > 0}
    for t in list(w):
        if t not in seg or seg[t] == "off_theme" or (t not in held and t not in analysis_list):
            notes.append(f"dropped {t} ({'not allowed' if t in seg else 'not in universe'})")
            w.pop(t)
    for t in w:
        cap = (HARD_TSMC if t == TSMC else HARD_NAME) - BUFFER
        if w[t] > cap:
            notes.append(f"clipped {t} {w[t]:.2%} → {cap:.2%}")
            w[t] = cap
    for s in {seg[t] for t in w}:
        tot = sum(x for t, x in w.items() if seg[t] == s)
        if tot > SEGMENT_CAP - BUFFER:
            k = (SEGMENT_CAP - BUFFER) / tot
            notes.append(f"scaled {s} {tot:.2%} → {SEGMENT_CAP - BUFFER:.2%}")
            for t in w:
                if seg[t] == s:
                    w[t] *= k
    total = sum(w.values())
    lo, hi = 1 - CASH_BAND[1], 1 - CASH_BAND[0]
    if total > hi:
        notes.append(f"scaled invested {total:.2%} → {hi - BUFFER:.2%} (cash floor)")
        w = {t: x * (hi - BUFFER) / total for t, x in w.items()}
    elif total < lo and total > 0:
        # scale up, but never through a cap: names at their cap stay there
        target = lo + BUFFER
        for _ in range(10):
            room = {t: (HARD_TSMC if t == TSMC else HARD_NAME) - BUFFER - x for t, x in w.items()}
            free = sum(x for t, x in w.items() if room[t] > 1e-9)
            gap = target - sum(w.values())
            if gap <= 1e-9 or free <= 0:
                break
            for t in w:
                if room[t] > 1e-9:
                    w[t] = min(w[t] * (1 + gap / free), w[t] + room[t])
        notes.append(f"scaled invested {total:.2%} → {sum(w.values()):.2%} (cash ceiling)")
    return {t: round(x, 6) for t, x in w.items()}, notes
