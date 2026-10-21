from harness import compliance
from harness.config import universe

SEG = {u["code"]: u["segment"] for u in universe()}
AI = [c for c, s in SEG.items() if compliance.ai_segment(s)]
DEF = [c for c, s in SEG.items() if s.startswith("ballast")]


def spread(codes, w):
    """Pick names round-robin across segments so no segment exceeds its cap."""
    by = {}
    for c in codes:
        by.setdefault(SEG[c], []).append(c)
    out, i = [], 0
    while len(out) < len(codes):
        for s in sorted(by):
            if i < len(by[s]):
                out.append(by[s][i])
        i += 1
    return {c: w for c in out}


def test_clean_portfolio_passes():
    w = {"2330": 0.20, **spread([c for c in AI if c != "2330"][:18], 0.035), **spread(DEF[:4], 0.03)}
    assert compliance.check(w, held=set(), analysis_list=set(w)) == []


def test_violations_detected_and_repaired():
    off = next(c for c, s in SEG.items() if s == "off_theme")
    w = {"2330": 0.30, off: 0.05, **spread([c for c in AI if c != "2330"][:20], 0.04)}
    codes = {v.code for v in compliance.check(w, held=set(), analysis_list=set(w) - {"2454"})}
    assert {"weight_cap", "off_theme", "cash"} <= codes, codes
    fixed, notes = compliance.repair(w, held=set(), analysis_list=set(w) - {"2454"})
    assert off not in fixed and fixed["2330"] <= 0.245 and notes
    left = {v.code for v in compliance.check(fixed, held=set(), analysis_list=set(w))}
    assert not left & {"weight_cap", "off_theme", "cash"}, left


def test_active_share():
    same = {"2330": 0.3, "2317": 0.1}
    assert compliance.active_share(same, same) == 0
    assert compliance.active_share({"2330": 0.2}, {"2454": 0.2}) > 0.15
