"""Market DB (DuckDB): OHLCV bars for the TW universe, TW indices and the US list, per-stock daily datasets
(institutional flows, valuation, monthly revenue, TAIEX futures), active-ETF holdings, and a fetch log.

Times are Taipei local (naive TIMESTAMP, implicitly +08:00). Each bar carries `avail_at`, the moment it was
knowable; reads take an `as_of` and never return a bar with `avail_at > as_of` (look-ahead guard).
Official TWSE/TPEx closes are authoritative: a backfill source never overwrites them.
Weekly bars are resampled from daily on read.
"""
from __future__ import annotations

import threading
from datetime import datetime, timedelta

import duckdb
import pandas as pd

from .config import TPE, iso, path

OFFICIAL = ("twse", "tpex")
OFFICIAL_SERIES = ("twse", "tpex", "mops", "taifex")   # stock_daily rows from these are never overwritten by vendors
TW_CLOSE_AVAIL = timedelta(hours=14, minutes=30)     # TW daily bar knowable at 14:30 on its date
US_CLOSE_AVAIL = timedelta(days=1, hours=5, minutes=15)  # US close lands ~04:00-05:00 Taipei the next day

SCHEMA = """
CREATE TABLE IF NOT EXISTS bars (
  symbol VARCHAR, tf VARCHAR, ts TIMESTAMP, open DOUBLE, high DOUBLE, low DOUBLE, close DOUBLE, volume DOUBLE,
  avail_at TIMESTAMP, source VARCHAR, fetched_at TIMESTAMP, PRIMARY KEY (symbol, tf, ts));
CREATE TABLE IF NOT EXISTS splits (
  symbol VARCHAR, ex_date DATE, ratio DOUBLE, source VARCHAR, fetched_at TIMESTAMP, PRIMARY KEY (symbol, ex_date));
CREATE TABLE IF NOT EXISTS stock_daily (
  dataset VARCHAR, symbol VARCHAR, date DATE, field VARCHAR, value DOUBLE,
  avail_at TIMESTAMP, source VARCHAR, fetched_at TIMESTAMP, PRIMARY KEY (dataset, symbol, date, field));
CREATE TABLE IF NOT EXISTS etf_holdings (
  etf VARCHAR, date DATE, code VARCHAR, name VARCHAR, weight DOUBLE, shares DOUBLE,
  avail_at TIMESTAMP, source VARCHAR, fetched_at TIMESTAMP, PRIMARY KEY (etf, date, code));
CREATE SEQUENCE IF NOT EXISTS fetch_seq;
CREATE TABLE IF NOT EXISTS fetch_log (
  id BIGINT DEFAULT nextval('fetch_seq') PRIMARY KEY, source VARCHAR, url VARCHAR, fetched_at TIMESTAMP,
  rows INTEGER, note VARCHAR);
"""

BAR_COLS = ["symbol", "tf", "ts", "open", "high", "low", "close", "volume", "avail_at", "source", "fetched_at"]


def _naive_tpe(dt: datetime | str | None) -> datetime:
    if dt is None:
        return datetime.now(TPE).replace(tzinfo=None, microsecond=0)
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt)
    return dt.astimezone(TPE).replace(tzinfo=None) if dt.tzinfo else dt


