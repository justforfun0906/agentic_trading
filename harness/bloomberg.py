"""Bloomberg, for a human with a Terminal. (1) Prompts for Bloomberg's built-in AI agent (`agent_prompts`): every
agent data request is an English prompt the team pastes there, returning the answer with `!provide`.
(2) Excel: we build a workbook of BDP/BDH formulas, they open it in Excel with the Bloomberg add-in, let it
calculate, save, and upload it (Discord `!upload`); the importer reads the results Excel stores with each formula.
`import_workbook` stores the numbers as dataset 'consensus' / 'us_capex' (source bloomberg).

Bloomberg's terms usually forbid moving data into other systems, so agents only see these rows when
config `licensing.bloomberg_to_llm` is true (sdk.series filters them out otherwise).

Field names used: BEST_EPS, BEST_TARGET_PRICE, BEST_ANALYST_RATING, TOT_ANALYST_REC, TOT_BUY_REC, TOT_HOLD_REC,
TOT_SELL_REC, BEST_PE_RATIO, BEST_CAPEX, BEST_SALES, EXPECTED_REPORT_DT, override BEST_FPERIOD_OVERRIDE (1BF/2BF).
"""
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

import pandas as pd

from .config import ROOT, TPE, universe

US_TICKERS = ["NVDA", "AMD", "AVGO", "MU", "TSM", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "ORCL", "DELL", "SMCI",
              "ANET", "VRT", "ARM", "MRVL", "CSCO", "HPE", "INTC", "QCOM", "TSLA", "CRWV"]
SPLC_TICKERS = ["NVDA", "AMD", "AVGO", "AAPL", "MSFT", "GOOGL", "AMZN", "META", "DELL", "SMCI", "ANET", "MRVL"]

# (header, dataset field, formula template); {t} = ticker cell, {d4}/{d13} = date cells 4 and 13 weeks back
HIST = '=BDH({t},"{f}",{d},{d},"BEST_FPERIOD_OVERRIDE","1BF","Days","A","Fill","P","Dates","H")'
TW_COLUMNS = [
    ("名稱(檢查)", None, '=BDP({t},"NAME")'),
    ("EPS 預估 今年度", "eps_fy1", '=BDP({t},"BEST_EPS","BEST_FPERIOD_OVERRIDE","1BF")'),
    ("EPS 預估 明年度", "eps_fy2", '=BDP({t},"BEST_EPS","BEST_FPERIOD_OVERRIDE","2BF")'),
    ("EPS 今年度 4週前", "eps_fy1_4w", HIST.replace("{f}", "BEST_EPS").replace("{d}", "{d4}")),
    ("EPS 今年度 13週前", "eps_fy1_13w", HIST.replace("{f}", "BEST_EPS").replace("{d}", "{d13}")),
    ("目標價", "target_price", '=BDP({t},"BEST_TARGET_PRICE")'),
    ("目標價 4週前", "target_price_4w", HIST.replace("{f}", "BEST_TARGET_PRICE").replace("{d}", "{d4}")),
    ("評等(1賣-5買)", "rating", '=BDP({t},"BEST_ANALYST_RATING")'),
    ("分析師數", "n_analysts", '=BDP({t},"TOT_ANALYST_REC")'),
    ("買進數", "n_buy", '=BDP({t},"TOT_BUY_REC")'),
    ("持有數", "n_hold", '=BDP({t},"TOT_HOLD_REC")'),
    ("賣出數", "n_sell", '=BDP({t},"TOT_SELL_REC")'),
    ("預估本益比", "pe_fwd", '=BDP({t},"BEST_PE_RATIO")'),
    ("下次財報日", "next_report", '=BDP({t},"EXPECTED_REPORT_DT")'),
]
US_COLUMNS = [
    ("名稱(檢查)", None, '=BDP({t},"NAME")'),
    ("資本支出預估 今年度", "capex_fy1", '=BDP({t},"BEST_CAPEX","BEST_FPERIOD_OVERRIDE","1BF")'),
    ("資本支出預估 明年度", "capex_fy2", '=BDP({t},"BEST_CAPEX","BEST_FPERIOD_OVERRIDE","2BF")'),
    ("資本支出 今年度 4週前", "capex_fy1_4w", HIST.replace("{f}", "BEST_CAPEX").replace("{d}", "{d4}")),
    ("營收預估 今年度", "sales_fy1", '=BDP({t},"BEST_SALES","BEST_FPERIOD_OVERRIDE","1BF")'),
    ("營收預估 明年度", "sales_fy2", '=BDP({t},"BEST_SALES","BEST_FPERIOD_OVERRIDE","2BF")'),
    ("EPS 預估 今年度", "eps_fy1", '=BDP({t},"BEST_EPS","BEST_FPERIOD_OVERRIDE","1BF")'),
    ("EPS 今年度 4週前", "eps_fy1_4w", HIST.replace("{f}", "BEST_EPS").replace("{d}", "{d4}")),
    ("下次財報日", "next_report", '=BDP({t},"EXPECTED_REPORT_DT")'),
]

