"""Turn an uploaded file (PDF, DOCX, HTML, CSV, TXT, MD, JSON) into text and store it in the document store."""
from __future__ import annotations

from pathlib import Path

from ..config import iso
from . import docs

TEXT_SUFFIXES = {".txt", ".md", ".csv", ".json", ".tsv"}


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
                published_at: str | None = None, fields: dict | None = None) -> tuple[int | None, int]:
    """Returns (doc id or None if the same content is already stored, number of characters)."""
    text = to_text(p)
    if not text.strip():
        raise ValueError(f"{p.name}: no extractable text (scanned PDF?)")
    doc_id = docs.add_doc(kind, title, text, publisher, "human_upload", f"upload:{p.name}", published_at or iso(),
                          tickers, fields={**(fields or {}), "restricted": restricted, "file": p.name})
    return doc_id, len(text)
