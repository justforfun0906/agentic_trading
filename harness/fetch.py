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
import json
import logging
import time
from datetime import date, datetime, timedelta

import pandas as pd
import requests

from .config import TPE, env, iso, settings, universe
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
# --- P0 datasets: institutional flows, valuation, monthly revenue, TAIEX futures, active-ETF holdings --------
TWSE_T86 = "https://www.twse.com.tw/rwd/zh/fund/T86"
TPEX_INST = "https://www.tpex.org.tw/www/zh-tw/insti/dailyTrade"
TWSE_PE = "https://openapi.twse.com.tw/v1/exchangeReport/BWIBBU_ALL"
TPEX_PE = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_peratio_analysis"
TWSE_REV = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
TPEX_REV = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"
TAIFEX_REPORT = "https://www.taifex.com.tw/cht/3/futDailyMarketReport"
MONEYDJ_HOLDINGS = "https://www.moneydj.com/etf/x/basic/basic0007b.xdjhtm"
INST_AVAIL = timedelta(hours=16, minutes=30)     # T86 is out after ~15:00
PE_AVAIL = timedelta(hours=17, minutes=30)


def _series(rows: list[dict], dataset: str, source: str) -> pd.DataFrame:
    """rows: symbol, date, avail_at, + one key per field → long frame for upsert_series."""
    out = []
    for r in rows:
        for k, v in r.items():
            if k not in ("symbol", "date", "avail_at") and v is not None:
                out.append({"dataset": dataset, "symbol": r["symbol"], "date": pd.Timestamp(r["date"]).date(),
                            "field": k, "value": float(v), "avail_at": r["avail_at"], "source": source})
    return pd.DataFrame(out)


def _trading_days_back(n: int) -> list[date]:
    d, out = date.today(), []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out


def inst_flows(mdb: MarketDB, days: int = 1) -> int:
    """三大法人買賣超 per stock (shares), official TWSE T86 + TPEx, for the last `days` weekdays."""
    codes = {u["code"]: u["market"] for u in universe()}
    total = 0
    for d in _trading_days_back(days):
        rows = []
        try:
            js = _get_json(TWSE_T86, {"date": d.strftime("%Y%m%d"), "selectType": "ALLBUT0999", "response": "json"})
            if js.get("stat") == "OK":
                f = js["fields"]
                ix = {k: f.index(k) for k in ("證券代號", "外陸資買賣超股數(不含外資自營商)", "外資自營商買賣超股數",
                                              "投信買賣超股數", "自營商買賣超股數", "三大法人買賣超股數")}
                for r in js["data"]:
                    c = r[ix["證券代號"]].strip()
                    if codes.get(c) == "twse":
                        rows.append({"symbol": c, "date": d, "avail_at": pd.Timestamp(d) + INST_AVAIL,
                                     "foreign_net": (_num(r[ix["外陸資買賣超股數(不含外資自營商)"]]) or 0)
                                     + (_num(r[ix["外資自營商買賣超股數"]]) or 0),
                                     "trust_net": _num(r[ix["投信買賣超股數"]]),
                                     "dealer_net": _num(r[ix["自營商買賣超股數"]]),
                                     "total_net": _num(r[ix["三大法人買賣超股數"]])})
            n = mdb.upsert_series(_series(rows, "inst", "twse"))
            time.sleep(3)   # TWSE throttles bursts
            js = _get_json(TPEX_INST, {"type": "Daily", "sect": "EW", "date": d.strftime("%Y/%m/%d"), "response": "json"})
            rows = []
            for t in js.get("tables", []):
                # columns: code, name, foreign ex-dealer (buy, sell, net), foreign dealer (3), foreign total (3),
                # trust (3), dealer own (3), dealer hedge (3), dealer total (3), three-institution total
                for r in t.get("data", []):
                    c = r[0].strip()
                    if codes.get(c) == "tpex" and len(r) >= 24:
                        rows.append({"symbol": c, "date": d, "avail_at": pd.Timestamp(d) + INST_AVAIL,
                                     "foreign_net": _num(r[10]), "trust_net": _num(r[13]),
                                     "dealer_net": _num(r[22]), "total_net": _num(r[23])})
            n += mdb.upsert_series(_series(rows, "inst", "tpex"))
            total += n
            log.info("inst %s: %d rows", d, n)
        except Exception as e:
            log.warning("inst %s failed: %s", d, e)
        time.sleep(3)
    mdb.log_fetch("twse/tpex", f"{TWSE_T86} + {TPEX_INST}", total, f"三大法人 {days} days")
    return total


def valuation_latest(mdb: MarketDB) -> int:
    """PER / PBR / dividend yield for the latest session, official."""
    codes = {u["code"]: u["market"] for u in universe()}
    rows = {"twse": [], "tpex": []}
    for r in _get_json(TWSE_PE):
        if codes.get(r["Code"]) == "twse":
            d = _roc_date(r["Date"])
            rows["twse"].append({"symbol": r["Code"], "date": d, "avail_at": d + PE_AVAIL, "per": _num(r["PEratio"]),
                                 "pbr": _num(r["PBratio"]), "dividend_yield": _num(r["DividendYield"])})
    for r in _get_json(TPEX_PE):
        c = r["SecuritiesCompanyCode"]
        if codes.get(c) == "tpex":
            d = _roc_date(r["Date"])
            rows["tpex"].append({"symbol": c, "date": d, "avail_at": d + PE_AVAIL, "per": _num(r["PriceEarningRatio"]),
                                 "pbr": _num(r["PriceBookRatio"]), "dividend_yield": _num(r["YieldRatio"])})
    n = sum(mdb.upsert_series(_series(v, "valuation", k)) for k, v in rows.items())
    mdb.log_fetch("twse/tpex", f"{TWSE_PE} + {TPEX_PE}", n, "PER/PBR/yield latest")
    return n


