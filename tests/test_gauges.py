import numpy as np
import pandas as pd

from harness.fundsite import MARGIN_RATE, lev_loan


def test_lev_loan_flows():
    m = pd.DataFrame({"lev_bal": [100, 110, 55], "lev_prev": [90, 100, 110], "lev_buy": [0, 20, 0],
                      "lev_sell": [0, 10, 0], "lev_repay": [0, 0, 0], "lev_close": [10.0, 11.0, 5.0],
                      "lev_vwap": [10.0, 12.0, 5.0]}, index=["d1", "d2", "d3"])
    m.loc["d3", ["lev_bal", "lev_prev", "lev_sell"]] = [110, 110, 0]
    s = lev_loan(m)
    first = 100 * 1000 * 10 * MARGIN_RATE                        # starting guess: 60% of the position value
    second = first + 20 * 1000 * 12 * MARGIN_RATE - 10 * first / 100   # buys at VWAP, sells at loan per lot
    assert np.isclose(s["d1"], first) and np.isclose(s["d2"], second)
    assert np.isclose(s["d3"], second)                            # no flow: unchanged even if the price moves


def test_lev_loan_split_keeps_loan():
    # a 1→2 split doubles the lots (prev balance restated): the loan does not change
    m = pd.DataFrame({"lev_bal": [100, 200], "lev_prev": [100, 200], "lev_buy": [0, 0], "lev_sell": [0, 0],
                      "lev_repay": [0, 0], "lev_close": [10.0, 5.0], "lev_vwap": [10.0, 5.0]}, index=["a", "b"])
    s = lev_loan(m)
    assert np.isclose(s["a"], s["b"])