class MarketDB:
    def __init__(self, db_path=None, read_only: bool = False):
        self.conn = duckdb.connect(str(db_path or path("market_db")), read_only=read_only)
        if not read_only:
            self.conn.execute(SCHEMA)
        self.lock = threading.Lock()

    def _cur(self):
        return self.conn.cursor()   # DuckDB cursors are safe to use from separate threads

    # --- writes -----------------------------------------------------------------------------------------
    def upsert_bars(self, df: pd.DataFrame) -> int:
        """df columns: symbol, tf, ts, open, high, low, close, volume, avail_at, source. Returns rows written."""
        if df.empty:
            return 0
        df = df.copy()
        df["fetched_at"] = _naive_tpe(None)
        # A bar that was not yet knowable when fetched is still forming (e.g. today's session): never store it,
        # or it would surface later as if it were final.
        df = df[pd.to_datetime(df["avail_at"]) <= df["fetched_at"]]
        df = df[BAR_COLS].dropna(subset=["close"])
        with self.lock:
            cur = self._cur()
            cur.register("incoming", df)
            cur.execute(f"""
                INSERT INTO bars SELECT * FROM incoming
                ON CONFLICT (symbol, tf, ts) DO UPDATE SET
                  open=excluded.open, high=excluded.high, low=excluded.low, close=excluded.close,
                  volume=excluded.volume, avail_at=excluded.avail_at, source=excluded.source,
                  fetched_at=excluded.fetched_at
                WHERE bars.source NOT IN {OFFICIAL} OR excluded.source IN {OFFICIAL}""")
            cur.unregister("incoming")
        return len(df)

    def upsert_splits(self, df: pd.DataFrame) -> int:
        """df columns: symbol, ex_date, ratio (new shares per old share, e.g. 4.0 for a 1→4 split), source."""
        if df.empty:
            return 0
        df = df.assign(fetched_at=_naive_tpe(None))[["symbol", "ex_date", "ratio", "source", "fetched_at"]]
        with self.lock:
            cur = self._cur()
            cur.register("incoming_splits", df)
            cur.execute("INSERT OR REPLACE INTO splits SELECT * FROM incoming_splits")
            cur.unregister("incoming_splits")
        return len(df)

    def upsert_series(self, df: pd.DataFrame) -> int:
        """Long rows: dataset, symbol, date, field, value, avail_at, source. Official rows win over vendor rows,
        and a row not yet knowable when fetched is dropped (same look-ahead guard as bars)."""
        if df.empty:
            return 0
        df = df.copy()
        df["fetched_at"] = _naive_tpe(None)
        df = df[pd.to_datetime(df["avail_at"]) <= df["fetched_at"]].dropna(subset=["value"])
        df = df[["dataset", "symbol", "date", "field", "value", "avail_at", "source", "fetched_at"]]
        with self.lock:
            cur = self._cur()
            cur.register("incoming_series", df)
            cur.execute(f"""
                INSERT INTO stock_daily SELECT * FROM incoming_series
                ON CONFLICT (dataset, symbol, date, field) DO UPDATE SET
                  value=excluded.value, avail_at=excluded.avail_at, source=excluded.source,
                  fetched_at=excluded.fetched_at
                WHERE stock_daily.source NOT IN {OFFICIAL_SERIES} OR excluded.source IN {OFFICIAL_SERIES}""")
            cur.unregister("incoming_series")
        return len(df)

    def upsert_etf_holdings(self, df: pd.DataFrame) -> int:
        """Rows: etf, date, code, name, weight (fraction of NAV), shares, avail_at, source."""
        if df.empty:
            return 0
        df = df.assign(fetched_at=_naive_tpe(None))[
            ["etf", "date", "code", "name", "weight", "shares", "avail_at", "source", "fetched_at"]]
        with self.lock:
            cur = self._cur()
            cur.register("incoming_etf", df)
            cur.execute("INSERT OR REPLACE INTO etf_holdings SELECT * FROM incoming_etf")
            cur.unregister("incoming_etf")
        return len(df)

    def log_fetch(self, source: str, url: str, rows: int, note: str = "") -> int:
        with self.lock:
            return self._cur().execute(
                "INSERT INTO fetch_log(source, url, fetched_at, rows, note) VALUES (?,?,?,?,?) RETURNING id",
                [source, url, _naive_tpe(None), rows, note]).fetchone()[0]

    # --- reads ------------------------------------------------------------------------------------------
    def bars(self, symbols: list[str] | str, tf: str = "1d", as_of: str | datetime | None = None,
             lookback: int | None = 260, start: str | None = None) -> pd.DataFrame:
        """Bars up to `as_of` (inclusive of what was knowable then). `lookback` = last N bars per symbol."""
        symbols = [symbols] if isinstance(symbols, str) else list(symbols)
        base_tf = "1d" if tf == "1w" else tf
        q = ("SELECT symbol, ts, open, high, low, close, volume, source FROM bars "
             "WHERE tf=? AND symbol IN (SELECT unnest(?)) AND avail_at <= ?"
             + (" AND ts >= ?" if start else "") + " ORDER BY symbol, ts")
        params = [base_tf, symbols, _naive_tpe(as_of)] + ([pd.Timestamp(start).to_pydatetime()] if start else [])
        df = self._cur().execute(q, params).df()
        if tf == "1w" and not df.empty:
            df = (df.set_index("ts").groupby("symbol")
                  .resample("W-FRI").agg({"open": "first", "high": "max", "low": "min", "close": "last",
                                          "volume": "sum", "source": "last"})
                  .dropna(subset=["close"]).reset_index())
        if lookback and not df.empty:
            df = df.groupby("symbol", group_keys=False).tail(lookback).reset_index(drop=True)
        return df

    def closes(self, symbols: list[str], as_of=None, lookback: int = 260) -> pd.DataFrame:
        """Wide frame: index = date, columns = symbols, values = daily close."""
        df = self.bars(symbols, "1d", as_of, lookback)
        return df.pivot(index="ts", columns="symbol", values="close") if not df.empty else df

    def coverage(self) -> pd.DataFrame:
        return self._cur().execute(
            "SELECT tf, source, count(DISTINCT symbol) AS symbols, count(*) AS rows, min(ts) AS first, "
            "max(ts) AS last FROM bars GROUP BY tf, source ORDER BY tf, source").df()

    def fetch_record(self, fetch_id: int) -> dict | None:
        r = self._cur().execute("SELECT * FROM fetch_log WHERE id=?", [fetch_id]).df()
        return None if r.empty else {**r.iloc[0].to_dict(), "fetched_at": iso(r.iloc[0]["fetched_at"].to_pydatetime().replace(tzinfo=TPE))}


_db: MarketDB | None = None


def db() -> MarketDB:
    global _db
    if _db is None:
        _db = MarketDB()
    return _db


def close():
    """Release this process's writer. DuckDB refuses a second connection to the same file with another
    configuration, so the agents' read-only SDK can't open the DB while it is held (Run A fetches first)."""
    global _db
    if _db is not None:
        _db.conn.close()
        _db = None