def finmind_dataset(mdb: MarketDB, dataset: str, start: str, convert) -> int:
    """Per-stock FinMind history; `convert(js_row) -> row dict or None`."""
    token = env("FINMIND_TOKEN", required=False)
    total = 0
    for i, u in enumerate(universe()):
        params = {"dataset": dataset, "data_id": u["code"], "start_date": start, **({"token": token} if token else {})}
        try:
            data = _get_json(FINMIND, params).get("data", [])
        except Exception as e:
            log.warning("finmind %s %s failed: %s", dataset, u["code"], e)
            continue
        rows = [x for x in (convert(r) for r in data) if x]
        total += mdb.upsert_series(_series(rows, {"TaiwanStockPER": "valuation",
                                                  "TaiwanStockMonthRevenue": "revenue"}[dataset], "finmind"))
        if not token and i % 50 == 49:
            time.sleep(2)
    mdb.log_fetch("finmind", f"{FINMIND}?dataset={dataset}", total, f"{dataset} from {start}")
    return total


def _per_row(r):
    d = pd.Timestamp(r["date"])
    return {"symbol": r["stock_id"], "date": d, "avail_at": d + PE_AVAIL, "per": r.get("PER") or None,
            "pbr": r.get("PBR") or None, "dividend_yield": r.get("dividend_yield")}


def _revenue_row(r):
    # date = first day of the revenue month; knowable once announced (create_time), taken as end of that day
    month = pd.Timestamp(year=int(r["revenue_year"]), month=int(r["revenue_month"]), day=1)
    avail = pd.Timestamp(r["create_time"]) + timedelta(hours=23, minutes=59) if r.get("create_time") else \
        month + pd.offsets.MonthBegin(1) + timedelta(days=10)
    return {"symbol": r["stock_id"], "date": month, "avail_at": avail, "revenue": r.get("revenue")}


def revenue_latest(mdb: MarketDB) -> int:
    """The latest month's revenue for every listed/OTC company (MOPS data served by the TWSE/TPEx open APIs).
    Knowable at the 出表日期; companies may announce earlier, which the FinMind history records."""
    codes = {u["code"] for u in universe()}
    rows = []
    for url in (TWSE_REV, TPEX_REV):
        for r in _get_json(url):
            if r["公司代號"] in codes:
                ym = r["資料年月"]
                month = pd.Timestamp(year=int(ym[:-2]) + 1911, month=int(ym[-2:]), day=1)
                rows.append({"symbol": r["公司代號"], "date": month,
                             "avail_at": _roc_date(r["出表日期"]) + timedelta(hours=23, minutes=59),
                             "revenue": (_num(r["營業收入-當月營收"]) or 0) * 1000,      # 千元 → 元
                             "yoy_pct": _num(r["營業收入-去年同月增減(%)"]),
                             "mom_pct": _num(r["營業收入-上月比較增減(%)"]),
                             "ytd_yoy_pct": _num(r["累計營業收入-前期比較增減(%)"])})
    n = mdb.upsert_series(_series(rows, "revenue", "mops"))
    mdb.log_fetch("mops", f"{TWSE_REV} + {TPEX_REV}", n, "monthly revenue latest")
    return n


def _taifex_tx(day: date, market_code: str) -> dict | None:
    """Near-month TX from the TAIFEX daily report. market_code '0' = regular session, '1' = after-hours (the night
    session that ends at 05:00 on `day`). Columns are matched by header: the two sessions' tables differ."""
    import html as _html
    import re
    r = requests.post(TAIFEX_REPORT, headers=UA, timeout=30,
                      data={"queryType": "2", "marketCode": market_code, "commodity_id": "TX",
                            "queryDate": day.strftime("%Y/%m/%d")})
    t = r.text[r.text.find('id="printhere"'):]
    cell = lambda c: re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", "", c))).strip()
    rows = [[cell(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, re.S | re.I)]
            for row in re.findall(r"<tr[^>]*>(.*?)</tr>", t, re.S | re.I)]
    head = next((x for x in rows if x and x[0] == "契約"), None)
    data = next((x for x in rows if x and x[0] == "TX"), None)
    if not head or not data:
        return None
    rec = dict(zip(head, data))
    num = lambda k: _num(str(rec.get(k, "")).lstrip("▲▼").rstrip("%"))
    vol = next((k for k in ("*一般交易時段成交量", "*成交量") if k in rec), None)
    return {"contract": rec["到期月份(週別)"], "open": num("開盤價"), "high": num("最高價"), "low": num("最低價"),
            "close": num("最後成交價"), "change": num("漲跌價"), "change_pct": num("漲跌%"),
            "volume": num(vol) if vol else None, "settle": num("結算價"), "oi": num("*未沖銷契約量")}


TAIFEX_MIS = "https://mis.taifex.com.tw/futures/api"
TAIFEX_MIS_PAGE = "https://mis.taifex.com.tw/futures/AfterHoursSession/EquityIndices/FuturesDomestic/"


def _mis(endpoint: str, body: dict) -> dict:
    r = requests.post(f"{TAIFEX_MIS}/{endpoint}", json=body, headers={**UA, "Content-Type": "application/json"},
                      timeout=20)
    r.raise_for_status()
    js = r.json()
    if js.get("RtCode") != "0":
        raise RuntimeError(f"TAIFEX MIS {endpoint}: {js.get('RtMsg')}")
    return js["RtData"]


def night_summary(quote: dict, ticks: list[list[str]]) -> dict:
    """TX night session so far, from the MIS quote and 1-minute bars [HHMMSS, O, H, L, C, V]:
    last/open/high/low, change vs the reference (the day session's settlement), the close at each full hour
    (px_HHMM) and the move over the last 60 minutes."""
    f = lambda x: float(x) if x not in (None, "") else None
    last, ref = f(quote.get("CLastPrice")), f(quote.get("CRefPrice"))
    out = {"last": last, "open": f(quote.get("COpenPrice")), "high": f(quote.get("CHighPrice")),
           "low": f(quote.get("CLowPrice")), "ref": ref, "volume": f(quote.get("CTotalVolume")),
           "minutes": float(len(ticks))}
    if last is not None and ref:
        out |= {"change": round(last - ref, 2), "change_pct": round((last / ref - 1) * 100, 2)}
    for t in ticks:
        if t[0][2:4] == "00":            # the bar ending on the hour
            out[f"px_{t[0][:4]}"] = f(t[4])
    if ticks:
        out["asof_hhmm"] = float(ticks[-1][0][:4])
        if len(ticks) > 60 and last is not None:
            out["chg_60m"] = round(last - float(ticks[-61][4]), 2)
    return out


