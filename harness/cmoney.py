"""CMoney institutional estimates (monthly revenue, EPS), uploaded by a human, and the revision signal built on them.

CMoney's Excel add-in has no cell formulas: a table is opened in the CMoney system (樣本 = our 150 codes, 單項 query
over a date range) and 轉存'd to Excel. `build_template` gives the steps (sheet 說明) and the 150 codes. Raw exports
(cmoney_raw_*) are kept for a converter written once their layout is known; a long table is imported directly:
    預估日期 | 代號 | 項目 | 期間 | 預估值 | 單位 | 機構 | 家數
e.g. 2026-10-15 | 2330 | EPS | 2026 | 65.2 | 元 | 共識 | 28     or     2026-10-15 | 2383 | 月營收 | 2026-11 | 230 | 億元 | 元大 |
Stored as dataset 'estimates' (source cmoney): date = 預估日期, field = '<metric>:<period>:<broker>', revenue in NT$.
Agents see it only when config licensing.cmoney_to_llm is true (sdk.series filters vendor rows otherwise).

`revisions()` turns the history into: consensus now vs 1/3/6/12 months ago, consecutive months of upward revision,
and monthly-revenue surprises (actual MOPS revenue vs the last estimate before it).
"""
from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

import pandas as pd

from .config import ROOT, TPE, universe

METRICS = {"eps": "eps", "年度eps": "eps", "全年eps": "eps", "季eps": "eps_q", "月營收": "rev_m", "營收(月)": "rev_m",
           "年營收": "rev_y", "全年營收": "rev_y", "季營收": "rev_q"}
UNITS = {"元": 1, "千元": 1e3, "仟元": 1e3, "百萬": 1e6, "百萬元": 1e6, "億": 1e8, "億元": 1e8, "": 1}
CONSENSUS = {"共識", "平均", "法人平均", "consensus", "mean", "市場共識"}
HEAD = ["預估日期", "代號", "項目", "期間", "預估值", "單位", "機構", "家數"]


GUIDE = [
    "CMoney 法人預估：Excel 增益集操作步驟",
    "",
    "目標：150 檔公司的「法人預估 EPS」與「法人預估營收（月）」，過去至少一年、每天（或每次更新）的歷史值，",
    "讓 Agent 看出預估是否持續上修。CMoney 的增益集不是用公式抓資料，而是從 CMoney 系統把資料表「轉存」到 Excel。",
    "",
    "【一次性設定：把 150 檔設成樣本】",
    "1. 打開 CMoney 法人投資決策支援系統（理財寶法人系統）。",
    "2. 點上方「樣本」→「查詢」，把「150檔」工作表 A1 那一格的內容整段複製貼上（代號以空白分隔）。",
    "3. 點「自選多項標」→「存進使用者分類」，取名「AI_ETF_150」。之後在「個股特殊分類 > 使用者」可直接選。",
    "   （樣本會沿用到之後開的每張表；要取消時點「樣本」旁的 ▼ 選「全部」。）",
    "",
    "【找出預估資料表】",
    "4. 點上方「搜尋」→ 選「Search Column Name（搜尋欄位名稱）」，依序輸入：預估EPS、預估營收、法人預估、投顧預估。",
    "   會列出含有這些欄位的資料表。選中資料表後按 F1 可看欄位說明。",
    "   請記下找到的資料表名稱與欄位名稱（截圖傳到 Discord 最好），我會依此調整匯入程式。",
    "",
    "【拉一年歷史】",
    "5. 在找到的資料表上用「單項」：選一個欄位（例如「預估EPS」），時間範圍輸入 YYYYMMDD-YYYYMMDD，",
    "   例如 20251001-20261021，樣本選「AI_ETF_150」。這會得到 150 檔 × 每日的表。",
    "   （「多股」只能查單一時間點，不適合；「個股」一次只能一檔。）",
    "6. 每個欄位各做一次：今年度預估EPS、明年度預估EPS（若有）、預估月營收（若有）、預估機構家數（若有）。",
    "",
    "【匯出與上傳】",
    "7. 每張表按「轉存」→ 問「匯出至 Excel 上時，建立自訂報表嗎？」：",
    "   - 想以後一鍵更新：選「是」（動態，之後用增益集的綠色箭頭更新）；只要這一次：選「否」（靜態）。",
    "8. 存檔，檔名用 cmoney_raw_ 開頭，例如 cmoney_raw_預估EPS_2026-10-22.xlsx（一個欄位一個檔也可以）。",
    "9. 在 Discord 輸入 !upload 並附上檔案。第一次我會依實際格式寫轉換程式，之後就能自動匯入。",
    "",
    "【之後每週更新】若步驟 7 選了「是」，在 Excel 按增益集的更新（綠色箭頭），存檔後同樣用 !upload 上傳即可。",
    "",
    "提醒：CMoney 授權條款確認前，系統只存不用（Agent 看不到）。",
    "（如果你已經自己整理成一列一筆，也可以填「estimates」工作表，檔名用 cmoney_ 開頭上傳，會直接匯入。）",
]


