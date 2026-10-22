"""Classify an uploaded document locally (no LLM: restricted text never leaves the machine).

Finds the document type (broker report, transcript, estimates sheet, other), the broker, the publication date,
the tickers it is about, the headline rating and target price, and estimate tables (EPS, revenue, margins by
period). Everything extracted here is a field, which agents may see even when the full text is restricted.
"""
from __future__ import annotations

import csv
import re
from collections import Counter
from datetime import date, timedelta
from pathlib import Path

from ..config import now_tpe, universe

TYPES = {"report": "券商報告", "transcript": "逐字稿", "estimates": "預估數字", "data": "其他資料"}

TYPE_HINTS = {  # note / filename words that decide the type outright
    "transcript": ["逐字稿", "transcript", "法說", "法人說明會", "conference call", "earnings call", "會議紀錄"],
    "estimates": ["預估", "estimate", "eps表", "consensus", "財測"],
    "report": ["報告", "report", "研報", "研究"],
}
TRANSCRIPT_WORDS = ["逐字稿", "Q&A", "問答", "提問", "Operator", "主持人", "transcript", "法說會", "Conference Call",
                    "分析師：", "Analyst:", "發言人"]
REPORT_WORDS = ["目標價", "投資評等", "Target price", "Price target", "Rating", "免責聲明", "Disclaimer", "分析師",
                "研究員", "買進", "中立", "Buy", "Neutral", "Overweight", "證券投資顧問", "Research"]

BROKERS = {
    "凱基": ["凱基", "KGI"], "元大": ["元大", "Yuanta"], "富邦": ["富邦", "Fubon"], "國泰": ["國泰證", "Cathay"],
    "永豐": ["永豐", "SinoPac"], "群益": ["群益", "Capital Securities"], "統一": ["統一證", "統一投顧", "President Sec"],
    "兆豐": ["兆豐"], "第一金": ["第一金"], "華南永昌": ["華南永昌"], "玉山": ["玉山證"], "中信": ["中信證", "中國信託"],
    "台新": ["台新"], "康和": ["康和"], "元富": ["元富", "MasterLink"], "日盛": ["日盛"], "宏遠": ["宏遠"],
    "Morgan Stanley": ["Morgan Stanley", "摩根士丹利", "大摩"], "Goldman Sachs": ["Goldman", "高盛"],
    "J.P. Morgan": ["J.P. Morgan", "JPMorgan", "摩根大通", "小摩"], "BofA": ["BofA", "Bank of America", "美銀"],
    "Citi": ["Citi", "花旗"], "UBS": ["UBS", "瑞銀"], "Macquarie": ["Macquarie", "麥格理"], "Nomura": ["Nomura", "野村"],
    "Daiwa": ["Daiwa", "大和"], "CLSA": ["CLSA", "里昂"], "HSBC": ["HSBC", "匯豐"], "Jefferies": ["Jefferies", "富瑞"],
    "Bernstein": ["Bernstein"], "Barclays": ["Barclays", "巴克萊"], "Deutsche Bank": ["Deutsche Bank", "德意志"],
    "Mizuho": ["Mizuho", "瑞穗"], "TrendForce": ["TrendForce", "集邦"], "CMoney": ["CMoney"],
}

BROKER_PARENT = {"永豐": "2890", "凱基": "2883", "元大": "2885", "富邦": "2881", "國泰": "2882", "兆豐": "2886",
                 "第一金": "2892", "華南永昌": "2880", "玉山": "2884", "中信": "2891", "台新": "2887", "元富": "2885"}

RATINGS = [  # (normalised, words); checked in this order, so "強力買進" wins over "買進"
    ("buy", ["強力買進", "買進", "買入", "Strong Buy", "Buy", "Accumulate", "Add"]),
    ("outperform", ["增加持股", "優於大盤", "加碼", "Outperform", "Overweight", "Trading Buy"]),
    ("neutral", ["中立", "持有", "區間操作", "Neutral", "Hold", "Equal-weight", "Equal Weight", "Market Perform",
                 "In-line"]),
    ("underperform", ["降低持股", "劣於大盤", "減碼", "Underperform", "Underweight", "Reduce"]),
    ("sell", ["賣出", "Sell"]),
]
RATING_KEYS = r"(?:投資評等|投資建議|評等|建議|Rating|Recommendation)"
TARGET_RE = re.compile(r"(?:目標價(?:格)?|目標價位|Target\s*price|Price\s*target|\bTP\b)[^\d\n]{0,20}?"
                       r"([\d,]{1,7}(?:\.\d+)?)", re.I)

