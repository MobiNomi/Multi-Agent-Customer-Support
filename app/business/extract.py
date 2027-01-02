"""Reading the text out of uploaded files (PDF, Word, plain text) for the help documents.

The text comes back as markdown, ready for the preview in the setup panel: headings become `##` sections
(the assistant searches and cites by section), lists stay lists, and table rows become lines like
"Size: M | Chest: 38 in". The owner checks and fixes it, then saves it as a normal document. Nothing is
saved here, and the original file isn't kept.

Word files say which lines are headings (their Heading styles). PDFs don't, so headings are guessed from
bigger or bold text. Repeated page headers and footers and bare page numbers are removed.

What can't be read is said plainly: scanned pages (pictures, no text), password-protected PDFs, old .doc
files, and text that comes out unreadable (common with Urdu PDFs).
"""
import io
import re
import time
import unicodedata
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Tuple

MAX_FILE_BYTES = 10 * 1024 * 1024      # 10 MB
MAX_PDF_PAGES = 200
MAX_UNZIPPED_BYTES = 60 * 1024 * 1024   # a .docx is a zip: refuse ones that unpack to far more than they weigh
MAX_ZIP_MEMBERS = 3000
MAX_SECONDS = 45                       # a PDF that takes longer to read is refused
MAX_TEXT_CHARS = 100_000               # same as one document (app/business/knowledge.py)

KINDS = {".pdf": "pdf", ".docx": "word", ".txt": "text", ".md": "text", ".markdown": "text"}
ACCEPTED = "PDF, Word (.docx), .txt or .md"


class ExtractError(ValueError):
    """A file that can't be read, with what to do instead, in plain words."""


@dataclass
class Extracted:
    title: str
    body: str                          # markdown, without the title
    kind: str                          # pdf, word, text
    warnings: List[str] = field(default_factory=list)
    pages: Optional[int] = None
    sections: List[str] = field(default_factory=list)

    @property
    def words(self) -> int:
        return len(self.body.split())


# ---------- entry point ----------

def extract(filename: str, data: bytes) -> Extracted:
    """Read an uploaded file. Raises ExtractError with a plain-language reason."""
    name = Path(filename or "").name
    ext = Path(name.lower()).suffix
    if not data:
        raise ExtractError("The file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise ExtractError(f"The file is too big ({len(data) / 1024 / 1024:.1f} MB). The limit is "
                           f"{MAX_FILE_BYTES // 1024 // 1024} MB; split it, or save it without pictures.")
    if ext == ".doc" or data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ExtractError("This is an old Word file (.doc). Open it in Word and use File > Save As > "
                           "Word Document (.docx), then upload that.")
    kind = KINDS.get(ext)
    if kind is None:
        hint = (" For a price list in Excel, copy the table into a Word file or paste it as text."
                if ext in (".xlsx", ".xls", ".csv") else "")
        raise ExtractError(f"Only {ACCEPTED} files can be uploaded.{hint}")
    if kind == "pdf" and b"%PDF" not in data[:1024]:
        raise ExtractError("This file is named .pdf but isn't a PDF. Export it again as PDF.")
    if kind == "word" and data[:4] != b"PK\x03\x04":
        raise ExtractError("This file is named .docx but isn't a Word document. Save it again as .docx.")

    if kind == "pdf":
        result = _pdf(data)
    elif kind == "word":
        result = _word(data)
    else:
        result = _text(data)

    result.body = _tidy(result.body)
    if not result.body:
        raise ExtractError("No text was found in this file.")
    if len(result.body) > MAX_TEXT_CHARS:
        raise ExtractError(f"This file has about {result.words:,} words, but one document can hold about 15,000. "
                           "Split it into smaller files (for example one per chapter), then upload each one.")
    if not result.title:
        result.title = title_from_filename(name)
    result.title = " ".join(result.title.split())[:120]
    result.sections = [m.group(2).strip() for m in re.finditer(r"^(#{2,6})\s+(.+)$", result.body, re.MULTILINE)]
    if result.kind != "text" and not result.sections and result.words > 150:
        result.warnings.append("No headings were found, so this will be one big section. Add \"## \" before each "
                               "topic's heading in the preview: the assistant finds answers better that way.")
    return result


