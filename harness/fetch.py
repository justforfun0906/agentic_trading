"""Fetchers into the market DB.

  python -m harness.fetch backfill   # ~400 trading days of daily bars (FinMind), US daily + TW 60m (yfinance)
  python -m harness.fetch daily      # official TWSE/TPEx closes for the latest session + recent US / 60m / indices
  python -m harness.fetch status     # coverage table

Sources:
- TWSE / TPEx OpenAPI daily quotes: authoritative closes for the latest session (the order formula uses them).
- FinMind TaiwanStockPrice: daily history for the 150 stocks and the TAIEX / TPEx indices (`FINMIND_TOKEN` optional).
- yfinance: US indices and stocks (daily) and TW 60m bars (`.TW` / `.TWO`, ~730-day limit).
- Fugle: TW 60m bars when `FUGLE_API_KEY` is set (preferred over yfinance; covers names yfinance lacks).
"""
from __future__ import annotations

import argparse
import logging
import time
from datetime import date, datetime, timedelta

import pandas as pd
import requests

from .config import TPE, env, settings, universe
from .marketdb import TW_CLOSE_AVAIL, US_CLOSE_AVAIL, MarketDB, db

log = logging.getLogger(__name__)

TWSE_ALL = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
TPEX_ALL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
FINMIND = "https://api.finmindtrade.com/api/v4/data"
TW_INDICES = {"TAIEX": "TAIEX", "TPEx": "TPEX"}   # FinMind data_id -> our symbol
UA = {"User-Agent": "Mozilla/5.0 (agentic_trading research)"}


def _num(x) -> float | None:
    try:
        return float(str(x).replace(",", "").strip())
    except ValueError:
        return None   # '---', '' etc. = no trade


def _roc_date(s: str) -> pd.Timestamp:
    s = s.strip()
    return pd.Timestamp(date(int(s[:-4]) + 1911, int(s[-4:-2]), int(s[-2:])))


def _get_json(url: str, params: dict | None = None, tries: int = 3):
    for i in range(tries):
        try:
            r = requests.get(url, params=params, headers=UA, timeout=30)
            r.raise_for_status()
            return r.json()
        except (requests.RequestException, ValueError):
            if i == tries - 1:
                raise
            time.sleep(3 * (i + 1))


def _daily_frame(rows: list[dict], source: str, avail: timedelta) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["tf"] = "1d"
    df["ts"] = pd.to_datetime(df["ts"]).dt.normalize()
    df["avail_at"] = df["ts"] + avail
    df["source"] = source
    return df


# --- official latest session ----------------------------------------------------------------------------
def official_latest(mdb: MarketDB) -> dict:
    codes = {u["code"]: u["market"] for u in universe()}
    out = {}
    for market, url in (("twse", TWSE_ALL), ("tpex", TPEX_ALL)):
        data = _get_json(url)
        rows = []
        for r in data:
            if market == "twse":
                code, d, o, h, l, c, v = (r["Code"], r["Date"], r["OpeningPrice"], r["HighestPrice"],
                                          r["LowestPrice"], r["ClosingPrice"], r["TradeVolume"])
            else:
                code, d, o, h, l, c, v = (r["SecuritiesCompanyCode"], r["Date"], r["Open"], r["High"], r["Low"],
                                          r["Close"], r["TradingShares"])
            if codes.get(code) != market or _num(c) is None:
                continue
            rows.append(dict(symbol=code, ts=_roc_date(d), open=_num(o), high=_num(h), low=_num(l), close=_num(c),
                             volume=_num(v)))
        n = mdb.upsert_bars(_daily_frame(rows, market, TW_CLOSE_AVAIL))
        mdb.log_fetch(market, url, n, f"session {rows[0]['ts'].date() if rows else '?'}")
        out[market] = n
    missing = set(codes) - set(mdb.bars(list(codes), as_of=datetime.now(TPE), lookback=1)["symbol"])
    if missing:
        log.warning("no bars at all for %s", sorted(missing))
    return out


# --- FinMind history ------------------------------------------------------------------------------------
def finmind_daily(mdb: MarketDB, symbols: dict[str, str], start: str) -> int:
    """symbols: FinMind data_id -> our symbol."""
    token = env("FINMIND_TOKEN", required=False)
    total = 0
    for i, (data_id, sym) in enumerate(symbols.items()):
        params = {"dataset": "TaiwanStockPrice", "data_id": data_id, "start_date": start}
        if token:
            params["token"] = token
        try:
            js = _get_json(FINMIND, params)
        except Exception as e:
            log.warning("finmind %s failed: %s", data_id, e)
            continue
        rows = [dict(symbol=sym, ts=r["date"], open=r["open"], high=r["max"], low=r["min"], close=r["close"],
                     volume=r["Trading_Volume"]) for r in js.get("data", []) if r.get("close")]
        n = mdb.upsert_bars(_daily_frame(rows, "finmind", TW_CLOSE_AVAIL))
        total += n
        if not token and i % 50 == 49:
            time.sleep(2)
    mdb.log_fetch("finmind", FINMIND, total, f"TaiwanStockPrice {len(symbols)} ids from {start}")
    return total


