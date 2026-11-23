"""Data SDK handed to every tool (core and agent-built) as `sdk`. Read-only.

Inside the sandbox this is the only way a tool reaches data: no network, no files. Reads follow the market DB's
look-ahead guard (see marketdb.py): a bar is returned only if its `avail_at` ≤ the run's as-of time.
"""
from __future__ import annotations

import ast
import csv
import importlib.util
from datetime import datetime
from pathlib import Path

import duckdb
import pandas as pd
import yaml

WEEKLY_AGG = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum", "source": "last",
              "last_ts": "last"}
PRICE_COLS = ["open", "high", "low", "close"]
PRE_ADJUSTED_SOURCES = {"yfinance"}   # yfinance bars arrive split-adjusted; finmind/twse/tpex/fugle are raw


class SDK:
    def __init__(self, market_db: str, as_of: str | None, tools_dir: str, segments_file: str, universe_file: str):
        self.market_db = market_db
        ts = pd.Timestamp(as_of) if as_of else pd.Timestamp(datetime.now()).tz_localize("Asia/Taipei")
        # DB times are naive Taipei local time
        self.as_of = (ts.tz_convert("Asia/Taipei") if ts.tzinfo else ts).tz_localize(None)
        self.tools_dir = Path(tools_dir)
        self.segments_file = segments_file
        self.universe_file = universe_file
        self._con = None
        try:
            from .config import settings
            lic = settings().get("licensing", {})
        except Exception:
            lic = {}
        self.blocked_sources = {src for src in ("bloomberg", "cmoney") if not lic.get(f"{src}_to_llm", False)}

    # --- low level --------------------------------------------------------------------------------------
    def con(self) -> duckdb.DuckDBPyConnection:
        if self._con is None:
            if not Path(self.market_db).exists():
                raise FileNotFoundError("market DB not built yet: run `python -m harness.fetch backfill`")
            self._con = duckdb.connect(self.market_db, read_only=True,
                                       config={"threads": 2, "memory_limit": "1GB",
                                               # no file reads, no extensions (httpfs), and SQL can't undo it
                                               "enable_external_access": False,
                                               "autoload_known_extensions": False,
                                               "autoinstall_known_extensions": False,
                                               "lock_configuration": True})
        return self._con

    def query(self, sql: str, params: list | None = None) -> pd.DataFrame:
        """Read-only SQL on the market DB. NOT filtered by as-of: add `avail_at <= sdk.as_of` yourself."""
        return self.con().execute(sql, params or []).df()

    # --- convenience ------------------------------------------------------------------------------------
    def bars(self, symbol: str, tf: str = "1d", start: str | None = None, end: str | None = None,
             last_n: int | None = None, adjusted: bool = True) -> pd.DataFrame:
        """OHLCV for one symbol indexed by ts (only bars knowable at as-of). tf: 60m | 1d | 1w."""
        df = self.bars_many([symbol], tf, start, end, adjusted)
        df = df.drop(columns="symbol").set_index("ts")
        return df.tail(last_n) if last_n else df

    def bars_many(self, symbols: list[str], tf: str = "1d", start: str | None = None,
                  end: str | None = None, adjusted: bool = True) -> pd.DataFrame:
        """Long format: symbol, ts, open, high, low, close, volume, source.

        adjusted=True (default): prices back-adjusted for splits/stock dividends known at as-of, so returns and
        moving averages don't see fake crashes. Use adjusted=False for actual traded prices.
        1w = daily bars grouped into weeks ending Friday, labelled by the week's last trading day.
        """
        base_tf = "1d" if tf == "1w" else tf
        sql = ("SELECT symbol, ts, open, high, low, close, volume, source FROM bars "
               "WHERE tf = ? AND symbol IN (SELECT unnest(?)) AND avail_at <= ? ")
        params: list = [base_tf, [str(s) for s in symbols], self.as_of.to_pydatetime()]
        for cond, val in (("ts >= ?", start), ("ts <= ?", end)):
            if val is not None:
                sql += f"AND {cond} "
                params.append(pd.Timestamp(val).to_pydatetime())
        df = self.query(sql + "ORDER BY symbol, ts", params)
        if adjusted and not df.empty:
            df = self._adjust(df)
        if tf == "1w" and not df.empty:
            df = (df.assign(last_ts=df.ts).set_index("ts").groupby("symbol").resample("W-FRI").agg(WEEKLY_AGG)
                  .dropna(subset=["close"]).reset_index(level="symbol").reset_index(drop=True)
                  .rename(columns={"last_ts": "ts"}))[["symbol", "ts", "open", "high", "low", "close", "volume", "source"]]
        return df

    def _adjust(self, df: pd.DataFrame) -> pd.DataFrame:
        try:
            sp = self.query("SELECT symbol, ex_date, ratio FROM splits WHERE ex_date <= ? AND symbol IN (SELECT unnest(?))",
                            [self.as_of.to_pydatetime(), sorted(df.symbol.unique())])
        except duckdb.CatalogException:   # splits not fetched yet
            return df
        if sp.empty:
            return df
        df = df.copy()
        raw = ~df.source.isin(PRE_ADJUSTED_SOURCES)
        for r in sp.itertuples():
            m = raw & (df.symbol == r.symbol) & (df.ts < pd.Timestamp(r.ex_date))
            df.loc[m, PRICE_COLS] = df.loc[m, PRICE_COLS] / r.ratio
            df.loc[m, "volume"] = df.loc[m, "volume"] * r.ratio
        return df

    def closes(self, symbols: list[str], tf: str = "1d", start: str | None = None) -> pd.DataFrame:
        """Wide frame: index = ts, one column of closes per symbol."""
        df = self.bars_many(symbols, tf, start)
        return df.pivot(index="ts", columns="symbol", values="close") if not df.empty else df

    def series(self, dataset: str, symbols: list[str] | None = None, fields: list[str] | None = None,
               start: str | None = None) -> pd.DataFrame:
        """Per-stock daily datasets knowable at as-of, long format: symbol, date, field, value, source.
        dataset: inst (三大法人買賣超, shares: foreign_net/trust_net/dealer_net/total_net), valuation (per/pbr/
        dividend_yield), revenue (monthly; date = first day of the month: revenue in NT$, and from MOPS yoy_pct/
        mom_pct/ytd_yoy_pct), tx_day / tx_night (TAIEX futures near month; tx_night dated by the morning it ends),
        tx_night_live (the night session in progress: last/change/change_pct/high/low/chg_60m/px_HHMM/asof_hhmm),
        margin (融資融券 per stock, lots: margin_buy/margin_sell/margin_prev/margin_bal/margin_limit/short_sell/
        short_prev/short_bal/offset), margin_mkt (symbols TWSE/TPEX: margin_bal_lots, margin_bal_value NT$,
        short_bal_lots), txo (symbol TXO: pcr_oi, pcr_vol, call/put_oi, call/put_vol, near_expiry, near_dte,
        call_wall, put_wall, max_pain, atm_strike, synthetic_fwd, atm_straddle, implied_move_pct, iv_atm_pct),
        txo_inst (symbol TXO: {foreign,dealer,trust}_{call,put}_oi_net / _oi_net_amt NT$ / _trade_net),
        consensus / us_capex (Bloomberg uploads), estimates (CMoney uploads: field = metric:period:broker);
        vendor rows only when config licensing.<vendor>_to_llm is true."""
        sql = "SELECT symbol, date, field, value, source FROM stock_daily WHERE dataset = ? AND avail_at <= ? "
        params: list = [dataset, self.as_of.to_pydatetime()]
        if self.blocked_sources:            # licence not confirmed: these vendors' rows never reach agents
            sql += "AND source NOT IN (SELECT unnest(?)) "
            params.append(sorted(self.blocked_sources))
        if symbols:
            sql += "AND symbol IN (SELECT unnest(?)) "
            params.append([str(x) for x in symbols])
        if fields:
            sql += "AND field IN (SELECT unnest(?)) "
            params.append(list(fields))
        if start:
            sql += "AND date >= ? "
            params.append(pd.Timestamp(start).date())
        try:
            return self.query(sql + "ORDER BY symbol, date, field", params)
        except duckdb.CatalogException:
            return pd.DataFrame(columns=["symbol", "date", "field", "value", "source"])

    def series_wide(self, dataset: str, field: str, symbols: list[str] | None = None,
                    start: str | None = None) -> pd.DataFrame:
        """index = date, one column per symbol, for one field."""
        df = self.series(dataset, symbols, [field], start)
        return df.pivot(index="date", columns="symbol", values="value") if not df.empty else df

    def etf_holdings(self, etf: str | None = None) -> pd.DataFrame:
        """Latest known holdings of the active ETFs: etf, date, code, name, weight (fraction of NAV), shares."""
        sql = ("SELECT h.etf, h.date, h.code, h.name, h.weight, h.shares FROM etf_holdings h JOIN "
               "(SELECT etf, max(date) AS d FROM etf_holdings WHERE avail_at <= ? GROUP BY etf) l "
               "ON h.etf = l.etf AND h.date = l.d WHERE h.avail_at <= ? ")
        params: list = [self.as_of.to_pydatetime(), self.as_of.to_pydatetime()]
        if etf:
            sql += "AND h.etf = ? "
            params.append(etf)
        try:
            return self.query(sql + "ORDER BY h.etf, h.weight DESC", params)
        except duckdb.CatalogException:
            return pd.DataFrame(columns=["etf", "date", "code", "name", "weight", "shares"])

    def universe(self, segment: str | None = None) -> pd.DataFrame:
        """The 150 tradable stocks: code, name, market (twse/tpex), segment."""
        seg_of = {c: s for s, codes in self.segments().items() for c in codes}
        with open(self.universe_file) as f:
            df = pd.DataFrame([{**r, "segment": seg_of.get(r["code"], "unknown")} for r in csv.DictReader(f)])
        return df[df.segment == segment].reset_index(drop=True) if segment else df

    def segments(self) -> dict[str, list[str]]:
        raw = yaml.safe_load(Path(self.segments_file).read_text())
        return {k: [str(c) for c in v] for k, v in raw.items()}

    def tool(self, name: str):
        """Call another agent-built tool from inside a tool: sdk.tool('rsi')(symbol='2330')."""
        p = self.tools_dir / f"{name}.py"
        if not p.exists():
            raise KeyError(f"no agent-built tool named {name!r}")
        spec = importlib.util.spec_from_file_location(f"gen_{name}", p)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return lambda **params: mod.run(self, **params)


def read_spec(tool_file: Path) -> dict:
    """Read SPEC from an agent-built tool file without importing it."""
    for node in ast.parse(tool_file.read_text()).body:
        if isinstance(node, ast.Assign) and any(getattr(t, "id", None) == "SPEC" for t in node.targets):
            return ast.literal_eval(node.value)
    raise ValueError(f"{tool_file} has no SPEC")