def title_from_filename(name: str) -> str:
    stem = Path(name or "").stem
    return re.sub(r"[-_]+", " ", stem).strip().capitalize() if stem else ""


def _tidy(text: str) -> str:
    text = unicodedata.normalize("NFKC", text.replace("\r\n", "\n").replace("\r", "\n"))
    text = text.replace("\u00a0", " ").replace("\u200b", "").replace("\ufeff", "")
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# ---------- plain text ----------

def _text(data: bytes) -> Extracted:
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")        # Windows Notepad's old default
    title = ""
    match = re.match(r"\s*#\s+(.+)\n", text)
    if match:
        title, text = match.group(1).strip(), text[match.end():]
    return Extracted(title=title, body=text, kind="text")


# ---------- Word (.docx) ----------

def _check_zip(data: bytes) -> None:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            infos = z.infolist()
            names = {i.filename for i in infos}
    except zipfile.BadZipFile:
        raise ExtractError("This Word file is damaged. Open it in Word and save it again.")
    if len(infos) > MAX_ZIP_MEMBERS or sum(i.file_size for i in infos) > MAX_UNZIPPED_BYTES:
        raise ExtractError("This Word file unpacks to far more than its size, so it was refused. Save it again "
                           "from Word, without big pictures.")
    if "word/document.xml" not in names:
        raise ExtractError("This isn't a Word document. Save it again as .docx.")


def _heading_level(paragraph) -> Optional[int]:
    """0 for the Title style, 1-9 for Heading 1-9, None for normal text."""
    style = paragraph.style.name if paragraph.style is not None else ""
    if style == "Title":
        return 0
    match = re.match(r"Heading\s*(\d)", style or "")
    return int(match.group(1)) if match else None


def _looks_like_bold_heading(paragraph, text: str) -> bool:
    """Many people make headings by making a short line bold instead of using a Heading style."""
    if len(text) > 80 or text[-1] in ".,;" or not re.search(r"[^\W\d_]", text):
        return False
    runs = [r for r in paragraph.runs if r.text.strip()]
    return bool(runs) and all(r.bold or (r.style is not None and r.style.font.bold) for r in runs)


def _is_list_item(paragraph) -> bool:
    style = paragraph.style.name if paragraph.style is not None else ""
    if "List" in (style or ""):
        return True
    ppr = paragraph._p.pPr
    return ppr is not None and ppr.numPr is not None


def _table_lines(rows: List[List[str]]) -> List[str]:
    """A table as one line per row. With a header row: "Size: M | Chest: 38 in"."""
    clean = []
    for row in rows:
        cells = []
        for cell in row:                                     # merged cells repeat: keep one copy
            cell = " ".join((cell or "").split())
            if not cells or cell != cells[-1]:
                cells.append(cell)
        if any(cells):
            clean.append(cells)
    if not clean:
        return []
    header = clean[0]
    labelled = (len(clean) > 1 and len(header) > 1 and all(header) and len(set(header)) == len(header)
                and all(len(c) <= 40 for c in header))
    if not labelled:
        return ["- " + " | ".join(c for c in cells if c) for cells in clean]
    lines = []
    for cells in clean[1:]:
        pairs = [f"{header[i]}: {c}" if i < len(header) else c for i, c in enumerate(cells) if c]
        if pairs:
            lines.append("- " + " | ".join(pairs))
    return lines