def build_template(out: Path | None = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font
    out = out or ROOT / "out" / "cmoney" / f"cmoney_template_{datetime.now(TPE):%Y-%m-%d}.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "說明"
    for i, line in enumerate(GUIDE, 1):
        ws.cell(i, 1, line).font = Font(bold=i == 1 or line.startswith("【"), size=13 if i == 1 else 11)
    ws.column_dimensions["A"].width = 120
    codes = wb.create_sheet("150檔")
    codes["A1"] = " ".join(u["code"] for u in universe())
    codes["A1"].alignment = Alignment(wrap_text=True, vertical="top")
    codes.column_dimensions["A"].width = 120
    codes.row_dimensions[1].height = 160
    codes["A3"], codes["B3"] = "代號", "名稱"
    for i, u in enumerate(universe(), 4):
        codes.cell(i, 1, u["code"])
        codes.cell(i, 2, u["name"])
    sh = wb.create_sheet("estimates")
    for j, h in enumerate(HEAD, 1):
        sh.cell(1, j, h).font = Font(bold=True)
    for i, row in enumerate([["2026-10-15", "2330", "EPS", "2026", 65.2, "元", "共識", 28],
                             ["2026-10-15", "2383", "月營收", "2026-11", 230, "億元", "元大", None]], 2):
        for j, v in enumerate(row, 1):
            sh.cell(i, j, v)
    sh.cell(2, 10, "← 範例列，上傳前請刪除（此表為選用：已自行整理成一列一筆時才用）")
    wb.save(out)
    return out


def _period(metric: str, p) -> str | None:
    s = str(p).strip().replace("/", "-").upper()
    if metric in ("eps", "rev_y"):
        return s[:4] if s[:4].isdigit() else None
    if metric in ("eps_q", "rev_q"):
        return s if len(s) == 6 and s[4] == "Q" else None
    try:
        return pd.Timestamp(s if len(s) > 7 else s + "-01").strftime("%Y-%m")
    except ValueError:
        return None


def import_file(path: Path, uploaded_at: datetime | None = None) -> dict:
    from .marketdb import MarketDB, _naive_tpe
    now = _naive_tpe(uploaded_at)
    path = Path(path)
    df = (pd.read_csv(path, dtype=str) if path.suffix.lower() == ".csv"
          else pd.read_excel(path, sheet_name="estimates", dtype=str))
    missing = [h for h in HEAD[:5] if h not in df.columns]
    if missing:
        raise ValueError(f"columns missing: {missing} (expected {HEAD})")
    codes = {u["code"] for u in universe()}
    rows, problems = [], []
    for i, r in df.iterrows():
        metric = METRICS.get(str(r["項目"]).strip().lower().replace(" ", ""))
        code = str(r["代號"]).strip()[:4]
        try:
            day = pd.Timestamp(str(r["預估日期"]).strip()[:10])
            value = float(str(r["預估值"]).replace(",", ""))
        except (ValueError, TypeError):
            problems.append(f"row {i + 2}: bad date or value")
            continue
        period = _period(metric, r["期間"]) if metric else None
        if not metric or not period or code not in codes:
            problems.append(f"row {i + 2}: item {r['項目']!r} / period {r['期間']!r} / code {code!r} not understood")
            continue
        unit = UNITS.get(str(r.get("單位") or "").strip(), None)
        if unit is None:
            problems.append(f"row {i + 2}: unit {r.get('單位')!r} not understood")
            continue
        if metric.startswith("rev"):
            value *= unit
        broker = str(r.get("機構") or "consensus").strip()
        broker = "consensus" if broker in CONSENSUS or broker.lower() in CONSENSUS else broker.replace(":", "_")
        avail = min(day + pd.Timedelta(hours=23, minutes=59), pd.Timestamp(now))
        rows.append({"dataset": "estimates", "symbol": code, "date": day.date(), "field": f"{metric}:{period}:{broker}",
                     "value": value, "avail_at": avail, "source": "cmoney"})
        n = r.get("家數")
        if broker == "consensus" and n not in (None, "") and pd.notna(n):
            try:
                rows.append({**rows[-1], "field": f"{metric}:{period}:n_brokers", "value": float(n)})
            except ValueError:
                pass
    mdb = MarketDB()
    try:
        n = mdb.upsert_series(pd.DataFrame(rows))
        mdb.log_fetch("cmoney", f"upload:{path.name}", n, "institutional estimates")
    finally:
        mdb.conn.close()
    dates = sorted({r["date"] for r in rows})
    return {"rows_written": n, "stocks": len({r["symbol"] for r in rows}), "first": str(dates[0]) if dates else None,
            "last": str(dates[-1]) if dates else None, "problems": problems[:20], "n_problems": len(problems)}


# --- the revision signal -----------------------------------------------------------------------------------
def _consensus(g: pd.DataFrame, metric: str, period: str) -> pd.Series:
    """Daily consensus for one target: an explicit 'consensus' row when present, else the mean of each broker's
    latest estimate made within the previous 120 days."""
    sel = g[g.field.str.startswith(f"{metric}:{period}:") & ~g.field.str.endswith(":n_brokers")]
    if sel.empty:
        return pd.Series(dtype=float)
    sel = sel.assign(broker=sel.field.str.split(":").str[2], date=pd.to_datetime(sel.date))
    if (sel.broker == "consensus").any():
        return sel[sel.broker == "consensus"].set_index("date").value.sort_index()
    days = pd.date_range(sel.date.min(), sel.date.max(), freq="D")
    wide = sel.pivot_table(index="date", columns="broker", values="value", aggfunc="last").reindex(days)
    return wide.ffill(limit=120).mean(axis=1).dropna()


def _at(s: pd.Series, when: pd.Timestamp) -> float | None:
    s = s[s.index <= when]
    return float(s.iloc[-1]) if not s.empty else None


def revisions(sdk, codes: list[str]) -> pd.DataFrame:
    est = sdk.series("estimates", codes)
    if est.empty:
        return pd.DataFrame({"code": codes})
    now = sdk.as_of.normalize()
    rev = sdk.series("revenue", codes, ["revenue"])
    out = []
    for c in codes:
        g = est[est.symbol == c]
        row = {"code": c}
        if g.empty:
            out.append(row)
            continue
        for fy in (now.year, now.year + 1):
            s = _consensus(g, "eps", str(fy))
            if s.empty:
                continue
            cur = _at(s, now)
            row[f"eps_{fy}"] = cur
            for label, days in (("1m", 30), ("3m", 91), ("6m", 182), ("12m", 365)):
                past = _at(s, now - pd.Timedelta(days=days))
                if cur is not None and past:
                    row[f"eps_{fy}_chg_{label}_pct"] = round((cur / past - 1) * 100, 2)
            # consecutive month-ends with a higher consensus than the month before, counting back from now
            ends = [now] + list(pd.date_range(end=now, periods=13, freq="ME")[::-1])
            vals = [_at(s, e) for e in ends]
            streak, sign = 0, None
            for a, b in zip(vals, vals[1:]):
                if a is None or b is None or a == b:
                    break
                d = 1 if a > b else -1
                if sign is None:
                    sign = d
                if d != sign:
                    break
                streak += 1
            row[f"eps_{fy}_revision_streak_months"] = streak * (sign or 0)
        # monthly revenue: the next unreported month's estimate and how it moved; past surprises vs MOPS actuals
        rv = rev[rev.symbol == c].assign(date=lambda x: pd.to_datetime(x.date)).set_index("date").value.sort_index()
        last_actual = rv.index.max() if not rv.empty else None
        if last_actual is not None:
            nxt = (last_actual + pd.offsets.MonthBegin(1)).strftime("%Y-%m")
            s = _consensus(g, "rev_m", nxt)
            if not s.empty:
                row["rev_next_month"] = nxt
                row["rev_next_est_e8"] = round(_at(s, now) / 1e8, 2) if _at(s, now) else None
                past = _at(s, now - pd.Timedelta(days=30))
                if past and _at(s, now):
                    row["rev_next_est_chg_1m_pct"] = round((_at(s, now) / past - 1) * 100, 2)
            surprises = []
            for m in rv.index[-6:]:
                s = _consensus(g, "rev_m", m.strftime("%Y-%m"))
                before = _at(s, m + pd.offsets.MonthBegin(1) + pd.Timedelta(days=9)) if not s.empty else None
                if before:
                    surprises.append(round((rv[m] / before - 1) * 100, 1))
            if surprises:
                row["rev_surprise_last6_pct"] = surprises
                row["rev_beats_last6"] = sum(x > 0 for x in surprises)
        row["est_last_date"] = str(pd.to_datetime(g.date).max().date())
        out.append(row)
    return pd.DataFrame(out)


# --- raw add-in export (「月機構預估盈餘與EPS」, one month per file) -------------------------------------------
# Header cells look like '202610機構估稅後EPS(元)'. The 年 estimates are for the calendar year of that month, 明年 for
# the next one. Each becomes a consensus row in the same long format import_file writes.
ADDIN_FIELDS = {  # column name without the YYYYMM prefix → (metric, year offset, unit)
    "機構估稅後EPS(元)": ("eps", 0, 1), "明年機構估稅後EPS": ("eps", 1, 1),
    "機構估年合併營收(百萬)": ("rev_y", 0, 1e6), "明年度預估合併營收(百萬)": ("rev_y", 1, 1e6),
    "機構估年營收(百萬)": ("rev_y_parent", 0, 1e6), "明年機構估營收(百萬)": ("rev_y_parent", 1, 1e6),
    "機構估年稅後純益(百萬)": ("ni_y", 0, 1e6), "明年機構估稅後純益(百萬)": ("ni_y", 1, 1e6),
    "最樂觀估稅後EPS(元)": ("eps_high", 0, 1), "最悲觀估稅後EPS(元)": ("eps_low", 0, 1),
    "稅後純益預估比上月調升降(%)": ("ni_chg_1m_pct", 0, 1),
    "公司估稅後EPS(元)": ("eps_company", 0, 1),
}
BROKER_COUNTS = {"預測機構數": 0, "明年預測機構數": 1}


def is_addin_export(path: Path) -> bool:
    """A raw add-in export: its first cell says 格式：… and a header row starts with 股票代號."""
    path = Path(path)
    if path.suffix.lower() not in (".xlsx", ".xlsm"):
        return False
    import openpyxl
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    rows = [list(r) for _, r in zip(range(12), wb.worksheets[0].iter_rows(values_only=True))]
    return any(r and r[0] == "股票代號" for r in rows) and any("月機構預估" in str(c) for r in rows for c in r)


def import_addin_export(path: Path, uploaded_at: datetime | None = None) -> dict:
    import openpyxl
    from .marketdb import MarketDB, _naive_tpe
    now = pd.Timestamp(_naive_tpe(uploaded_at))
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    rows = [list(r) for r in wb.worksheets[0].iter_rows(values_only=True)]
    h = next(i for i, r in enumerate(rows) if r and r[0] == "股票代號")
    header = [str(c or "") for c in rows[h]]
    months = {m.group(1) for c in header if (m := re.match(r"^(\d{6})", c))}
    if len(months) != 1:
        raise ValueError(f"expected one month in the headers, found {sorted(months)}")
    ym = months.pop()
    year = int(ym[:4])
    month_end = pd.Timestamp(f"{ym[:4]}-{ym[4:]}-01") + pd.offsets.MonthEnd(0)
    cols = {i: c[6:] for i, c in enumerate(header) if c[:6] == ym}
    upd = next((i for i, c in cols.items() if c == "更新日"), None)
    codes = {u["code"] for u in universe()}
    out, problems, unknown = [], [], sorted(set(cols.values()) - set(ADDIN_FIELDS) - set(BROKER_COUNTS) - {"更新日"})
    for r in rows[h + 1:]:
        code = str(r[0] or "").strip()[:4]
        if not code:
            continue
        if code not in codes:
            problems.append(f"{code}: not in the 150-stock list")
            continue
        day = month_end
        if upd is not None and r[upd]:
            try:
                day = pd.Timestamp(str(r[upd])[:10].replace("/", "-")) if not isinstance(r[upd], datetime) \
                    else pd.Timestamp(r[upd])
            except ValueError:
                pass
        day = min(day, now).normalize()
        avail = min(day + pd.Timedelta(hours=23, minutes=59), now)
        for i, name in cols.items():
            v = r[i] if i < len(r) else None
            if v is None or not isinstance(v, (int, float)):
                continue
            if name in ADDIN_FIELDS:
                metric, off, unit = ADDIN_FIELDS[name]
                out.append({"dataset": "estimates", "symbol": code, "date": day.date(),
                            "field": f"{metric}:{year + off}:consensus", "value": float(v) * unit,
                            "avail_at": avail, "source": "cmoney"})
            elif name in BROKER_COUNTS:
                out.append({"dataset": "estimates", "symbol": code, "date": day.date(),
                            "field": f"eps:{year + BROKER_COUNTS[name]}:n_brokers", "value": float(v),
                            "avail_at": avail, "source": "cmoney"})
    mdb = MarketDB()
    try:
        n = mdb.upsert_series(pd.DataFrame(out))
        mdb.log_fetch("cmoney", f"upload:{Path(path).name}", n, f"add-in export {ym}")
    finally:
        mdb.conn.close()
    dates = sorted({r["date"] for r in out})
    return {"rows_written": n, "stocks": len({r["symbol"] for r in out}), "month": ym,
            "first": str(dates[0]) if dates else None, "last": str(dates[-1]) if dates else None,
            "problems": problems[:20], "n_problems": len(problems), "unmapped_columns": unknown}