# --- yfinance -------------------------------------------------------------------------------------------
def _yf(tickers: list[str], **kw) -> pd.DataFrame:
    import yfinance as yf
    df = yf.download(tickers, progress=False, auto_adjust=False, group_by="ticker", threads=True, **kw)
    if df.empty:
        return df
    if not isinstance(df.columns, pd.MultiIndex):
        df.columns = pd.MultiIndex.from_product([tickers, df.columns])
    long = df.stack(level=0, future_stack=True).reset_index()
    long.columns = ["ts", "ticker", *long.columns[2:]]
    return long.rename(columns=str.lower).dropna(subset=["close"])


def yf_us_daily(mdb: MarketDB, period: str = "2y") -> int:
    cfg = settings()["data"]["us_symbols"]
    tickers = cfg["indices"] + cfg["stocks"]
    df = _yf(tickers, period=period, interval="1d")
    if df.empty:
        return 0
    df = df.rename(columns={"ticker": "symbol"})
    df["ts"] = pd.to_datetime(df["ts"]).dt.tz_localize(None).dt.normalize()
    df["tf"] = "1d"
    # ^TWII is a Taipei session; everything else closes in New York.
    df["avail_at"] = df["ts"] + df["symbol"].map(lambda s: TW_CLOSE_AVAIL if s == "^TWII" else US_CLOSE_AVAIL)
    df["source"] = "yfinance"
    n = mdb.upsert_bars(df)
    mdb.log_fetch("yfinance", "https://finance.yahoo.com", n, f"US daily {len(tickers)} tickers {period}")
    return n


def yf_tw_60m(mdb: MarketDB, period: str = "730d", batch: int = 30) -> int:
    suffix = {"twse": ".TW", "tpex": ".TWO"}
    tick = {u["code"] + suffix[u["market"]]: u["code"] for u in universe()}
    total = 0
    names = list(tick)
    for i in range(0, len(names), batch):
        df = _yf(names[i:i + batch], period=period, interval="60m")
        if df.empty:
            continue
        df["symbol"] = df["ticker"].map(tick)
        ts = pd.to_datetime(df["ts"])
        df["ts"] = (ts.dt.tz_convert("Asia/Taipei") if ts.dt.tz is not None else ts).dt.tz_localize(None)
        df["tf"] = "60m"
        # Bars start on the hour; the last session bar is 13:00-13:30.
        df["avail_at"] = (df["ts"] + timedelta(hours=1)).where(df["ts"].dt.hour < 13,
                                                                df["ts"].dt.normalize() + timedelta(hours=13, minutes=35))
        df["source"] = "yfinance"
        total += mdb.upsert_bars(df)
    mdb.log_fetch("yfinance", "https://finance.yahoo.com", total, f"TW 60m {len(names)} tickers {period}")
    return total


def yf_splits(mdb: MarketDB) -> int:
    """Splits and stock dividends (除權) for the TW universe. FinMind/official daily bars are unadjusted;
    the SDK uses these ratios to back-adjust them for indicators (orders always use raw prices)."""
    import yfinance as yf
    suffix = {"twse": ".TW", "tpex": ".TWO"}
    rows = []
    for u in universe():
        try:
            sp = yf.Ticker(u["code"] + suffix[u["market"]]).splits
        except Exception as e:
            log.warning("splits %s: %s", u["code"], e)
            continue
        rows += [dict(symbol=u["code"], ex_date=pd.Timestamp(d).tz_localize(None).normalize(), ratio=float(r),
                      source="yfinance") for d, r in sp.items() if r and r != 1]
    n = mdb.upsert_splits(pd.DataFrame(rows))
    mdb.log_fetch("yfinance", "https://finance.yahoo.com", n, f"splits for {len(universe())} TW stocks")
    return n


