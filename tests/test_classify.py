import openpyxl

from harness.data.classify import classify

REPORT = """# 台積電(2330.TW) 3Q26 營運優於預期
凱基投顧 2026/10/20
投資評等：買進（維持）  目標價：NT$1,850
| 項目 | 2025A | 2026F | 2027F |
|---|---|---|---|
| 營收(十億元) | 3,809 | 4,650 | 5,420 |
| EPS(元) | 64.2 | 82.5 | 95.1 |
鴻海 2317 亦受惠。免責聲明。
"""


def test_broker_report(tmp_path):
    p = tmp_path / "report.md"
    p.write_text(REPORT)
    m = classify(p, REPORT)
    assert (m["doc_type"], m["broker"], m["published"], m["rating"], m["target_price"]) == \
        ("report", "凱基", "2026-10-20", "buy", 1850.0)
    assert m["tickers"][0] == "2330"
    eps = {e["period"]: e["value"] for e in m["estimates"] if e["item"] == "eps"}
    assert eps == {"2025A": 64.2, "2026F": 82.5, "2027F": 95.1}
    assert all(e["ticker"] == "2330" for e in m["estimates"])


def test_estimate_sheet_one_company_per_row(tmp_path):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["富邦投顧 預估表 2026-10-15"])
    ws.append(["代號", "名稱", "2026E EPS", "2027E 營收(億)"])
    ws.append(["2330", "台積電", 80.1, 53000])
    ws.append(["2454", "聯發科", 70.5, 6800])
    p = tmp_path / "est.xlsx"
    wb.save(p)
    m = classify(p, "富邦投顧 預估表 EPS 營收")
    assert m["doc_type"] == "estimates" and m["broker"] == "富邦"
    got = {(e["ticker"], e["item"], e["period"]): e["value"] for e in m["estimates"]}
    assert got == {("2330", "eps", "2026E"): 80.1, ("2330", "revenue", "2027E"): 53000,
                   ("2454", "eps", "2026E"): 70.5, ("2454", "revenue", "2027E"): 6800}


def test_transcript_hint(tmp_path):
    p = tmp_path / "x.txt"
    m = classify(p, "聯發科 說明", note="法說逐字稿")
    assert m["doc_type"] == "transcript" and m["tickers"] == ["2454"]


def test_clean_markdown_drops_boilerplate_keeps_tables():
    from harness.data.ingest import clean_markdown
    page = "永豐投顧 研究報告\n\n**==> picture [10 x 10] intentionally omitted <==**\n\n內文<br>第二行\n\n\n\n| 項目 | 2026F |\n|---|---|\n| EPS | 82.5 |\n3\n"
    body = page * 3 + "x" * 2000 + "\n###### **Global Disclaimer:**\n" + "legal " * 300
    out = clean_markdown(body)
    assert "永豐投顧 研究報告" not in out and "picture" not in out and "<br>" not in out
    assert out.count("| EPS | 82.5 |") == 3 and "legal" not in out and "已省略" in out
    assert "\n\n\n" not in out
    kept = clean_markdown("y" * 2000 + "\nDisclaimer\n| 項目 | 2026F | 2027F |\n| EPS | 1 | 2 |")
    assert "Disclaimer" in kept   # numbers after the heading: nothing is cut


def test_ingest_pdf_with_fixed_kind_skips_classification(tmp_path, monkeypatch):
    """!provide stores PDFs with kind="report" and no classification: meta is empty and must not be indexed."""
    from harness.data import ingest
    stored = {}
    monkeypatch.setattr(ingest, "to_text", lambda p: "鴻海 1Q26 法說會\n\nAI 伺服器營收成長")
    monkeypatch.setattr(ingest.docs, "add_doc", lambda kind, title, *a, **k: stored.update(kind=kind, title=title) or 1)
    p = tmp_path / "memo.pdf"
    p.write_bytes(b"%PDF")
    doc_id, n, meta = ingest.ingest_file(p, kind="report", title="req · memo.pdf", publisher="operator upload",
                                         tickers=["2317"], restricted=True, fields={"request_id": 7})
    assert doc_id == 1 and meta == {} and stored == {"kind": "report", "title": "req · memo.pdf"}
    assert (tmp_path / "memo.md").exists()