def _word(data: bytes) -> Extracted:
    _check_zip(data)
    import docx
    from docx.table import Table
    from docx.text.paragraph import Paragraph
    try:
        document = docx.Document(io.BytesIO(data))
    except Exception:
        raise ExtractError("This Word file can't be read. Open it in Word and save it again as .docx.")

    blocks: List[Tuple[str, object]] = []                 # ("heading", (level, text)) / ("para", text) / ...
    for item in document.iter_inner_content():
        if isinstance(item, Paragraph):
            text = " ".join(item.text.split())
            if not text:
                continue
            level = _heading_level(item)
            if level is not None:
                blocks.append(("heading", (level, text)))
            elif _looks_like_bold_heading(item, text):
                blocks.append(("bold", text.rstrip(":")))
            elif _is_list_item(item):
                blocks.append(("item", text))
            else:
                blocks.append(("para", text))
        elif isinstance(item, Table):
            rows = [[cell.text for cell in row.cells] for row in item.rows]
            blocks.append(("table", _table_lines(rows)))

    # The title: the Title style, or a single Heading 1 that opens the document.
    title = ""
    levels = [b[1][0] for b in blocks if b[0] == "heading"]
    first = next((b for b in blocks if b[0] in ("heading", "para", "bold")), None)
    if 0 in levels:
        title = next(b[1][1] for b in blocks if b[0] == "heading" and b[1][0] == 0)
    elif levels.count(1) == 1 and first is not None and first[0] == "heading" and first[1][0] == 1:
        title = first[1][1]
    core = (document.core_properties.title or "").strip()
    if not title and core and not re.search(r"\.docx?$|^(document|untitled)", core, re.I):
        title = core

    section_levels = sorted({lvl for lvl in levels if lvl > 0 and not (title and lvl == 1 and levels.count(1) == 1)})
    to_md = {lvl: "#" * min(2 + i, 4) for i, lvl in enumerate(section_levels)}
    bold_md = "#" * min(2 + len(section_levels), 4) if section_levels else "##"

    out: List[str] = []
    title_used = False
    for kind, value in blocks:
        if kind == "heading":
            level, text = value
            if not title_used and title and text == title and (level == 0 or level == 1):
                title_used = True
                continue
            out += ["", f"{to_md.get(level, '####')} {text}", ""]
        elif kind == "bold":
            out += ["", f"{bold_md} {value}", ""]
        elif kind == "item":
            out.append(f"- {value}")
        elif kind == "table":
            out += [""] + value + [""]
        else:
            out += ["", value, ""]
    warnings = []
    pictures = len(document.inline_shapes)
    if pictures:
        warnings.append(f"This file has {pictures} picture{'s' if pictures != 1 else ''}. Text inside pictures "
                        "isn't read: type it in the preview if it matters.")
    return Extracted(title=title, body="\n".join(out), kind="word", warnings=warnings)


# ---------- PDF ----------

BULLET = re.compile(r"^(?:(?:[•●▪‣◦·○■□➢►✓\-–*]|\(?(?P<num>\d{1,2})[.)]|\(?[a-z][.)])\s+|\(cid:\d+\)\s*(?=\S))")
PAGE_NUMBER = re.compile(r"^(page\s*)?\d{1,4}(\s*(of|/)\s*\d{1,4})?$|^[-–]\s*\d{1,4}\s*[-–]$", re.I)
BOLD_FONT = re.compile(r"bold|black|heavy|semibold|demi", re.I)
ARABIC_SCRIPT = re.compile(r"[\u0600-\u06ff\ufb50-\ufdff\ufe70-\ufeff]")


def unreadable_share(text: str) -> float:
    """How much of the text is junk: "(cid:12)" codes, replacement marks or private-use characters."""
    if not text:
        return 0.0
    junk = sum(len(code) for code in re.findall(r"\(cid:\d+\)", text)) + sum(
        1 for ch in text if ch == "\ufffd" or "\ue000" <= ch <= "\uf8ff")
    letters = sum(1 for ch in text if not ch.isspace()) or 1
    return min(1.0, junk / letters)


@dataclass(eq=False)                    # compared by identity
class _Line:
    text: str
    top: float
    bottom: float
    size: float
    bold: bool
    page: int
    table: Optional[List[str]] = None          # a table block instead of a line


def _line_from(raw: dict, page_no: int) -> Optional[_Line]:
    text = " ".join((raw.get("text") or "").split())
    if not text:
        return None
    chars = [c for c in raw.get("chars", []) if (c.get("text") or "").strip()]
    sizes = [round(float(c.get("size", 0)) * 2) / 2 for c in chars] or [0.0]
    size = Counter(sizes).most_common(1)[0][0]
    bold = bool(chars) and sum(1 for c in chars if BOLD_FONT.search(c.get("fontname", ""))) >= 0.8 * len(chars)
    return _Line(text, float(raw["top"]), float(raw["bottom"]), size, bold, page_no)