def tx_night_live(mdb: MarketDB, now: datetime | None = None) -> int:
    """Snapshot of the TX near-month night session in progress (TAIFEX MIS, 15:00–05:00). Dated like tx_night,
    by the trade date it leads into; each snapshot replaces the last one, knowable from the moment it is taken."""
    from .dplan_build import next_trade_date
    now = now or datetime.now(TPE).replace(microsecond=0)
    if 9 <= now.hour < 15:               # between sessions MIS shows the day session
        return 0
    ql = _mis("getQuoteList", {"MarketType": "1", "SymbolType": "F", "KindID": "1", "CID": "TXF", "ExpireMonth": "",
                               "RowSize": "全部", "PageNo": "", "SortColumn": "", "AscDesc": "A"})["QuoteList"]
    near = next((q for q in ql if q["SymbolID"].startswith("TXF") and q["SymbolID"].endswith("-M")
                 and q.get("CLastPrice")), None)
    if near is None:
        return 0
    chart = _mis("getChartData1M", {"SymbolID": near["SymbolID"]})
    vals = night_summary(chart.get("Quote") or near, chart.get("Ticks") or [])
    if not vals.get("last"):
        return 0
    row = {"symbol": "TX", "date": next_trade_date(now.isoformat()), "avail_at": pd.Timestamp(now.replace(tzinfo=None)),
           **{k: v for k, v in vals.items() if v is not None}}
    n = mdb.upsert_series(_series([row], "tx_night_live", "taifex_mis"))
    mdb.log_fetch("taifex_mis", f"{TAIFEX_MIS}/getChartData1M", n, f"TX night session live {near['SymbolID']}")
    return n


def taifex_tx(mdb: MarketDB, days: int = 1) -> int:
    rows = []
    for d in _trading_days_back(days):
        for code, name, avail in (("0", "tx_day", timedelta(hours=14)), ("1", "tx_night", timedelta(hours=5, minutes=5))):
            try:
                x = _taifex_tx(d, code)
            except Exception as e:
                log.warning("taifex %s %s: %s", d, name, e)
                continue
            if x:
                rows.append((name, {"symbol": "TX", "date": d, "avail_at": pd.Timestamp(d) + avail,
                                    **{k: v for k, v in x.items() if k != "contract"},
                                    "contract_month": float(x["contract"])}))
            time.sleep(1)
    n = sum(mdb.upsert_series(_series([r], ds, "taifex")) for ds, r in rows)
    mdb.log_fetch("taifex", TAIFEX_REPORT, n, f"TX near month {days} days")
    return n


# --- margin (融資融券) and TAIEX options (rebound / sentiment signals) ------------------------------------------
TWSE_MARGIN = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
TPEX_MARGIN = "https://www.tpex.org.tw/www/zh-tw/margin/balance"
TAIFEX_OPT_DL = "https://www.taifex.com.tw/cht/3/dlOptDataDown"
TAIFEX_OPT_INST_DL = "https://www.taifex.com.tw/cht/3/callsAndPutsDateDown"
MARGIN_AVAIL = timedelta(hours=21, minutes=30)   # TWSE/TPEx publish the day's credit balances in the evening
OPT_AVAIL = timedelta(hours=15, minutes=30)      # TAIFEX regular-session options report and institutional OI