INSTRUCTIONS = [
    "Bloomberg 資料範本：使用步驟",
    "",
    "1. 在已登入 Bloomberg 終端機、並裝有 Bloomberg Excel 外掛的電腦上，用 Excel 打開本檔。",
    "   （Excel 上方有「Bloomberg」頁籤就代表外掛可用；若公式顯示 #NAME?，請先點 Bloomberg 頁籤 → Refresh / Reload。）",
    "2. 等待「TW」與「US」兩個工作表的數字跑完：儲存格不再出現 #N/A Requesting Data... 即可（150 檔約 1–3 分鐘）。",
    "   - 第一列 B 欄的日期 = 今天往前 4 週與 13 週，用來算預估值的「修正幅度」，不用改。",
    "   - 某些股票沒有分析師追蹤，出現 #N/A N/A 是正常的。",
    "   - 若「名稱(檢查)」欄整欄都是 #N/A Invalid Security，代表代號格式不對，請告訴我。",
    "3. （建議）把公式轉成數值：Bloomberg 頁籤 → Tools → Convert Formulas to Values（找不到可略過，直接存檔也能匯入）。",
    "4. 供應鏈（SPLC_ 開頭的工作表）：Excel 公式拿不到完整資料，請在終端機手動匯出：",
    "   a. 終端機輸入：NVDA US Equity SPLC <GO>（綠色 GO 鍵）。",
    "   b. 上方切到 Suppliers（供應商），國家篩選選 Taiwan（若有），把列表匯出到 Excel（右上 Actions / Export → Excel）。",
    "   c. 把匯出的表格整張複製，貼到本檔對應的 SPLC_NVDA 工作表 A1。其他美國公司同樣做法。",
    "   d. 時間不夠的話，至少做 NVDA、AAPL、AMD、AVGO、MSFT、GOOGL、AMZN、META。",
    "5. 另存新檔，檔名保持 bloomberg_ 開頭，例如 bloomberg_2026-10-22.xlsx。",
    "6. 在 Discord 用 !upload 指令附上這個檔案（不必加 public）。系統會自動匯入數字。",
    "",
    "提醒：Bloomberg 授權通常不允許把資料轉到其他系統。確認條款前，系統只存不用（Agent 看不到）。",
]


