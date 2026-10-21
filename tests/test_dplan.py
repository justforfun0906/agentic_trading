"""The validator must accept the organiser's positive example and catch the negative example's three defects.

The examples carry no DataPack, so each gets a book consistent with its own numbers: NAV 102,000,000 and 2330 held at
17,000 shares (both stated in the derivation details), closes 1480 / 42.5 / 1250. They are different teams, so their
cash differs: TEAM_042's funding_for is only legitimate if its cash is low (5.1M), TEAM_043 declares an 8–15% range.
The examples list only three holdings, so the 20–30 holdings check is off for them.
"""
import copy
import json
from pathlib import Path

from harness.dplan import Book, derive_orders, target_shares, validate

OFFICIAL = Path(__file__).resolve().parent.parent / "docs" / "official"
PRICES = {"2330": 1480.0, "2891": 42.5, "2454": 1250.0, "2317": 256.0, "2412": 130.0}
HOLD = {"2330": 17000, "2317": 100000, "2412": 50000}


def load(team):
    return json.loads((OFFICIAL / f"D-Plan_{team}_2026-10-28.json").read_text())


def book(team, cash):
    return Book(team, "2026-10-28", 102_000_000, cash, dict(HOLD), dict(PRICES))


def codes(issues):
    return sorted({i.code for i in issues})


def test_positive_example_passes():
    issues = validate(load("TEAM_042"), book("TEAM_042", 5_100_000), "D-Plan_TEAM_042_2026-10-28.json",
                      check_holdings=False)
    assert issues == [], [str(i) for i in issues]


def test_negative_example_three_defects():
    issues = validate(load("TEAM_043"), book("TEAM_043", 12_000_000), "D-Plan_TEAM_043_2026-10-28.json",
                      check_holdings=False)
    assert codes(issues) == ["order_mismatch", "orphan_decision", "posture"], [str(i) for i in issues]
    assert any("I9" in i.message for i in issues if i.code == "orphan_decision")
    assert any(i.message.startswith("2330") for i in issues if i.code == "order_mismatch")


def test_formula_matches_examples():
    assert target_shares(0.23, 102_000_000, 1480) == 15000
    assert target_shares(0.045, 102_000_000, 42.5) == 108000
    plan = load("TEAM_042")
    assert [(o["ticker"], o["side"], o["shares"]) for o in derive_orders(plan["decisions"], book("TEAM_042", 0))] \
        == [(o["ticker"], o["side"], o["shares"]) for o in plan["orders"]]


def test_funding_without_gap_is_flagged():
    issues = validate(load("TEAM_042"), book("TEAM_042", 20_000_000), check_holdings=False)
    assert "funding_gap" in codes(issues)


def test_coverage_ids_and_oversell():
    plan = load("TEAM_042")
    bad = copy.deepcopy(plan)
    bad["no_trade_decisions"] = bad["no_trade_decisions"][:1]           # 2412 left uncovered
    bad["sources"][1]["source_id"] = "S02"                               # leading zero
    bad["orders"][0]["shares"] = 18000                                    # sell more than held
    got = codes(validate(bad, book("TEAM_042", 5_100_000), check_holdings=False))
    for c in ("coverage", "id_sequence", "oversell"):   # S02 matches the schema pattern; the id check catches it
        assert c in got, got


def test_filename_and_holdings_count():
    got = codes(validate(load("TEAM_042"), book("TEAM_042", 5_100_000), "D-Plan_TEAM_042_20261028.json"))
    assert "filename" in got and "holdings_count" in got