# --- Fugle ---------------------------------------------------------------------------------------------
def fugle_tw_60m(mdb: MarketDB, days: int, symbols: list[str] | None = None, chunk_days: int = 90) -> int:
    """TW 60m candles from Fugle's historical API, in `chunk_days` windows, throttled to the plan's rate limit.

    Fugle prices are raw (the SDK back-adjusts them with `splits`) and volume is in lots (張), converted to shares.
    A symbol fetched from Fugle has its yfinance 60m bars removed, so adjusted and raw prices never mix."""
    from fugle_marketdata import RestClient

    client = RestClient(api_key=env("FUGLE_API_KEY")).stock
    pause = 60 / settings()["data"].get("fugle", {}).get("requests_per_minute", 55)
    symbols = symbols or [u["code"] for u in universe()]
    end, total = date.today(), 0
    for sym in symbols:
        rows, start = [], end - timedelta(days=days)
        while start <= end:
            stop = min(start + timedelta(days=chunk_days), end)
            try:
                js = client.historical.candles(symbol=sym, timeframe="60", fields="open,high,low,close,volume",
                                               **{"from": start.isoformat(), "to": stop.isoformat()})
                if isinstance(js, dict) and js.get("statusCode", 200) >= 400:
                    raise RuntimeError(js.get("message", js))
                rows += js.get("data", []) if isinstance(js, dict) else []
            except Exception as e:
                log.warning("fugle %s %s..%s: %s", sym, start, stop, e)
            time.sleep(pause)
            start = stop + timedelta(days=1)
        if not rows:
            continue
        df = pd.DataFrame(rows).drop_duplicates("date")
        ts = pd.to_datetime(df["date"])
        df["ts"] = (ts.dt.tz_convert("Asia/Taipei") if ts.dt.tz is not None else ts).dt.tz_localize(None)
        df = df[df["ts"].dt.hour.between(9, 13)]   # regular session only (drops 盤後定價 14:00+ bars)
        df["volume"] = df["volume"] * 1000
        df = df.assign(symbol=sym, tf="60m", source="fugle")
        if days > 30:   # full backfill: replace yfinance history for this symbol
            with mdb.lock:
                mdb._cur().execute("DELETE FROM bars WHERE symbol=? AND tf='60m' AND source='yfinance'", [sym])
        df["avail_at"] = (df["ts"] + timedelta(hours=1)).where(df["ts"].dt.hour < 13,
                                                                df["ts"].dt.normalize() + timedelta(hours=13, minutes=35))
        total += mdb.upsert_bars(df)
    mdb.log_fetch("fugle", "https://api.fugle.tw/marketdata/v1.0/stock/historical/candles", total,
                  f"TW 60m {len(symbols)} symbols {days}d")
    return total


def tw_60m(mdb: MarketDB, days: int) -> int:
    """Fugle when a key is configured, otherwise yfinance."""
    if env("FUGLE_API_KEY", required=False):
        return fugle_tw_60m(mdb, days)
    return yf_tw_60m(mdb, f"{min(days, 729)}d")


def main_fugle_60m():
    """python -c 'from harness.fetch import main_fugle_60m; main_fugle_60m()': Fugle 60m backfill only."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("fugle 60m rows: %s", fugle_tw_60m(db(), 730))


# --- entry points ---------------------------------------------------------------------------------------
def backfill(mdb: MarketDB | None = None):
    mdb = mdb or db()
    days = settings()["data"].get("history_days", 400)
    start = (date.today() - timedelta(days=int(days * 1.5))).isoformat()   # trading days -> calendar days
    log.info("FinMind daily from %s", start)
    log.info("finmind rows: %s", finmind_daily(mdb, {**{u["code"]: u["code"] for u in universe()}, **TW_INDICES},
                                               start))
    log.info("official rows: %s", official_latest(mdb))
    log.info("US daily rows: %s", yf_us_daily(mdb, "2y"))
    log.info("TW 60m rows: %s", tw_60m(mdb, 730))
    log.info("splits: %s", yf_splits(mdb))


def daily(mdb: MarketDB | None = None):
    mdb = mdb or db()
    start = (date.today() - timedelta(days=14)).isoformat()
    log.info("official rows: %s", official_latest(mdb))
    log.info("index rows: %s", finmind_daily(mdb, TW_INDICES, start))
    # fills any session the official endpoint no longer serves (it only has the latest one); never overwrites it
    log.info("stock gap-fill rows: %s", finmind_daily(mdb, {u["code"]: u["code"] for u in universe()}, start))
    log.info("US daily rows: %s", yf_us_daily(mdb, "1mo"))
    log.info("TW 60m rows: %s", tw_60m(mdb, 5))
    log.info("splits: %s", yf_splits(mdb))


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["backfill", "daily", "status"])
    a = p.parse_args()
    if a.cmd == "backfill":
        backfill()
    elif a.cmd == "daily":
        daily()
    print(db().coverage().to_string())


if __name__ == "__main__":
    main()