def build_template(out: Path | None = None) -> Path:
    from openpyxl import Workbook
    from openpyxl.styles import Font

    out = out or ROOT / "out" / "bloomberg" / f"bloomberg_template_{datetime.now(TPE):%Y-%m-%d}.xlsx"
    out.parent.mkdir(parents=True, exist_ok=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "說明"
    for i, line in enumerate(INSTRUCTIONS, 1):
        ws.cell(i, 1, line).font = Font(bold=i == 1, size=13 if i == 1 else 11)
    ws.column_dimensions["A"].width = 120

    def sheet(name: str, rows: list[tuple[str, str, str]], columns):
        sh = wb.create_sheet(name)
        sh["A1"], sh["B1"] = "4週前日期", '=TEXT(TODAY()-28,"yyyymmdd")'
        sh["C1"], sh["D1"] = "13週前日期", '=TEXT(TODAY()-91,"yyyymmdd")'
        head = ["代號", "名稱", "Bloomberg 代號"] + [c[0] for c in columns]
        for j, hname in enumerate(head, 1):
            sh.cell(2, j, hname).font = Font(bold=True)
        for i, (code, name, ticker) in enumerate(rows, 3):
            sh.cell(i, 1, code)
            sh.cell(i, 2, name)
            sh.cell(i, 3, ticker)
            for j, (_, _, f) in enumerate(columns, 4):
                sh.cell(i, j, f.format(t=f"$C{i}", d4="$B$1", d13="$D$1"))
        # hidden row 1000: dataset field names, so the importer never depends on the Chinese headers
        sh.cell(1000, 1, "#fields")
        for j, (_, field, _) in enumerate(columns, 4):
            sh.cell(1000, j, field or "")
        sh.row_dimensions[1000].hidden = True
        sh.freeze_panes = "D3"
        for col, w in (("A", 8), ("B", 14), ("C", 18)):
            sh.column_dimensions[col].width = w

    sheet("TW", [(u["code"], u["name"], f"{u['code']} TT Equity") for u in universe()], TW_COLUMNS)
    sheet("US", [(t, t, f"{t} US Equity") for t in US_TICKERS], US_COLUMNS)
    for t in SPLC_TICKERS:
        sh = wb.create_sheet(f"SPLC_{t}")
        sh["A1"] = f"請在終端機輸入 {t} US Equity SPLC <GO>，切到 Suppliers 後匯出到 Excel，把整張表貼到這裡（覆蓋本列）。"
    wb.save(out)
    return out


def _num(v):
    if v is None or isinstance(v, str) and (not v.strip() or v.startswith("#")):
        return None
    if isinstance(v, (datetime, pd.Timestamp)):
        return float(pd.Timestamp(v).strftime("%Y%m%d"))
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def import_workbook(path: Path, uploaded_at: datetime | None = None) -> dict:
    """Values-only workbook (formulas converted) → stock_daily rows. Returns counts and problems."""
    from openpyxl import load_workbook

    from .marketdb import MarketDB, _naive_tpe

    wb = load_workbook(path, data_only=True, read_only=True)
    now = _naive_tpe(uploaded_at)
    rows, report = [], {"sheets": {}, "problems": []}
    for sheet, dataset in (("TW", "consensus"), ("US", "us_capex")):
        if sheet not in wb.sheetnames:
            report["problems"].append(f"no sheet {sheet}")
            continue
        data = list(wb[sheet].iter_rows(values_only=True))
        fields = next((r for r in data if r and r[0] == "#fields"), None)
        if not fields:
            report["problems"].append(f"{sheet}: field row missing (was the template changed?)")
            continue
        n_pending, n_invalid, n_vals = 0, 0, 0
        for r in data[2:]:
            if not r or r[0] in (None, "#fields"):
                continue
            if isinstance(r[3], str) and "Invalid Security" in r[3]:
                n_invalid += 1
            for j, f in enumerate(fields):
                if j < 3 or not f:
                    continue
                v = r[j] if j < len(r) else None     # Excel stores each formula's last result; that is what we read
                if isinstance(v, str) and "Requesting" in v:
                    n_pending += 1
                    continue
                x = _num(v)
                if x is not None:
                    rows.append({"dataset": dataset, "symbol": str(r[0]), "date": now.date(), "field": f, "value": x,
                                 "avail_at": now, "source": "bloomberg"})
                    n_vals += 1
        report["sheets"][sheet] = n_vals
        if n_pending:
            report["problems"].append(f"{sheet}: {n_pending} cells were still 'Requesting Data' when saved; wait and save again")
        if n_invalid:
            report["problems"].append(f"{sheet}: {n_invalid} tickers are 'Invalid Security' (ticker format?)")
    splc = {}
    for name in wb.sheetnames:
        if name.startswith("SPLC_"):
            cells = [c for r in wb[name].iter_rows(values_only=True) for c in r if c is not None]
            splc[name[5:]] = len(cells)
    report["splc_cells"] = splc
    mdb = MarketDB()
    try:
        report["rows_written"] = mdb.upsert_series(pd.DataFrame(rows))
        mdb.log_fetch("bloomberg", f"upload:{Path(path).name}", report["rows_written"], "consensus/us_capex")
    finally:
        mdb.conn.close()
    return report


# --- prompts for Bloomberg's built-in AI agent ----------------------------------------------------------------
# Agents' data requests are written as English prompts. The team pastes them into Bloomberg's AI agent and returns
# the answer with `!provide <ids>`; nobody searches for documents by hand any more.
ESTIMATES = re.compile(r"EPS|consensus|estimate|target price|rating|recommendation", re.I)
NOT_ESTIMATES = re.compile(r"transcript|earnings call|conference call|guidance|customer|supplier|net interest margin|"
                           r"NIM|loan|insurance|store|competitor|peer", re.I)
ESTIMATE_TICKERS_PER_PROMPT = 12
OTHER_QUESTIONS_PER_PROMPT = 3

PREAMBLE = ("I run a long-only, Taiwan-listed equity fund. Please answer from Bloomberg data only. For every number, "
            "state the Bloomberg source (field, function or document) and its as-of date. Put numbers in tables. "
            "If Bloomberg has no data for an item, write \"n/a\"; do not estimate or fill gaps from memory.")
ESTIMATE_QUESTION = (
    "Analyst consensus and revisions for each of these securities: {tickers}.\n"
    "One row per security with: BEST_EPS for FY1 and FY2 (current, 4, 13 and 26 weeks ago); BEST_SALES FY1 and "
    "FY2 (current); BEST_TARGET_PRICE (current and 4 weeks ago); BEST_ANALYST_RATING; number of Buy / Hold / Sell "
    "recommendations; BEST_PE_RATIO; next EXPECTED_REPORT_DT. Below the table, list any broker rating or target-price "
    "change in the last 30 days (broker, date, old -> new).")


def bbg_ticker(code: str) -> str:
    return f"{code} TT Equity"


def _tickers(r: dict) -> list[str]:
    t = r.get("tickers")
    return json.loads(t) if isinstance(t, str) else list(t or [])


def _prompt(r: dict) -> str:
    return (r.get("prompt_en") or r.get("what") or "").strip()


def is_estimates(r: dict) -> bool:
    p = _prompt(r)
    return bool(ESTIMATES.search(p)) and not NOT_ESTIMATES.search(p) and bool(_tickers(r))


def agent_prompts(rows: list[dict], as_of: str | None = None) -> list[dict]:
    """Open requests → as few self-contained English prompts as possible: every consensus/estimate request becomes
    one standard table question per batch of tickers; the rest are grouped a few questions per prompt.
    Returns [{"ids": [...], "tickers": [...], "text": str}] in request order."""
    as_of = as_of or datetime.now(TPE).strftime("%Y-%m-%d")
    est = [r for r in rows if is_estimates(r)]
    other = [r for r in rows if r not in est]
    out = []
    by_ticker: dict[str, list[int]] = {}
    for r in est:
        for t in _tickers(r):
            by_ticker.setdefault(t, []).append(r["id"])
    codes = list(by_ticker)
    for i in range(0, len(codes), ESTIMATE_TICKERS_PER_PROMPT):
        batch = codes[i:i + ESTIMATE_TICKERS_PER_PROMPT]
        ids = sorted({x for t in batch for x in by_ticker[t]})
        q = ESTIMATE_QUESTION.format(tickers=", ".join(map(bbg_ticker, batch)))
        out.append({"ids": ids, "tickers": batch, "text": _compose(ids, [q], as_of)})
    seen: dict[str, dict] = {}
    for r in other:                      # identical prompts (same text) are asked once
        key = re.sub(r"\W+", " ", _prompt(r).lower()).strip()
        if key in seen:
            seen[key]["ids"].append(r["id"])
            seen[key]["tickers"] += [t for t in _tickers(r) if t not in seen[key]["tickers"]]
        else:
            seen[key] = {"ids": [r["id"]], "tickers": _tickers(r), "prompt": _prompt(r)}
    items = list(seen.values())
    for i in range(0, len(items), OTHER_QUESTIONS_PER_PROMPT):
        grp = items[i:i + OTHER_QUESTIONS_PER_PROMPT]
        qs = []
        for g in grp:
            q = g["prompt"]
            missing = [t for t in g["tickers"] if bbg_ticker(t) not in q]
            if missing:
                q += f"\n(Securities: {', '.join(map(bbg_ticker, missing))})"
            qs.append(q)
        ids = sorted(x for g in grp for x in g["ids"])
        out.append({"ids": ids, "tickers": [t for g in grp for t in g["tickers"]], "text": _compose(ids, qs, as_of)})
    return out


def _compose(ids: list[int], questions: list[str], as_of: str) -> str:
    head = f"[Request {', '.join(f'#{i}' for i in ids)} | as of {as_of}]"
    body = "\n\n".join(f"{k}. {q}" for k, q in enumerate(questions, 1)) if len(questions) > 1 else questions[0]
    return f"{head}\n{PREAMBLE}\n\n{body}\n\nStart your answer with the line \"{head}\"."