def margin(mdb: MarketDB, days: int = 1) -> int:
    """融資融券餘額 for the last `days` weekdays: per stock (dataset 'margin', lots) and market totals (dataset
    'margin_mkt', symbols TWSE / TPEX; balances in lots and NT$). Official TWSE MI_MARGN + TPEx margin balance."""
    codes = {u["code"]: u["market"] for u in universe()}
    total = 0
    for d in _trading_days_back(days):
        av = pd.Timestamp(d) + MARGIN_AVAIL
        try:
            js = _get_json(TWSE_MARGIN, {"date": d.strftime("%Y%m%d"), "selectType": "ALL", "response": "json"})
            rows, mkt = [], []
            if js.get("stat") == "OK":
                for t in js.get("tables", []):
                    data = t.get("data") or []
                    if "信用交易統計" in (t.get("title") or ""):
                        tot = {r[0]: r for r in data}
                        lots, shorts, amt = (tot.get(k) for k in ("融資(交易單位)", "融券(交易單位)", "融資金額(仟元)"))
                        if lots and amt:
                            mkt.append({"symbol": "TWSE", "date": d, "avail_at": av, "margin_bal_lots": _num(lots[5]),
                                        "margin_prev_lots": _num(lots[4]), "margin_bal_value": (_num(amt[5]) or 0) * 1000,
                                        "margin_prev_value": (_num(amt[4]) or 0) * 1000,
                                        "short_bal_lots": _num(shorts[5]) if shorts else None})
                    elif "彙總" in (t.get("title") or ""):
                        # 代號 名稱 | 融資 買進 賣出 現金償還 前日餘額 今日餘額 限額 | 融券 買進 賣出 現券償還 前日餘額 今日餘額 限額 | 資券互抵
                        for r in data:
                            c = r[0].strip()
                            if codes.get(c) == "twse" and len(r) >= 15:
                                rows.append({"symbol": c, "date": d, "avail_at": av, "margin_buy": _num(r[2]),
                                             "margin_sell": _num(r[3]), "margin_prev": _num(r[5]),
                                             "margin_bal": _num(r[6]), "margin_limit": _num(r[7]),
                                             "short_sell": _num(r[9]), "short_prev": _num(r[11]),
                                             "short_bal": _num(r[12]), "offset": _num(r[14])})
            n = mdb.upsert_series(_series(rows, "margin", "twse")) + mdb.upsert_series(_series(mkt, "margin_mkt", "twse"))
            time.sleep(3)
            js = _get_json(TPEX_MARGIN, {"date": d.strftime("%Y/%m/%d"), "response": "json"})
            rows, mkt = [], []
            for t in js.get("tables", []):
                # 代號 名稱 前資餘額 資買 資賣 現償 資餘額 資屬證金 資使用率 資限額 前券餘額 券賣 券買 券償 券餘額 … 資券相抵
                for r in t.get("data") or []:
                    c = r[0].strip()
                    if codes.get(c) == "tpex" and len(r) >= 19:
                        rows.append({"symbol": c, "date": d, "avail_at": av, "margin_buy": _num(r[3]),
                                     "margin_sell": _num(r[4]), "margin_prev": _num(r[2]), "margin_bal": _num(r[6]),
                                     "margin_limit": _num(r[9]), "short_sell": _num(r[11]), "short_prev": _num(r[10]),
                                     "short_bal": _num(r[14]), "offset": _num(r[18])})
                summ = {str(s[1]).strip(): s for s in t.get("summary") or [] if len(s) > 14}
                lots, amt = summ.get("合計(張)"), summ.get("融資金(仟元)")
                if rows and lots and amt:
                    mkt.append({"symbol": "TPEX", "date": d, "avail_at": av, "margin_bal_lots": _num(lots[6]),
                                "margin_prev_lots": _num(lots[2]), "margin_bal_value": (_num(amt[6]) or 0) * 1000,
                                "margin_prev_value": (_num(amt[2]) or 0) * 1000, "short_bal_lots": _num(lots[14])})
            n += mdb.upsert_series(_series(rows, "margin", "tpex")) + mdb.upsert_series(_series(mkt, "margin_mkt", "tpex"))
            total += n
            log.info("margin %s: %d rows", d, n)
        except Exception as e:
            log.warning("margin %s failed: %s", d, e)
        time.sleep(3)
    mdb.log_fetch("twse/tpex", f"{TWSE_MARGIN} + {TPEX_MARGIN}", total, f"融資融券 {days} days")
    return total


# --- dashboard-only market gauges (fund site; no agent reads these) ---------------------------------------------
TWSE_CLOSE_ALL = "https://www.twse.com.tw/rwd/zh/afterTrading/MI_INDEX"
TAIFEX_FUT_DL = "https://www.taifex.com.tw/cht/3/futDataDown"
TAIFEX_FUT_INST_DL = "https://www.taifex.com.tw/cht/3/futContractsDateDown"
LEV_ETF = "00631L"   # 元大台灣50正2


def twse_margin_day(d: date) -> tuple[dict, pd.DataFrame] | None:
    """One session of TWSE credit for the maintenance ratio: market totals plus every listed security's margin lots
    (MI_MARGN, selectType ALL: stocks and ETFs) valued at that day's close (MI_INDEX, ALLBUT0999). Returns the
    summary row and the per-security frame (code, buy, sell, repay, prev, bal lots, close, vwap); None on a holiday."""
    js = _get_json(TWSE_MARGIN, {"date": d.strftime("%Y%m%d"), "selectType": "ALL", "response": "json"})
    if js.get("stat") != "OK":
        return None
    loan = per = None
    for t in js.get("tables", []):
        if "信用交易統計" in (t.get("title") or ""):
            amt = {r[0]: r for r in t.get("data") or []}.get("融資金額(仟元)")
            loan = (_num(amt[5]) or 0) * 1000 if amt else None
        elif "彙總" in (t.get("title") or ""):
            per = pd.DataFrame([{"code": r[0].strip(), "buy": _num(r[2]), "sell": _num(r[3]), "repay": _num(r[4]),
                                 "prev": _num(r[5]), "bal": _num(r[6])} for r in t.get("data") or [] if len(r) >= 7])
    if not loan or per is None or per.empty:
        return None
    time.sleep(3)
    px = _get_json(TWSE_CLOSE_ALL, {"date": d.strftime("%Y%m%d"), "type": "ALLBUT0999", "response": "json"})
    quotes = {}
    for t in px.get("tables", []):
        f = t.get("fields") or []
        if "證券代號" in f and "收盤價" in f:
            i_c, i_b, i_v, i_a = f.index("收盤價"), f.index("最後揭示買價"), f.index("成交股數"), f.index("成交金額")
            for r in t.get("data") or []:
                close = _num(r[i_c]) or _num(r[i_b])    # no trade: the last bid
                vol, val = _num(r[i_v]), _num(r[i_a])
                quotes[r[0].strip()] = (close, val / vol if vol and val else close)
    if not quotes:
        return None
    per["close"] = per.code.map(lambda c: (quotes.get(c) or (None, None))[0])
    per["vwap"] = per.code.map(lambda c: (quotes.get(c) or (None, None))[1])
    priced = per.dropna(subset=["close"])
    lev = per[per.code == LEV_ETF]
    row = {"symbol": "TWSE", "date": d, "avail_at": pd.Timestamp(d) + MARGIN_AVAIL, "margin_loan": loan,
           "margin_mv": float((priced.bal * 1000 * priced.close).sum()),
           "unpriced_lots": float(per[per.close.isna()].bal.sum()), "n_securities": float(len(per))}
    if not lev.empty:
        r = lev.iloc[0]
        row |= {"lev_bal": r.bal, "lev_prev": r.prev, "lev_buy": r.buy, "lev_sell": r.sell, "lev_repay": r.repay,
                "lev_close": r.close, "lev_vwap": r.vwap}
    return row, per


