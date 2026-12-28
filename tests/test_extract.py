"""Reading PDF and Word files for the help documents, and the preview upload in the setup panel.

The sample PDFs in tests/fixtures/ are made by tests/fixtures/make_fixtures.py; Word files are built here.
"""
import io
import zipfile
from pathlib import Path

import docx
import pytest
from fastapi.testclient import TestClient

from app.business import extract as ex
from app.business.extract import ExtractError, extract, unreadable_share
from app.database.connection import session_scope
from app.database.models import KnowledgeDoc
from app.main import app
from tests.helpers import DEMO_PASSWORD

FIXTURES = Path(__file__).parent / "fixtures"
USMAN = "owner@neelthreads.example"          # owner of Neel Threads


def sample(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def word_file(build) -> bytes:
    d = docx.Document()
    build(d)
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def delivery_doc(d):
    d.add_paragraph("Delivery and Payments", style="Title")
    d.add_paragraph("Everything about getting your order to you.")
    d.add_heading("Delivery", level=1)
    d.add_paragraph("We deliver all over Pakistan with TCS and Leopards.")
    d.add_heading("Lahore", level=2)
    d.add_paragraph("1 to 2 working days.")
    d.add_paragraph("Free delivery on orders over Rs 5,000", style="List Bullet")
    d.add_paragraph("Rs 250 below that", style="List Bullet")
    run = d.add_paragraph().add_run("Cash on delivery:")
    run.bold = True
    d.add_paragraph("Pay the courier when the parcel arrives.")
    d.add_heading("Payments", level=1)
    table = d.add_table(rows=3, cols=2)
    for i, row in enumerate([("Method", "Fee"), ("JazzCash", "None"), ("Card", "2%")]):
        for j, value in enumerate(row):
            table.cell(i, j).text = value


# ---------- PDF ----------

def test_a_pdf_keeps_its_title_sections_lists_and_tables():
    r = extract("returns-policy.pdf", sample("returns-policy.pdf"))
    assert r.kind == "pdf" and r.pages == 3 and r.warnings == []
    assert r.title == "Returns and Exchanges"                     # not the "Microsoft Word - ..." file title
    assert r.sections == ["Return window", "How to return an item", "Refunds", "Exchanges", "Size chart"]
    assert "## Return window\n\nYou can return any unworn item within 7 days of delivery." in r.body
    assert "### Exchanges" in r.body                              # a smaller heading is a sub-section
    assert "- Message us on WhatsApp with your order number.\n- Pack the item" in r.body
    assert "- Size: M | Chest: 38 in | Length: 28 in" in r.body   # the size table, one line per row
    assert "Page 1 of 3" not in r.body and "Customer care" not in r.body   # footers removed
    assert "(cid:" not in r.body


def test_a_scanned_pdf_is_refused_with_what_to_do():
    with pytest.raises(ExtractError, match="no text in it, only pictures"):
        extract("scan.pdf", sample("scanned.pdf"))


def test_scanned_pages_are_skipped_and_named():
    r = extract("delivery.pdf", sample("partly-scanned.pdf"))
    assert r.title == "Delivery times" and "Lahore arrive in 1 to 2 working days" in r.body
    assert r.warnings == ["Page 2 had no text, only pictures (probably scanned), so they were skipped."]


def test_a_locked_or_damaged_pdf_is_explained():
    with pytest.raises(ExtractError, match="locked with a password"):
        extract("locked.pdf", sample("locked.pdf"))
    with pytest.raises(ExtractError, match="may be damaged"):
        extract("broken.pdf", sample("returns-policy.pdf")[:600])
    with pytest.raises(ExtractError, match="isn't a PDF"):
        extract("fake.pdf", b"hello, I'm a text file")


def test_pdf_limits(monkeypatch):
    monkeypatch.setattr(ex, "MAX_PDF_PAGES", 2)
    with pytest.raises(ExtractError, match="has 3 pages; the limit is 2"):
        extract("returns-policy.pdf", sample("returns-policy.pdf"))
    with pytest.raises(ExtractError, match="too big"):
        extract("big.pdf", b"%PDF" + b"0" * ex.MAX_FILE_BYTES)


def test_unreadable_and_urdu_text_is_flagged(monkeypatch):
    assert unreadable_share("(cid:12)(cid:13)(cid:14) ok") > 0.5 and unreadable_share("Plain text.") == 0
    monkeypatch.setattr(ex, "_pdf_markdown", lambda pages: ("", "## واپسی\n\nآپ سات دن میں واپس کر سکتے ہیں"))
    r = extract("urdu.pdf", sample("returns-policy.pdf"))
    assert any("Urdu or Arabic" in w for w in r.warnings)
    monkeypatch.setattr(ex, "_pdf_markdown", lambda pages: ("", "## Returns\n\n" + "(cid:3)(cid:4) " * 40))
    assert any("unreadable" in w for w in extract("junk.pdf", sample("returns-policy.pdf")).warnings)


# ---------- Word ----------

def test_a_word_file_keeps_headings_lists_tables_and_bold_headings():
    r = extract("delivery.docx", word_file(delivery_doc))
    assert r.kind == "word" and r.title == "Delivery and Payments"
    assert r.sections == ["Delivery", "Lahore", "Cash on delivery", "Payments"]
    assert r.body.startswith("Everything about getting your order to you.")
    assert "## Delivery" in r.body and "### Lahore" in r.body
    assert "- Free delivery on orders over Rs 5,000\n- Rs 250 below that" in r.body
    assert "- Method: JazzCash | Fee: None" in r.body
    assert "Delivery and Payments" not in r.body                   # the title isn't repeated as a section


def test_word_title_falls_back_to_a_single_heading_1_or_the_file_name():
    def one_h1(d):
        d.add_heading("Returns", level=1)
        d.add_heading("Window", level=2)
        d.add_paragraph("7 days.")
    r = extract("x.docx", word_file(one_h1))
    assert r.title == "Returns" and r.sections == ["Window"] and r.body.startswith("## Window")
    r = extract("price_list-2026.docx", word_file(lambda d: d.add_paragraph("Shirts cost Rs 2,500.")))
    assert r.title == "Price list 2026"


def png(width, height) -> bytes:
    import struct
    import zlib
    raw = b"".join(b"\x00" + b"\x80\x40\x20" * width for _ in range(height))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def test_pictures_in_word_files_are_mentioned():
    def with_picture(d):
        d.add_paragraph("Our shop front.")
        d.add_picture(io.BytesIO(png(40, 20)))
    r = extract("shop.docx", word_file(with_picture))
    assert any("1 picture" in w for w in r.warnings)


def test_bad_word_files_are_explained(monkeypatch):
    with pytest.raises(ExtractError, match="old Word file"):
        extract("policy.doc", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100)
    with pytest.raises(ExtractError, match="old Word file"):
        extract("renamed.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 100)
    with pytest.raises(ExtractError, match="damaged"):
        extract("broken.docx", b"PK\x03\x04" + b"garbage" * 20)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("hello.txt", "not word")
    with pytest.raises(ExtractError, match="isn't a Word document"):
        extract("notword.docx", buf.getvalue())


def test_a_zip_bomb_is_refused(monkeypatch):
    monkeypatch.setattr(ex, "MAX_UNZIPPED_BYTES", 1024 * 1024)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("word/document.xml", "<w:document/>")
        z.writestr("word/media/huge.bin", b"\0" * (3 * 1024 * 1024))    # 3 MB of zeros squeezes to a few KB
    assert len(buf.getvalue()) < 20_000
    with pytest.raises(ExtractError, match="unpacks to far more than its size"):
        extract("bomb.docx", buf.getvalue())


# ---------- text files and general rules ----------

def test_text_files_and_other_types():
    r = extract("faq.md", b"# Shop FAQ\n\n## Hours\nOpen 10 to 10.")
    assert r.title == "Shop FAQ" and r.sections == ["Hours"]
    r = extract("notes.txt", "Caf\xe9 hours: 9 to 5".encode("cp1252"))   # an old Windows Notepad file
    assert "Café" in r.body
    with pytest.raises(ExtractError, match="Excel"):
        extract("prices.xlsx", b"PK\x03\x04")
    with pytest.raises(ExtractError, match="Only PDF, Word"):
        extract("photo.jpg", b"\xff\xd8")
    with pytest.raises(ExtractError, match="empty"):
        extract("empty.txt", b"")


def test_long_text_without_headings_gets_a_tip_and_too_long_is_refused(monkeypatch):
    long_text = ("Our shop is open every day. " * 40).encode()
    r = extract("about.docx", word_file(lambda d: d.add_paragraph(long_text.decode())))
    assert any("No headings were found" in w for w in r.warnings)
    with pytest.raises(ExtractError, match="one document can hold about 15,000"):
        extract("manual.txt", ("word " * 30_000).encode())


# ---------- the upload in the setup panel ----------

@pytest.fixture
def owner():
    with TestClient(app) as c:
        res = c.post("/api/v1/staff/login", json={"email": USMAN, "password": DEMO_PASSWORD})
        c.headers["Authorization"] = f"Bearer {res.json()['access_token']}"
        yield c


def upload(client, name, data):
    return client.post(f"/api/v1/setup/knowledge/extract?filename={name}", content=data,
                       headers={"Content-Type": "application/octet-stream"})


def test_owners_preview_a_pdf_then_save_it(owner):
    with session_scope() as s:
        before = s.query(KnowledgeDoc).filter_by(business_id="BIZ-1002").count()
    res = upload(owner, "returns-policy.pdf", sample("returns-policy.pdf"))
    assert res.status_code == 200, res.text
    preview = res.json()
    assert preview["title"] == "Returns and Exchanges" and preview["pages"] == 3 and preview["kind"] == "pdf"
    assert preview["source"] == "returns-policy.pdf" and "Size chart" in preview["sections"]
    with session_scope() as s:                                       # a preview saves nothing
        assert s.query(KnowledgeDoc).filter_by(business_id="BIZ-1002").count() == before

    saved = owner.post("/api/v1/setup/knowledge", json={"title": preview["title"], "body": preview["body"],
                                                        "source": preview["source"]})
    assert saved.status_code == 201 and saved.json()["source"] == "returns-policy.pdf"
    hits = owner.post("/api/v1/setup/knowledge/search", json={"query": "refund JazzCash cash on delivery"}).json()
    assert hits["results"][0]["source"].lower() == "returns and exchanges > refunds"


def test_upload_errors_are_plain_words(owner, monkeypatch):
    res = upload(owner, "scan.pdf", sample("scanned.pdf"))
    assert res.status_code == 422 and "only pictures" in res.json()["detail"]
    monkeypatch.setattr(ex, "MAX_FILE_BYTES", 1000)
    res = upload(owner, "returns-policy.pdf", sample("returns-policy.pdf"))
    assert res.status_code == 413 and "too big" in res.json()["detail"]


def test_only_owners_can_upload_and_uploads_are_limited(owner):
    anon = TestClient(app)
    assert upload(anon, "a.txt", b"hello").status_code == 401
    from app.auth.ratelimit import SlidingWindowLimiter
    app.state.extract_limiter = SlidingWindowLimiter(2, 600)
    assert upload(owner, "a.txt", b"hello").status_code == 200
    assert upload(owner, "a.txt", b"hello").status_code == 200
    assert upload(owner, "a.txt", b"hello").status_code == 429