ITEMS = [  # (field, pattern); margins before the incomes they contain
    ("gross_margin", r"毛利率|gross\s*margin"),
    ("op_margin", r"營益率|營業利益率|營業淨利率|operating\s*margin|ebit\s*margin"),
    ("net_margin", r"淨利率|net\s*margin"),
    ("eps", r"\beps\b|每股(?:稅後)?盈餘"),
    ("revenue", r"營收|營業收入|revenue|net\s*sales|\bsales\b"),
    ("gross_profit", r"毛利|gross\s*profit"),
    ("op_income", r"營業利益|營業淨利|operating\s*(?:income|profit)|\bebit\b"),
    ("net_income", r"稅後(?:淨)?利|淨利|net\s*(?:income|profit)"),
]
PERIOD_RE = re.compile(r"^(?:FY)?'?(?P<y>20\d\d|\d\d)(?:年)?\s*(?P<s>[EFAP]|Q[1-4]|H[12])?$"
                       r"|^(?P<q>[1-4])Q'?(?P<qy>\d\d|20\d\d)(?P<qs>[EFA])?$"
                       r"|^(?P<h>[12])H'?(?P<hy>\d\d|20\d\d)(?P<hs>[EFA])?$", re.I)
UNIT_RE = re.compile(r"(十億元|十億|千億|億元|億|百萬元|百萬|千元|仟元|元|NT\$|%|bn|mn)", re.I)
MAX_ESTIMATES = 600


def _names() -> dict[str, str]:
    """code → short name ('貿聯-KY' → '貿聯')."""
    return {u["code"]: re.sub(r"[-－]?KY\*?$|\*$", "", u["name"]) for u in universe()}


def tickers_in(text: str, limit: int = 12) -> list[str]:
    """Universe stocks the text is about, most mentioned first. A code counts on its own; a name counts when it
    has ≥ 2 characters (short names like '聯電' are fine, single characters are not)."""
    head = text[:3000]
    score = Counter()
    for code, name in _names().items():
        n = len(re.findall(rf"(?<!\d){code}(?!\d)", text))
        if len(name) >= 2:
            n += text.count(name)
        if n:
            score[code] = n + 3 * (code in head or name in head)   # what the front page is about counts more
    if not score:
        return []
    top = score.most_common()[0][1]
    return [c for c, n in score.most_common() if n >= max(2, top * 0.1)][:limit]


def _date(s: str) -> date | None:
    today = now_tpe().date()
    pats = [(r"(20\d\d)\s*[/\-.年]\s*(\d{1,2})\s*[/\-.月]\s*(\d{1,2})", 0),
            (r"(?<!\d)(1[01]\d)\s*[/.年]\s*(\d{1,2})\s*[/.月]\s*(\d{1,2})", 1911),
            (r"(?<!\d)(20\d\d)(\d\d)(\d\d)(?!\d)", 0)]
    found = []
    for pat, off in pats:
        for m in re.finditer(pat, s):
            try:
                d = date(int(m.group(1)) + off, int(m.group(2)), int(m.group(3)))
            except ValueError:
                continue
            if today - timedelta(days=3 * 365) <= d <= today + timedelta(days=1):
                found.append((m.start(), d))
    months = "Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec"
    for m in re.finditer(rf"(?:(\d{{1,2}})\s+({months})[a-z]*\.?,?\s+(20\d\d))|(?:({months})[a-z]*\.?\s+(\d{{1,2}}),?\s+(20\d\d))",
                         s, re.I):
        day, mon, yr = (m.group(1), m.group(2), m.group(3)) if m.group(1) else (m.group(5), m.group(4), m.group(6))
        try:
            d = date(int(yr), months.lower().split("|").index(mon[:3].lower()) + 1, int(day))
        except ValueError:
            continue
        if today - timedelta(days=3 * 365) <= d <= today + timedelta(days=1):
            found.append((m.start(), d))
    return min(found)[1] if found else None


def published(filename: str, text: str) -> str | None:
    d = _date(filename) or _date(text[:4000])
    return d.isoformat() if d else None


def broker(text: str, filename: str = "") -> str | None:
    s = filename + "\n" + text[:5000] + "\n" + text[-3000:]   # letterhead or disclaimer
    score = Counter({b: sum(s.count(a) for a in aliases) for b, aliases in BROKERS.items()})
    best = score.most_common(1)
    return best[0][0] if best and best[0][1] else None


def rating(text: str) -> str | None:
    head = text[:6000]
    for m in re.finditer(RATING_KEYS, head, re.I):
        window = head[m.end():m.end() + 40]
        hits = []
        for norm, words in RATINGS:
            for w in words:
                pat = re.escape(w) if not w.isascii() else rf"\b{re.escape(w)}\b"
                mm = re.search(pat, window, 0 if not w.isascii() else re.I)
                if mm:
                    hits.append((mm.start(), -len(w), norm))
        if hits:
            return min(hits)[2]
    return None