def margin_maint(mdb: MarketDB, days: int = 1) -> int:
    """Dataset 'margin_maint' (symbol TWSE): the inputs of the 上市 margin maintenance ratio, with and without
    00631L. Ratios are computed by the fund site (harness/fundsite.py), not stored."""
    n = 0
    for d in reversed(_trading_days_back(days)):
        try:
            got = twse_margin_day(d)
            if got:
                n += mdb.upsert_series(_series([got[0]], "margin_maint", "twse"))
        except Exception as e:
            log.warning("margin_maint %s: %s", d, e)
        time.sleep(3)
    mdb.log_fetch("twse", f"{TWSE_MARGIN} + {TWSE_CLOSE_ALL}", n, f"margin maintenance inputs {days} days")
    return n


def tmf_retail(mdb: MarketDB, days: int = 3) -> int:
    """Dataset 'tmf_retail' (symbol TMF, 微型臺指期貨): total open interest (regular session, all single-month
    contracts) and the three institutions' long / short OI. Retail = market − institutions, so
    retail long-short ratio = (inst short OI − inst long OI) / total OI."""
    now = datetime.now(TPE)
    # TAIFEX refuses a range that ends on a day not yet published (~15:00)
    end = now.date() if (now.hour, now.minute) >= (15, 30) else now.date() - timedelta(days=1)
    start = end - timedelta(days=int(days * 1.5) + 3)
    oi: dict[str, dict] = {}
    for s, e in _month_chunks(start, end):
        q = {"queryStartDate": s.strftime("%Y/%m/%d"), "queryEndDate": e.strftime("%Y/%m/%d")}
        try:
            df = _taifex_csv(TAIFEX_FUT_DL, {"down_type": "1", "commodity_id": "TMF", "commodity_id2": "", **q})
            df = df[(df["契約"].str.strip() == "TMF") & (df["交易時段"].str.strip() == "一般")
                    & ~df["到期月份(週別)"].str.contains("/")]
            df = df.assign(oi=pd.to_numeric(df["未沖銷契約數"].str.replace(",", "").str.strip(), errors="coerce"),
                           settle=pd.to_numeric(df["結算價"].str.strip(), errors="coerce"),
                           m=df["到期月份(週別)"].str.strip())
            for d, g in df.groupby(df["交易日期"].str.strip()):
                near = g[g.m.str.fullmatch(r"\d{6}") & (g.oi > 0) & (g.settle > 0)].sort_values("m")
                oi.setdefault(d, {})["oi_total"] = float(g.oi.sum())
                if not near.empty:
                    oi[d]["settle"] = near.settle.iloc[0]
        except Exception as ex:
            log.warning("tmf %s..%s: %s", s, e, ex)
        time.sleep(2)
        try:
            df = _taifex_csv(TAIFEX_FUT_INST_DL, {"commodityId": "TMF", **q})
            who = {"外資及陸資": "foreign", "自營商": "dealer", "投信": "trust"}
            for _, r in df.iterrows():
                w = who.get(str(r["身份別"]).strip())
                if not w:
                    continue
                x = oi.setdefault(str(r["日期"]).strip(), {})
                x[f"{w}_long_oi"] = _num(r["多方未平倉口數"])
                x[f"{w}_short_oi"] = _num(r["空方未平倉口數"])
        except Exception as ex:
            log.warning("tmf inst %s..%s: %s", s, e, ex)
        time.sleep(2)
    rows = []
    for d, x in oi.items():
        if not x.get("oi_total") or "foreign_long_oi" not in x:
            continue
        day = pd.Timestamp(d).date()
        il = sum(x.get(f"{w}_long_oi") or 0 for w in ("foreign", "dealer", "trust"))
        ish = sum(x.get(f"{w}_short_oi") or 0 for w in ("foreign", "dealer", "trust"))
        rows.append({"symbol": "TMF", "date": day, "avail_at": pd.Timestamp(day) + OPT_AVAIL, **x,
                     "inst_long_oi": il, "inst_short_oi": ish,
                     "retail_long_oi": x["oi_total"] - il, "retail_short_oi": x["oi_total"] - ish})
    n = mdb.upsert_series(_series(rows, "tmf_retail", "taifex"))
    mdb.log_fetch("taifex", f"{TAIFEX_FUT_DL} + {TAIFEX_FUT_INST_DL}", n, f"TMF OI + institutional OI {days} days")
    return n


def _taifex_csv(url: str, data: dict) -> pd.DataFrame:
    """TAIFEX download endpoints answer Big5 CSV, or an HTML page with an alert on a bad query."""
    import io
    r = requests.post(url, data=data, headers=UA, timeout=120)
    r.raise_for_status()
    text = r.content.decode("big5", errors="replace")
    if text.lstrip().startswith("<"):
        raise ValueError(f"TAIFEX refused the query {data}")
    df = pd.read_csv(io.StringIO(text), dtype=str, index_col=False)
    df.columns = [c.strip() for c in df.columns]
    return df.dropna(how="all")


def _month_chunks(start: date, end: date) -> list[tuple[date, date]]:
    """TAIFEX downloads accept at most about one month per query."""
    out, s = [], start
    while s <= end:
        e = min((pd.Timestamp(s) + pd.offsets.MonthEnd(0)).date(), end)
        out.append((s, e))
        s = e + timedelta(days=1)
    return out


