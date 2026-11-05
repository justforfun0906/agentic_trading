"""Turn an uploaded file (PDF, DOCX, HTML, CSV, TXT, MD, JSON) into text and store it in the document store."""
from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

from ..config import iso
from . import docs
from .classify import classify

TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".tsv"}


IMAGE_RE = re.compile(r"^\s*(?:\*\*==> picture.*<==\*\*|!\[[^\]]*\]\([^)]*\)|\*\*----- (?:Start|End) of picture text -----\*\*)\s*$",
                      re.M)
DISCLAIMER_RE = re.compile(r"(?im)^.{0,20}(?:免責聲明|重要聲明|警語|分析師聲明|Disclaimer|Analyst Certification|"
                           r"Important Disclosures).{0,40}$")


def clean_markdown(text: str) -> str:
    """Trim PDF markdown for reading by agents: drop image placeholders, page headers/footers repeated on every
    page, page numbers, <br> tags and blank runs, and the legal boilerplate at the end. Facts and tables stay."""
    text = IMAGE_RE.sub("", text.replace("<br>", " "))
    lines = [ln.rstrip() for ln in text.splitlines()]
    counts = Counter(ln.strip() for ln in lines if len(ln.strip()) > 3 and ln.count("|") < 3)
    out = []
    for ln in lines:
        st = ln.strip()
        if counts.get(st, 0) >= 3 or re.fullmatch(r"(?:第\s*)?\d{1,3}(?:\s*頁)?|\d{1,3}\s*/\s*\d{1,3}|-?\s*\d{1,3}\s*-?", st):
            continue
        if ln.count("|") >= 3:
            ln = re.sub(r"\s{2,}", " ", ln)
        if not st and out and not out[-1].strip():
            continue
        out.append(ln)
    text = "\n".join(out).strip()
    m = next((m for m in DISCLAIMER_RE.finditer(text) if m.start() > len(text) * 0.5), None)
    if m and re.search(r"(?m)^.*\|.*\|.*\|.*$|EPS|營收|損益表|資產負債", text[m.start():]):
        m = None   # numbers after the boilerplate heading: keep everything
    if m:
        text = text[:m.start()].rstrip() + "\n\n[以下免責聲明與法律揭露已省略]"
    return text


def to_text(p: Path) -> str:
    suf = p.suffix.lower()
    if suf in TEXT_SUFFIXES:
        return p.read_text(errors="replace")
    if suf == ".pdf":
        import pymupdf4llm
        return pymupdf4llm.to_markdown(str(p))
    if suf in {".docx", ".pptx", ".xlsx", ".html", ".htm"}:
        from markitdown import MarkItDown
        return MarkItDown().convert(str(p)).text_content
    raise ValueError(f"unsupported file type {suf!r}")


def ingest_file(p: Path, *, kind: str, title: str, publisher: str, tickers: list[str], restricted: bool,
                published_at: str | None = None, fields: dict | None = None,
                note: str = "") -> tuple[int | None, int, dict]:
    """Returns (doc id or None if the same content is already stored, number of characters, classification).
    kind="auto" classifies the file locally (type, broker, date, tickers, rating, target price, estimates)."""
    text = to_text(p)
    if not text.strip():
        raise ValueError(f"{p.name}: no extractable text (scanned PDF?)")
    meta = {}
    if kind == "auto":
        meta = classify(p, text, note, tickers)   # on the full text: the broker often shows only in the disclaimer
    if p.suffix.lower() in {".pdf", ".docx", ".pptx", ".html", ".htm"}:
        text = clean_markdown(text)
        p.with_suffix(".md").write_text(text)      # readable copy next to the original
    if meta:
        kind, tickers = meta["doc_type"], meta.get("tickers", [])
        title = meta.get("title", title)
        published_at = published_at or meta.get("published")
    doc_id = docs.add_doc(kind, title, text, meta.get("broker") or publisher, "human_upload", f"upload:{p.name}",
                          published_at or iso(), tickers,
                          fields={**(fields or {}), **meta, "restricted": restricted, "file": p.name})
    return doc_id, len(text), meta