def target_price(text: str) -> float | None:
    for m in TARGET_RE.finditer(text[:8000]):
        v = float(m.group(1).replace(",", ""))
        if v >= 1:
            return v
    return None


def doc_type(filename: str, note: str, text: str, suffix: str) -> str:
    hint = (note + " " + filename).lower()
    for t in ("transcript", "estimates", "report"):
        if any(w.lower() in hint for w in TYPE_HINTS[t]):
            return t
    if suffix in {".xlsx", ".xls", ".csv"}:
        return "estimates" if re.search("|".join(p for _, p in ITEMS), text[:20000], re.I) else "data"
    head = text[:15000]
    tr = sum(head.count(w) for w in TRANSCRIPT_WORDS)
    rp = sum(head.count(w) for w in REPORT_WORDS)
    if tr >= 4 and tr >= rp:
        return "transcript"
    if rp >= 3:
        return "report"
    return "data"


def title_of(text: str, filename: str) -> str:
    for line in text.splitlines()[:40]:
        s = re.sub(r"Unnamed:\s*\d+|\bNaN\b", " ", line)
        s = re.sub(r"\s+", " ", re.sub(r"[#*_|`>]+", " ", s)).strip()
        if 6 <= len(s) <= 80 and not re.fullmatch(r"[\d\s/.\-:]+", s):
            return s
    return Path(filename).stem


# ------------------------------------------------- estimate tables --------------------------------------------

def _period(cell) -> str | None:
    """A period label ('2026E', '3Q26', 'FY2027F'), alone or next to an item ('2026E EPS', '2026E營收(億)')."""
    if isinstance(cell, bool) or cell is None:
        return None
    if isinstance(cell, (int, float)):
        return _period_token(str(int(cell))) if float(cell).is_integer() else None
    s = re.sub(r"[（(].*?[)）]", " ", str(cell))
    for tok in [re.sub(r"\s+", "", s), *re.split(r"[\s/_\-]+", s.strip())]:
        p = _period_token(tok) or (_period_token(m.group(1)) if (m := re.match(r"^((?:FY)?20\d\d[EFA]?)(?=[^\dA-Za-z])", tok))
                                   else None)
        if p:
            return p
    return None


def _period_token(s: str) -> str | None:
    m = PERIOD_RE.match(s)
    if not m:
        return None
    if m.group("y"):
        y, suf = m.group("y"), (m.group("s") or "").upper()
    elif m.group("q"):
        y, suf = m.group("qy"), f"Q{m.group('q')}" + (m.group("qs") or "").upper()
    else:
        y, suf = m.group("hy"), f"H{m.group('h')}" + (m.group("hs") or "").upper()
    y = int(y) + (2000 if len(y) == 2 else 0)
    return f"{y}{suf}" if 2015 <= y <= 2035 else None


def _item(cell: str) -> str | None:
    for field, pat in ITEMS:
        if re.search(pat, str(cell), re.I):
            return field
    return None


def _num(cell) -> float | None:
    if isinstance(cell, (int, float)) and not isinstance(cell, bool):
        return float(cell)
    s = str(cell or "").strip().replace(",", "").replace("%", "")
    neg = s.startswith("(") and s.endswith(")")
    s = s.strip("()")
    try:
        v = float(s)
    except ValueError:
        return None
    return -v if neg else v


def _codes_in_cells(cells, names: dict[str, str]) -> str | None:
    for c in cells:
        s = str(c or "").strip()
        m = re.match(r"^(\d{4})(?:\D|$)", s)
        if m and m.group(1) in names:
            return m.group(1)
        for code, name in names.items():
            if len(name) >= 2 and s.startswith(name):
                return code
    return None


def estimates_from_rows(rows: list[list], default_ticker: str | None, sheet: str = "") -> list[dict]:
    """Two layouts: items down the side and periods across (one company per block), or one company per row with
    '2026E EPS'-style headers. A header row is any row with ≥ 2 period cells; it applies until the next one."""
    names = _names()
    out, header = [], None
    for row in rows:
        cells = ["" if c is None else c for c in row]
        periods = [_period(c) for c in cells]
        nums = [c for c in cells if isinstance(c, (int, float)) and not isinstance(c, bool)]
        if any(_period(c) is None for c in nums):   # a data row that happens to contain a year-like number
            periods = [None if isinstance(c, (int, float)) else p for c, p in zip(cells, periods)]
        if sum(p is not None for p in periods) >= 2:
            header = [(p, _item(c) if p else None, UNIT_RE.search(str(c)).group(1) if UNIT_RE.search(str(c)) else None)
                      for p, c in zip(periods, cells)]
            block_ticker = _codes_in_cells(cells[:2], names) or block_ticker_default(rows, row, names) or default_ticker
            continue
        if header is None:
            continue
        labels = [str(c) for c, h in zip(cells, header) if h[0] is None and _num(c) is None]
        row_item = next((i for i in map(_item, labels) if i), None)
        ticker = _codes_in_cells(labels, names) or block_ticker
        unit = next((m.group(1) for m in map(UNIT_RE.search, labels) if m), None)
        for c, (p, col_item, col_unit) in zip(cells, header):
            v = _num(c)
            item = col_item or row_item
            if p and v is not None and item and ticker:
                out.append({"ticker": ticker, "item": item, "period": p, "value": v,
                            "unit": col_unit or unit, **({"sheet": sheet} if sheet else {})})
                if len(out) >= MAX_ESTIMATES:
                    return out
    return out


