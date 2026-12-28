"""Makes the sample PDFs used by tests/test_extract.py. Needs reportlab and pypdf:

    python tests/fixtures/make_fixtures.py
"""
import io
import zlib
import struct
from pathlib import Path

from pypdf import PdfReader, PdfWriter
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, PageBreak, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

HERE = Path(__file__).parent
title = ParagraphStyle("t", fontName="Helvetica-Bold", fontSize=20, leading=26, spaceAfter=10)
h = ParagraphStyle("h", fontName="Helvetica-Bold", fontSize=14, leading=18, spaceBefore=10, spaceAfter=6)
sub = ParagraphStyle("s", fontName="Helvetica-Bold", fontSize=11, leading=15, spaceBefore=6, spaceAfter=2)
body = ParagraphStyle("b", fontName="Helvetica", fontSize=11, leading=15, spaceAfter=8)


def footer(canvas, doc):
    canvas.setFont("Helvetica", 9)
    canvas.drawString(20 * mm, 12 * mm, f"Neel Threads - Customer care - Page {doc.page} of 3")


def png(width=200, height=120):
    raw = b"".join(b"\x00" + bytes([(x * 7 + y * 3) % 256 for x in range(width) for _ in range(3)])
                   for y in range(height))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xffffffff)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


def returns_policy():
    story = [
        Paragraph("Returns and Exchanges", title),
        Paragraph("Return window", h),
        Paragraph("You can return any unworn item within 7 days of delivery. The item must still have its "
                  "original tag and packaging. Sale items marked final sale can't be returned, but they can be "
                  "exchanged for a different size if we have it in stock. We check every returned item before "
                  "approving the return.", body),
        Paragraph("How to return an item", h),
        Paragraph("\u2022 Message us on WhatsApp with your order number.", body),
        Paragraph("\u2022 Pack the item with its tag still attached.", body),
        Paragraph("\u2022 Hand it to the courier when they come to collect it.", body),
        PageBreak(),
        Paragraph("Refunds", h),
        Paragraph("Refunds go back to the way you paid. Cash on delivery orders are refunded by bank transfer or "
                  "JazzCash within 5 working days of the return reaching our warehouse in Lahore. Card payments "
                  "show on your statement within 7 to 10 working days.", body),
        Paragraph("Exchanges", sub),
        Paragraph("An exchange for a different size is free once per order. We send the new size as soon as the "
                  "courier collects the old one.", body),
        PageBreak(),
        Paragraph("Size chart", h),
        Paragraph("All sizes are body measurements in inches.", body),
    ]
    table = Table([["Size", "Chest", "Length"], ["S", "36 in", "27 in"], ["M", "38 in", "28 in"],
                   ["L", "40 in", "29 in"]], colWidths=[30 * mm] * 3)
    table.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.6, colors.black),
                               ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold")]))
    story += [table, Spacer(1, 8), Paragraph("Still unsure? Message us and we'll help you choose.", body)]
    out = HERE / "returns-policy.pdf"
    SimpleDocTemplate(str(out), pagesize=A4, title="Microsoft Word - returns_final_v2.docx").build(
        story, onFirstPage=footer, onLaterPages=footer)


def scanned(name, with_text_page):
    picture = io.BytesIO(png())
    story = []
    if with_text_page:
        story += [Paragraph("Delivery times", title),
                  Paragraph("Orders in Lahore arrive in 1 to 2 working days. Other cities take 3 to 5 working days.",
                            body), PageBreak()]
    story.append(Image(picture, width=160 * mm, height=96 * mm))
    SimpleDocTemplate(str(HERE / name), pagesize=A4).build(story)


def locked():
    reader = PdfReader(str(HERE / "returns-policy.pdf"))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt(user_password="secret-pass", owner_password="owner-pass")
    with open(HERE / "locked.pdf", "wb") as f:
        writer.write(f)


if __name__ == "__main__":
    returns_policy()
    scanned("scanned.pdf", with_text_page=False)
    scanned("partly-scanned.pdf", with_text_page=True)
    locked()
    print("made", sorted(p.name for p in HERE.glob("*.pdf")))