def _pdf(data: bytes) -> Extracted:
    import pdfplumber
    started = time.monotonic()
    try:
        pdf = pdfplumber.open(io.BytesIO(data))
        page_count = len(pdf.pages)
    except Exception as exc:
        # pdfplumber 0.11.10+ wraps pdfminer's error: PdfminerException(PDFPasswordIncorrect())
        detail = " ".join(f"{type(e).__name__} {e!r}" for e in (exc, exc.__cause__, *exc.args) if e).lower()
        if "password" in detail or "encrypt" in detail:
            raise ExtractError("This PDF is locked with a password. Open it, save a copy without the password "
                               "(or print it to a new PDF), then upload that.")
        raise ExtractError("This PDF can't be read: it may be damaged. Export it again from the original file.")
    warnings: List[str] = []
    with pdf:
        if page_count > MAX_PDF_PAGES:
            raise ExtractError(f"This PDF has {page_count} pages; the limit is {MAX_PDF_PAGES}. Split it into "
                               "smaller files.")
        title_meta = str((pdf.metadata or {}).get("Title") or "").strip()
        pages: List[List[_Line]] = []
        picture_pages: List[int] = []
        for number, page in enumerate(pdf.pages, start=1):
            if time.monotonic() - started > MAX_SECONDS:
                raise ExtractError("This PDF takes too long to read. Split it into smaller files, or export it "
                                   "again as a plain PDF.")
            try:
                tables = page.find_tables()
                raw_lines = page.extract_text_lines(return_chars=True)
            except Exception:
                warnings.append(f"Page {number} couldn't be read and was skipped.")
                pages.append([])
                continue
            boxes = [t.bbox for t in tables]
            lines = []
            for raw in raw_lines:
                middle = (raw["top"] + raw["bottom"]) / 2
                if any(b[1] - 1 <= middle <= b[3] + 1 and raw["x1"] > b[0] and raw["x0"] < b[2] for b in boxes):
                    continue                                          # part of a table: added as rows below
                line = _line_from(raw, number)
                if line:
                    lines.append(line)
            for t in tables:
                rows = _table_lines(t.extract() or [])
                if rows:
                    lines.append(_Line("", t.bbox[1], t.bbox[3], 0, False, number, table=rows))
            lines.sort(key=lambda ln: ln.top)
            if sum(len(ln.text) for ln in lines) + sum(len(r) for ln in lines if ln.table for r in ln.table) < 20 \
                    and page.images:
                picture_pages.append(number)
                lines = []
            pages.append(lines)

    if picture_pages and len(picture_pages) == page_count:
        raise ExtractError("This PDF has no text in it, only pictures: it is probably a scan or a photo. Upload "
                           "the original Word file, or export the PDF again from it, or paste the text.")
    if picture_pages:
        listed = ", ".join(str(n) for n in picture_pages[:10]) + ("..." if len(picture_pages) > 10 else "")
        warnings.append(f"Page{'s' if len(picture_pages) > 1 else ''} {listed} had no text, only pictures "
                        "(probably scanned), so they were skipped.")

    _drop_headers_and_footers(pages)
    title, body = _pdf_markdown(pages)
    if not title and title_meta and not re.search(r"microsoft|\.docx?$|\.pdf$|^untitled|^document", title_meta, re.I):
        title = title_meta
    junk = unreadable_share(body)
    if junk > 0.05:
        warnings.append("Some of the text came out unreadable, which happens with PDFs made in certain programs "
                        "or fonts. Check the preview; if it's jumbled, upload the Word file or paste the text.")
    if ARABIC_SCRIPT.search(body):
        warnings.append("This PDF has Urdu or Arabic text. PDFs often store it in an order that comes out "
                        "jumbled: check the preview carefully. Word files keep Urdu correctly.")
    return Extracted(title=title, body=body, kind="pdf", warnings=warnings, pages=page_count)


def _normal(text: str) -> str:
    return re.sub(r"\d+", "#", " ".join(text.lower().split()))