def block_ticker_default(rows, header_row, names) -> str | None:
    """A company name/code in the line just above a header (common in broker tables)."""
    i = next((k for k, r in enumerate(rows) if r is header_row), 0)
    for r in rows[max(0, i - 2):i]:
        t = _codes_in_cells(r, names)
        if t:
            return t
    return None


def markdown_rows(text: str) -> list[list]:
    """Pipe tables from the PDF/DOCX markdown, plus whitespace-aligned lines that look like table rows."""
    rows = []
    for line in text.splitlines():
        if line.count("|") >= 3:
            cells = [c.strip() for c in line.strip().strip("|").split("|")]
            if not all(re.fullmatch(r":?-{2,}:?", c) or not c for c in cells):
                rows.append(cells)
        else:
            cells = re.split(r"\s{2,}|\t", line.strip())
            rows.append(cells if len(cells) >= 3 else [])
    return rows


def sheet_rows(p: Path) -> list[tuple[str, list[list]]]:
    suf = p.suffix.lower()
    if suf == ".csv":
        raw = p.read_bytes()
        for enc in ("utf-8-sig", "cp950", "big5"):
            try:
                return [("csv", list(csv.reader(raw.decode(enc).splitlines())))]
            except UnicodeDecodeError:
                continue
        return []
    if suf in {".xlsx", ".xlsm"}:
        import openpyxl
        wb = openpyxl.load_workbook(p, read_only=True, data_only=True)
        return [(ws.title, [list(r) for r in ws.iter_rows(values_only=True)]) for ws in wb.worksheets]
    return []


# --------------------------------------------------- entry ----------------------------------------------------

def classify(p: Path, text: str, note: str = "", tickers: list[str] | None = None) -> dict:
    """Fields for the doc store. `tickers` given by the uploader come first."""
    title = title_of(text, p.name)
    who = broker(text, p.name)
    in_title = tickers_in(title + "\n" + Path(p.name).stem + "\n" + note)
    found = [c for c in tickers_in(note + "\n" + text) if c != BROKER_PARENT.get(who) or c in in_title]
    # the uploader's codes, then what the title / file name names, then the rest by mentions
    tks = list(dict.fromkeys([*(tickers or []), *[c for c in in_title if c in found], *found]))
    in_title = [c for c in in_title if c in tks]
    kind = doc_type(p.name, note, text, p.suffix.lower())
    # single-company document: the uploader's one ticker, else the one in the title, else the only one found
    default = (tickers[0] if tickers and len(tickers) == 1 else in_title[0] if len(in_title) == 1
               else tks[0] if len(tks) == 1 else None)
    if p.suffix.lower() in {".xlsx", ".xlsm", ".csv"}:
        est = [e for name, rows in sheet_rows(p) for e in estimates_from_rows(rows, default, name)]
    else:
        est = estimates_from_rows(markdown_rows(text), default)
    if est and kind == "data":
        kind = "estimates"
    meta = {"doc_type": kind, "type_label": TYPES[kind], "broker": who,
            "published": published(p.name, note + "\n" + text), "tickers": tks,
            "title": title, "note": note or None}
    if kind in ("report", "estimates") and default:
        # a headline rating / target price only means something for a single-company report
        meta |= {"rating": rating(text), "target_price": target_price(text), "rated_ticker": default}
    if est:
        # one value per (ticker, item, period): the first table wins (front-page summaries come first)
        seen, uniq = set(), []
        for e in est:
            k = (e["ticker"], e["item"], e["period"])
            if k not in seen:
                seen.add(k)
                uniq.append(e)
        meta["estimates"] = uniq
    # the report's subject when it is outside the 150 (e.g. '8086_TT_…' with peers 3105/4991 in the list)
    subj = re.search(r"(?<!\d)(\d{4})(?!\d)", Path(p.name).stem + " " + title)
    if subj and subj.group(1) not in _names() and not subj.group(1).startswith(("19", "20")):
        meta["subject_code"] = subj.group(1)
        meta["subject_in_universe"] = False
    return {k: v for k, v in meta.items() if v not in (None, [], "")}
