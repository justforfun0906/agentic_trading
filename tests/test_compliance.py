from harness import compliance
from harness.config import universe

SEG = {u["code"]: u["segment"] for u in universe()}
AI = [c for c, s in SEG.items() if compliance.ai_segment(s)]
DEF = [c for c, s in SEG.items() if s.startswith("ballast")]


def spread(codes, w):
    """Pick names round-robin across segments."""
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


def _focus_book(segment, n=7):
    bet = [c for c, s in SEG.items() if s == segment and c != "2330"][:n]
    fill = [c for c in AI if SEG[c] != segment and c != "2330"][:20 - len(bet)]
    return {**{c: 0.09 for c in bet}, **{c: 0.012 for c in fill}}


def test_focus_bet():
    off = {"mode": "offense", "segments": ["pcb_ccl_substrates"]}
    w = _focus_book("pcb_ccl_substrates")
    assert compliance.check(w, held=set(), analysis_list=set(w), focus=off) == []
    spread_out = {c: 0.04 for c in AI[:22]}
    codes = {v.code for v in compliance.check(spread_out, held=set(), analysis_list=set(spread_out), focus=off)}
    assert {"focus_min", "weight_cap"} <= codes, codes


def test_defense_bet_needs_no_ai_names():
    w = _focus_book("ballast_telecom_staples")
    d = {"mode": "defense", "segments": ["ballast_telecom_staples"]}
    assert compliance.check(w, held=set(), analysis_list=set(w), focus=d) == []


def test_filler_must_buy_one_lot():
    off = {"mode": "offense", "segments": ["pcb_ccl_substrates"]}
    w = _focus_book("pcb_ccl_substrates")
    c = next(t for t in w if w[t] < 0.05)
    lot = {c: 0.02}                                  # one lot costs 2% of NAV
    w[c] = 0.01
    assert "min_lot" in {v.code for v in compliance.check(w, held=set(), analysis_list=set(w), focus=off, lot=lot)}
    fixed, _ = compliance.repair(w, held=set(), analysis_list=set(w), focus=off, lot=lot)
    assert fixed[c] >= 0.02 and compliance.check(fixed, held=set(), analysis_list=set(w), focus=off, lot=lot) == []


def test_focus_capacity_catches_a_bet_too_few_names_can_carry():
    tel = [c for c, s in SEG.items() if s == "ballast_telecom_staples"][:5]
    fin = [c for c, s in SEG.items() if s == "ballast_financials"][:5]
    cap = compliance.focus_capacity(set(tel + fin))
    one = {"segments": ["ballast_telecom_staples"], "weight_range": [0.6, 0.68]}
    two = {"segments": ["ballast_telecom_staples", "ballast_financials"], "weight_range": [0.6, 0.68]}
    assert "47.5%" in compliance.focus_shortfall(one, cap)
    assert compliance.focus_shortfall(two, cap) is None