def _drop_headers_and_footers(pages: List[List[_Line]]) -> None:
    """Remove page numbers, and lines repeated at the top or bottom of most pages."""
    with_text = [p for p in pages if p]
    repeated = set()
    if len(with_text) >= 3:
        counts = Counter()
        for page in with_text:
            edge = [ln for ln in page if not ln.table]
            counts.update({_normal(ln.text) for ln in edge[:2] + edge[-2:]})
        repeated = {t for t, n in counts.items() if n >= max(3, 0.6 * len(with_text))}
    for page in pages:
        edge_ids = {id(ln) for ln in ([ln for ln in page if not ln.table][:2] + [ln for ln in page if not ln.table][-2:])}
        page[:] = [ln for ln in page if ln.table or not (
            PAGE_NUMBER.match(ln.text) or (id(ln) in edge_ids and _normal(ln.text) in repeated))]


def _pdf_markdown(pages: List[List[_Line]]) -> Tuple[str, str]:
    lines = [ln for page in pages for ln in page]
    text_lines = [ln for ln in lines if not ln.table]
    if not text_lines:
        return "", "\n".join(r for ln in lines for r in (ln.table or []))
    weights = Counter()
    for ln in text_lines:
        weights[ln.size] += len(ln.text)
    body = weights.most_common(1)[0][0]

    def big(ln: _Line) -> bool:
        return ln.size >= body * 1.15 and ln.size - body >= 1.0

    def headingish(ln: _Line) -> bool:
        if ln.table or len(ln.text) > 100 or ln.text[-1] in ".,;" or BULLET.match(ln.text) \
                or not re.search(r"[^\W\d_]", ln.text):
            return False
        return big(ln) or (ln.bold and len(ln.text) <= 80 and ln.size >= body - 0.5)

    # Merge a heading wrapped over two lines.
    merged: List[_Line] = []
    for ln in lines:
        prev = merged[-1] if merged else None
        if (prev and not ln.table and not prev.table and headingish(prev) and headingish(ln)
                and prev.page == ln.page and prev.size == ln.size and prev.bold == ln.bold
                and ln.top - prev.bottom < ln.size * 0.6 and not prev.text.endswith(":")):
            prev.text = f"{prev.text} {ln.text}"
            prev.bottom = ln.bottom
            continue
        merged.append(ln)

    headings = [ln for ln in merged if headingish(ln)]
    big_sizes = sorted({ln.size for ln in headings if big(ln)}, reverse=True)
    title = ""
    first = next((ln for ln in merged if not ln.table), None)
    if (first is not None and first in headings and big_sizes and first.size == big_sizes[0]
            and sum(1 for h in headings if h.size == first.size) == 1):
        title = first.text
        big_sizes = big_sizes[1:]
    to_md = {size: "#" * min(2 + i, 4) for i, size in enumerate(big_sizes)}
    bold_md = "#" * min(2 + len(big_sizes), 4) if big_sizes else "##"

    out: List[str] = []
    para: List[str] = []
    last: Optional[_Line] = None

    def flush():
        if para:
            text = para[0]
            for piece in para[1:]:
                if text.endswith("-") and piece[:1].islower():
                    text = text[:-1] + piece                    # "pay-" + "ment"
                else:
                    text = f"{text} {piece}"
            out.extend([text] if re.match(r"(-|\d{1,2}\.) ", text) else ["", text, ""])
            para.clear()

    for ln in merged:
        if ln is first and title:
            last = ln
            continue
        if ln.table:
            flush()
            out += [""] + ln.table + [""]
            last = ln
            continue
        if ln in headings:
            flush()
            out += ["", f"{to_md.get(ln.size, bold_md) if big(ln) else bold_md} {ln.text.rstrip(':')}", ""]
            last = ln
            continue
        bullet = BULLET.match(ln.text)
        new_page = last is not None and last.page != ln.page
        gap = (ln.top - last.bottom) if (last is not None and not new_page and not last.table) else 0
        starts_new = (bullet is not None or last is None or last.table or last in headings
                      or gap > max(ln.size, 6) * 0.9
                      or (new_page and para and para[-1][-1:] in ".!?:" and not ln.text[:1].islower()))
        if starts_new:
            flush()
            if bullet:
                marker = f"{bullet.group('num')}." if bullet.group("num") else "-"
                para.append(f"{marker} {ln.text[bullet.end():]}")
            else:
                para.append(ln.text)
        else:
            para.append(ln.text)
        last = ln
    flush()
    return title, "\n".join(out)