def txo_day_stats(g: pd.DataFrame, day: date) -> dict:
    """One trading day of TXO: put/call ratios as TAIFEX computes them (volume of both sessions dated `day`, i.e. the
    night session that ended that morning plus the regular one; OI of contracts still live after `day`), and for the
    nearest monthly expiry the OI walls, max pain, a synthetic forward (put-call parity at the ATM strike) and an
    ATM implied-vol proxy, from the regular session."""
    num = lambda s: pd.to_numeric(s.astype(str).str.replace(",", "").str.strip(), errors="coerce")
    g = g.assign(k=num(g["履約價"]), vol=num(g["成交量"]).fillna(0), oi=num(g["未沖銷契約數"]).fillna(0),
                 settle=num(g["結算價"]), cp=g["買賣權"].str.strip(), exp=g["到期月份(週別)"].str.strip(),
                 exp_day=pd.to_datetime(g["契約到期日"].str.strip(), format="%Y%m%d", errors="coerce"))
    vol = g.groupby("cp").vol.sum()
    g = g[(g["交易時段"].str.strip() == "一般") & (g.exp_day > pd.Timestamp(day))]
    calls, puts = g[g.cp == "買權"], g[g.cp == "賣權"]
    out = {"call_vol": float(vol.get("買權", 0)), "put_vol": float(vol.get("賣權", 0)), "call_oi": calls.oi.sum(),
           "put_oi": puts.oi.sum()}
    out["pcr_vol"] = round(out["put_vol"] / out["call_vol"] * 100, 2) if out["call_vol"] else None
    out["pcr_oi"] = round(out["put_oi"] / out["call_oi"] * 100, 2) if out["call_oi"] else None
    monthly = g[g.exp.str.fullmatch(r"\d{6}")]
    if monthly.empty:
        return out
    near = monthly[monthly.exp_day == monthly.exp_day.min()]
    exp_day = near.exp_day.iloc[0]
    c = near[near.cp == "買權"].groupby("k").agg(oi=("oi", "sum"), settle=("settle", "first"))
    p = near[near.cp == "賣權"].groupby("k").agg(oi=("oi", "sum"), settle=("settle", "first"))
    out.update({"near_expiry": float(exp_day.strftime("%Y%m%d")), "near_dte": float((exp_day - pd.Timestamp(day)).days),
                "near_call_oi": c.oi.sum(), "near_put_oi": p.oi.sum()})
    if c.oi.sum() > 0:
        out["call_wall"] = float(c.oi.idxmax())
        out["call_wall_oi"] = float(c.oi.max())
    if p.oi.sum() > 0:
        out["put_wall"] = float(p.oi.idxmax())
        out["put_wall_oi"] = float(p.oi.max())
    ks = sorted(set(c.index) | set(p.index))
    if ks and c.oi.sum() + p.oi.sum() > 0:
        coi, poi = c.oi.reindex(ks, fill_value=0), p.oi.reindex(ks, fill_value=0)
        pain = {s: float(sum(coi[k] * max(0, s - k) + poi[k] * max(0, k - s) for k in ks)) for s in ks}
        out["max_pain"] = float(min(pain, key=pain.get))
    both = c[["settle"]].join(p[["settle"]], lsuffix="_c", rsuffix="_p", how="inner").dropna()
    both = both[(both.settle_c > 0) & (both.settle_p > 0)]
    if not both.empty:
        k_atm = (both.settle_c - both.settle_p).abs().idxmin()
        cs, ps = both.loc[k_atm, "settle_c"], both.loc[k_atm, "settle_p"]
        fwd = k_atm + cs - ps
        straddle = cs + ps
        dte = max(out["near_dte"], 1.0)
        out.update({"atm_strike": float(k_atm), "synthetic_fwd": round(float(fwd), 1), "atm_straddle": float(straddle),
                    "implied_move_pct": round(float(straddle / fwd * 100), 2),
                    # straddle ≈ 0.8·σ·F·√T  →  σ ≈ straddle / (0.7979·F·√T)
                    "iv_atm_pct": round(float(straddle / (0.7979 * fwd * (dte / 365) ** 0.5) * 100), 2)})
    return out


def txo(mdb: MarketDB, days: int = 2) -> int:
    """臺指選擇權 (TXO): per-day stats from the TAIFEX daily options report (dataset 'txo', symbol TXO) and
    the three institutions' call/put positions (dataset 'txo_inst', symbol TXO; OI nets in contracts and NT$)."""
    end, start = date.today(), date.today() - timedelta(days=int(days * 1.5) + 3)
    stats, inst = [], []
    for s, e in _month_chunks(start, end):
        q = {"queryStartDate": s.strftime("%Y/%m/%d"), "queryEndDate": e.strftime("%Y/%m/%d")}
        try:
            df = _taifex_csv(TAIFEX_OPT_DL, {"down_type": "1", "commodity_id": "TXO", "commodity_id2": "", **q})
            df = df[df["契約"].str.strip() == "TXO"]
            for d, g in df.groupby(df["交易日期"].str.strip()):
                day = pd.Timestamp(d).date()
                stats.append({"symbol": "TXO", "date": day, "avail_at": pd.Timestamp(day) + OPT_AVAIL,
                              **txo_day_stats(g, day)})
        except Exception as ex:
            log.warning("txo %s..%s: %s", s, e, ex)
        time.sleep(2)
        try:
            df = _taifex_csv(TAIFEX_OPT_INST_DL, {"commodityId": "TXO", **q})
            who = {"外資及陸資": "foreign", "自營商": "dealer", "投信": "trust"}
            num = lambda x: _num(x) if x is not None else None
            for d, g in df.groupby(df["日期"].str.strip()):
                day = pd.Timestamp(d).date()
                row = {"symbol": "TXO", "date": day, "avail_at": pd.Timestamp(day) + OPT_AVAIL}
                for _, r in g.iterrows():
                    w, cp = who.get(str(r["身份別"]).strip()), str(r["買賣權別"]).strip().lower()
                    if not w or cp not in ("call", "put"):
                        continue
                    row[f"{w}_{cp}_oi_net"] = num(r["未平倉口數買賣淨額"])
                    amt = num(r["未平倉契約金額買賣淨額(千元)"])
                    row[f"{w}_{cp}_oi_net_amt"] = amt * 1000 if amt is not None else None
                    row[f"{w}_{cp}_trade_net"] = num(r["交易口數買賣淨額"])
                inst.append(row)
        except Exception as ex:
            log.warning("txo inst %s..%s: %s", s, e, ex)
        time.sleep(2)
    n = mdb.upsert_series(_series(stats, "txo", "taifex")) + mdb.upsert_series(_series(inst, "txo_inst", "taifex"))
    mdb.log_fetch("taifex", f"{TAIFEX_OPT_DL} + {TAIFEX_OPT_INST_DL}", n, f"TXO stats + institutional OI {days} days")
    return n


