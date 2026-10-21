"""Render the agent-written ETF strategy document (schemas.StrategyDoc) to the PDF the organiser's backend accepts.

Layout follows 玉山挑戰賽_ETF投資策略說明文件_參賽隊伍繳交格式_v1: a three-row table (name, theme, philosophy), then an
appendix with the selection factors and portfolio rules, which the organiser compares trades against.
"""
from __future__ import annotations

import html
from pathlib import Path

import pymupdf

from .schemas import StrategyDoc, doc_len

# Fonts: MuPDF's built-in CJK fallback (Droid Sans Fallback, TrueType) via `sans-serif`. It draws, extracts as the
# real code points and subsets to a few KB. The system Noto CJK (CID-keyed CFF) failed on all three counts.
A4 = pymupdf.paper_rect("a4")
MARGIN = 56

CSS = """
* { font-family: sans-serif; }
body { font-size: 10.5pt; line-height: 1.55; color: #111; }
h1 { font-size: 15pt; text-align: center; margin: 0 0 4pt 0; }
.sub { text-align: center; font-size: 9.5pt; color: #444; margin-bottom: 12pt; }
h2 { font-size: 12pt; margin: 14pt 0 6pt 0; }
table { border-collapse: collapse; width: 100%; }
td, th { border: 0.8pt solid #555; padding: 5pt 7pt; vertical-align: top; }
th { text-align: left; font-weight: bold; }
td.k { font-weight: bold; }
.hint { font-size: 8.5pt; font-weight: normal; color: #444; }
li { margin-bottom: 3pt; }
.note { font-size: 8.5pt; color: #555; margin-top: 12pt; }
"""


def _e(s: str) -> str:
    return html.escape(s.strip())


def to_html(doc: StrategyDoc, team_id: str, generated: str, run_ref: str) -> str:
    factors = "".join(f"<tr><td width=\"16%\">{_e(f.category)}</td><td>{_e(f.factors)}</td><td>{_e(f.how_used)}</td></tr>"
                      for f in doc.selection_factors)
    rules = "".join(f"<li>{_e(r)}</li>" for r in doc.portfolio_rules)
    return f"""<h1>ETF 投資策略說明文件</h1>
<div class="sub">Agent基金經理人：打造你的最佳ETF投資組合{"　｜　隊伍 " + _e(team_id) if team_id else ""}</div>
<h2>一、參賽隊伍填寫欄位</h2>
<table>
<tr><td class="k" width="24%">ETF&nbsp;名稱<br><span class="hint">（20字內，限使用中文或英文）</span></td><td width="76%">{_e(doc.name)}</td></tr>
<tr><td class="k" width="24%">ETF&nbsp;投資主題<br><span class="hint">（50字內）</span></td><td width="76%">{_e(doc.theme)}</td></tr>
<tr><td class="k" width="24%">ETF&nbsp;投資理念<br><span class="hint">（100～300字）</span></td><td width="76%">{_e(doc.philosophy)}</td></tr>
</table>
<h2>附錄一、主要選股因子</h2>
<table><tr><th width="16%">類別</th><th width="34%">選股因子</th><th width="50%">運用方式</th></tr>{factors}</table>
<h2>附錄二、投資組合建構與風險控管</h2>
<ul>{rules}</ul>
<div class="note">本文件由本隊 AI Agent（主管 Agent）產製，產製時間 {_e(generated)}，紀錄 {_e(run_ref)}。</div>"""


def render(doc: StrategyDoc, out: Path, team_id: str, generated: str, run_ref: str) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    story = pymupdf.Story(html=to_html(doc, team_id, generated, run_ref), user_css=CSS)
    tmp = out.with_suffix(".full.pdf")
    writer = pymupdf.DocumentWriter(str(tmp))
    where = A4 + (MARGIN, MARGIN, -MARGIN, -MARGIN)
    more = True
    while more:
        dev = writer.begin_page(A4)
        more, _ = story.place(where)
        story.draw(dev)
        writer.end_page()
    writer.close()
    pdf = pymupdf.open(tmp)
    pdf.subset_fonts()                 # the full fallback font is ~3.6 MB
    pdf.set_metadata({"title": f"ETF 投資策略說明文件 {doc.name}", "author": team_id,
                      "creator": "agentic_trading director agent"})
    pdf.save(out, garbage=4, deflate=True)
    pdf.close()
    tmp.unlink()
    return out


def check_pdf(path: Path, doc: StrategyDoc) -> dict:
    """Read the PDF back: the fields must be in the text layer AND actually drawn (ink on the page)."""
    with pymupdf.open(path) as pdf:
        text = "".join(p.get_text() for p in pdf)
        pages = pdf.page_count
        fonts = sorted({f[3] for p in pdf for f in p.get_fonts()})
        pix = pdf[0].get_pixmap(dpi=40, colorspace=pymupdf.csGRAY)
        ink = sum(1 for b in pix.samples if b < 128) / len(pix.samples)
    flat = "".join(text.split())
    return {"pages": pages, "size_kb": round(path.stat().st_size / 1024), "fonts": fonts, "ink_ratio": round(ink, 4),
            "fields_found": {k: "".join(getattr(doc, k).split()) in flat for k in ("name", "theme", "philosophy")},
            "lengths": {k: doc_len(getattr(doc, k)) for k in ("name", "theme", "philosophy")}}


def rerender_current(bb, as_of: str | None = None) -> dict:
    """Re-typeset the latest agent-written strategy document (layout fixes only; the text is not regenerated)."""
    art = bb.get_artifact("strategy_doc", "current")
    doc = StrategyDoc.model_validate(art["content"])
    out = Path(art["content"]["pdf"])
    note = art["content"].get("generated_ref") or f"run #{art['run_id']}"
    render(doc, out, art["content"].get("team_label", ""), as_of or art["created_at"], note)
    return check_pdf(out, doc)