def active_etfs() -> list[dict]:
    """The organiser's active-ETF list (docs/md/玉山挑戰賽_主動型ETF列表_v1.md)."""
    import re
    from .config import ROOT
    text = (ROOT / "docs" / "md" / "玉山挑戰賽_主動型ETF列表_v1.md").read_text()
    return [{"code": c, "name": n.strip()} for c, n in re.findall(r"\|`(\d{5}A)`\|`([^`]+)`\|", text)]


def etf_holdings(mdb: MarketDB) -> int:
    """Full holdings of every active ETF from MoneyDJ (vendor; compiled from the issuers' daily disclosures).
    Only the current day is published, so there is no history; avail_at is the fetch time."""
    import html as _html
    import re
    total, now = 0, datetime.now(TPE).replace(tzinfo=None, microsecond=0)
    for e in active_etfs():
        for suffix in (".TW", ".TWO"):
            try:
                r = requests.get(MONEYDJ_HOLDINGS, params={"etfid": e["code"] + suffix}, headers=UA, timeout=30)
                r.encoding = "utf-8"
                text = re.sub(r"\s+", " ", _html.unescape(re.sub(r"<[^>]+>", " ", r.text)))
            except Exception as ex:
                log.warning("etf %s: %s", e["code"], ex)
                continue
            m = re.search(r"全部持股 資料日期：(\d{4}/\d{2}/\d{2})", text)
            if m:
                break
        else:
            log.warning("etf %s: no holdings table", e["code"])
            continue
        day = pd.Timestamp(m.group(1)).date()
        body = text[m.end():]
        rows = [{"etf": e["code"], "date": day, "code": code, "name": name.strip(), "weight": float(w) / 100,
                 "shares": _num(sh), "avail_at": now, "source": "moneydj"}
                for name, code, w, sh in re.findall(r"(\S+?)\(([0-9A-Z]+)\.(?:TW|TWO)\) ([\d.]+) ([\d,]+)", body)]
        if not rows:
            log.warning("etf %s: holdings table empty (foreign-stock ETF?)", e["code"])
        total += mdb.upsert_etf_holdings(pd.DataFrame(rows))
        time.sleep(1)
    mdb.log_fetch("moneydj", MONEYDJ_HOLDINGS, total, "active ETF full holdings")
    return total


TWSE_DOC = "https://doc.twse.com.tw/server-java/t57sb01"


def _annual_report_section(pdf_path) -> tuple[str, int, int] | None:
    """The business section of a TW annual report (營運概況: 業務內容 … through 從業員工): (text, first, last page).
    Table-of-contents pages (dotted leaders) are skipped."""
    import re
    import pymupdf
    with pymupdf.open(pdf_path) as doc:
        pages = [p.get_text() for p in doc]
    body = lambda t: not re.search(r"[.．…]{8,}", t)
    start = next((i for i, t in enumerate(pages) if body(t) and "業務內容" in t
                  and re.search(r"業務範圍|營業範圍|所營業務|經營業務", t)), None)
    if start is None:
        start = next((i for i, t in enumerate(pages) if body(t) and "營運概況" in t and "業務" in t), None)
    if start is None:
        return None
    end = next((i for i in range(start + 1, len(pages)) if body(pages[i]) and "從業員工" in pages[i]), start + 8)
    end = min(end, start + 12, len(pages) - 1)
    return "\n".join(pages[start:end + 1])[:40000], start + 1, end + 1


def annual_reports(codes: list[str] | None = None, years: tuple[str, ...] = ("115", "114")) -> dict:
    """Latest 股東會年報 per company from the TWSE document server (MOPS filings), business section only, into
    the document store as kind='filing' (authority mops). The PDF itself is not kept."""
    import re
    import tempfile
    from .data import docs
    names = {u["code"]: u["name"] for u in universe()}
    codes = codes or list(names)
    have = {d["tickers"] for d in docs.search(None, None, "filing", None, 1000)}
    stats = {"stored": 0, "skipped": 0, "missing": []}
    for code in codes:
        if json.dumps([code]) in have:
            stats["skipped"] += 1
            continue
        found = None
        for y in years:
            try:
                r = requests.post(TWSE_DOC, data={"step": "1", "colorchose": "1", "TYPEK": "", "co_id": code,
                                                  "year": y, "mtype": "F", "dtype": "F04"}, headers=UA, timeout=30)
                r.encoding = "big5"
                files = re.findall(r'readfile2\("F","\w+","([^"]+\.pdf)"\)', r.text)
                up = re.findall(r"(\d{3}/\d{2}/\d{2}) \d{2}:\d{2}:\d{2}", r.text)
            except requests.RequestException as e:
                log.warning("annual report %s %s: %s", code, y, e)
                files = []
            time.sleep(2)
            if files:
                found = (y, files[0], up[0] if up else None)
                break
        if not found:
            stats["missing"].append(code)
            continue
        y, fname, uploaded = found
        try:
            r = requests.post(TWSE_DOC, data={"step": "9", "kind": "F", "co_id": code, "filename": fname},
                              headers=UA, timeout=60)
            r.encoding = "big5"
            link = re.search(r"(/pdf/[^'\" >]+\.pdf)", r.text).group(1)
            time.sleep(2)
            pdf = requests.get("https://doc.twse.com.tw" + link, headers=UA, timeout=180)
            pdf.raise_for_status()
            with tempfile.NamedTemporaryFile(suffix=".pdf") as tmp:
                tmp.write(pdf.content)
                tmp.flush()
                sec = _annual_report_section(tmp.name)
        except Exception as e:
            log.warning("annual report %s %s: %s", code, fname, e)
            stats["missing"].append(code)
            continue
        if not sec:
            log.warning("annual report %s: business section not found", code)
            stats["missing"].append(code)
            continue
        text, p0, p1 = sec
        published = (f"{int(uploaded[:3]) + 1911}-{uploaded[4:6]}-{uploaded[7:9]}T00:00:00+08:00" if uploaded
                     else f"{int(y) + 1911}-06-30T00:00:00+08:00")
        docs.add_doc("filing", f"{code} {names.get(code, '')} 股東會年報（{int(y) - 1 + 1911} 年度）營運概況 p{p0}-{p1}",
                     text, "MOPS 公開資訊觀測站", "mops", f"{TWSE_DOC}?step=1&co_id={code}&year={y}&mtype=F&dtype=F04",
                     published, [code], fields={"file": fname, "pages": [p0, p1], "report_year": int(y) - 1 + 1911,
                                                "restricted": False})
        stats["stored"] += 1
        log.info("annual report %s: %s p%d-%d, %d chars", code, fname, p0, p1, len(text))
        time.sleep(2)
    return stats


MOPS_PROFILE = "https://mops.twse.com.tw/mops/api/t05st03"


def company_profiles(codes: list[str]) -> int:
    """MOPS 公司基本資料 (主要經營業務, 產業類別) as kind='filing' docs, for companies without an annual report yet
    (e.g. newly listed). Thinner than an annual report, but official."""
    from .data import docs
    names = {u["code"]: u["name"] for u in universe()}
    n = 0
    for code in codes:
        try:
            r = requests.post(MOPS_PROFILE, json={"companyId": code}, headers={**UA, "Content-Type": "application/json"},
                              timeout=30).json()["result"]
        except Exception as e:
            log.warning("mops profile %s: %s", code, e)
            continue
        val = lambda k: (r.get(k) or {}).get("value") or ""
        text = (f"公司名稱：{val('companyName')}\n產業類別：{val('industryCategory')}\n主要經營業務：{val('mainBusiness')}\n"
                f"上市（櫃）日期：{val('listingDate') or val('OTCDate')}\n網址：{val('internetAddress')}")
        if docs.add_doc("filing", f"{code} {names.get(code, '')} 公司基本資料（MOPS t05st03）", text, "MOPS 公開資訊觀測站",
                        "mops", f"https://mops.twse.com.tw/mops/#/web/t05st03?companyId={code}", iso(), [code],
                        fields={"kind": "company_profile", "restricted": False}):
            n += 1
        time.sleep(1)
    return n


def p0_backfill(mdb: MarketDB | None = None):
    mdb = mdb or db()
    start1y = (date.today() - timedelta(days=380)).isoformat()
    log.info("inst flows: %s", inst_flows(mdb, 45))
    log.info("valuation history: %s", finmind_dataset(mdb, "TaiwanStockPER", start1y, _per_row))
    log.info("valuation latest: %s", valuation_latest(mdb))
    log.info("revenue history: %s", finmind_dataset(mdb, "TaiwanStockMonthRevenue",
                                                    (date.today() - timedelta(days=800)).isoformat(), _revenue_row))
    log.info("revenue latest: %s", revenue_latest(mdb))
    log.info("TX futures: %s", taifex_tx(mdb, 25))
    log.info("ETF holdings: %s", etf_holdings(mdb))
    sentiment_backfill(mdb)


def sentiment_backfill(mdb: MarketDB | None = None, days: int = 60):
    """融資融券 and TXO history, for trends and percentiles (about `days` trading days)."""
    mdb = mdb or db()
    log.info("margin: %s", margin(mdb, days))
    log.info("TXO: %s", txo(mdb, days))


def gauges_backfill(mdb: MarketDB | None = None, days: int = 130):
    """History for the fund site's market gauges (TMF retail ratio, margin maintenance)."""
    mdb = mdb or db()
    log.info("TMF retail: %s", tmf_retail(mdb, days))
    log.info("margin maint: %s", margin_maint(mdb, days))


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
    try:    # the TWSE endpoint sometimes answers with an HTML page: the other sources still matter
        log.info("official rows: %s", official_latest(mdb))
    except Exception as e:
        log.warning("official closes failed: %s", e)
    log.info("index rows: %s", finmind_daily(mdb, TW_INDICES, start))
    # fills any session the official endpoint no longer serves (it only has the latest one); never overwrites it
    log.info("stock gap-fill rows: %s", finmind_daily(mdb, {u["code"]: u["code"] for u in universe()}, start))
    log.info("US daily rows: %s", yf_us_daily(mdb, "1mo"))
    log.info("TW 60m rows: %s", tw_60m(mdb, 5))
    log.info("splits: %s", yf_splits(mdb))
    for name, fn in (("inst", lambda: inst_flows(mdb, 3)), ("valuation", lambda: valuation_latest(mdb)),
                     ("revenue", lambda: revenue_latest(mdb)), ("TX", lambda: taifex_tx(mdb, 2)),
                     ("TX night live", lambda: tx_night_live(mdb)),
                     ("TXO", lambda: txo(mdb, 3)), ("margin", lambda: margin(mdb, 3)),
                     ("TMF retail", lambda: tmf_retail(mdb, 5)), ("margin maint", lambda: margin_maint(mdb, 2)),
                     ("ETF holdings", lambda: etf_holdings(mdb))):
        try:
            log.info("%s rows: %s", name, fn())
        except Exception as e:   # one source failing must not stop the others
            log.warning("%s failed: %s", name, e)


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser()
    p.add_argument("cmd", choices=["backfill", "daily", "p0-backfill", "sentiment-backfill", "gauges-backfill", "annual-reports",
                                    "status"])
    a = p.parse_args()
    if a.cmd == "backfill":
        backfill()
    elif a.cmd == "daily":
        daily()
    elif a.cmd == "p0-backfill":
        p0_backfill()
    elif a.cmd == "sentiment-backfill":
        sentiment_backfill()
    elif a.cmd == "gauges-backfill":
        gauges_backfill()
    elif a.cmd == "annual-reports":
        print(annual_reports())
        return
    print(db().coverage().to_string())


if __name__ == "__main__":
    main()
