"""Each business's own help documents, kept in the database, and a search index per business.

Owners add, edit and delete documents (and word rules, see app/business/words.py) in the setup panel.
Every change bumps the business's `knowledge_version`; the next search notices the new number and rebuilds
that business's index (also in other server processes, since the number lives in the database).
"""
import re
import threading
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from app.config import get_settings
from app.database.connection import session_scope
from app.database.models import Business, KnowledgeDoc, SearchWord, utcnow_naive
from app.rag.documents import Document, clean_text, load_documents, parse_frontmatter
from app.rag.knowledge_base import KnowledgeBase
from app.rag.synonyms import WordRule

MAX_DOC_CHARS = 100_000        # about 15,000 words; split bigger manuals into several documents
MAX_DOCS_PER_BUSINESS = 200
MAX_TITLE_CHARS = 120
STALE_AFTER_DAYS = 90          # flagged in the setup panel: prices and policies drift
SUGGESTED_CATEGORIES = ("general", "orders", "delivery", "returns", "billing", "products", "account",
                        "technical", "policies")


class KnowledgeError(ValueError):
    """Bad input from the owner (empty document, too long, too many)."""


class DocNotFound(LookupError):
    pass


@dataclass(frozen=True)
class DocSummary:
    doc_id: str
    title: str
    category: str
    source: str
    words: int
    updated_at: Optional[str]
    updated_by: Optional[str]
    stale: bool


def _iso(dt) -> Optional[str]:
    return dt.isoformat() + "Z" if dt else None


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:60].strip("-")
    return slug or "document"


def _category(value: Optional[str]) -> str:
    cat = re.sub(r"[^a-z0-9-]+", "-", (value or "general").strip().lower()).strip("-")[:30]
    return cat or "general"


def _summary(d: KnowledgeDoc, now) -> dict:
    return {"doc_id": d.doc_id, "title": d.title, "category": d.category, "source": d.source,
            "words": len(d.body.split()), "updated_at": _iso(d.updated_at), "updated_by": d.updated_by,
            "stale": bool(d.updated_at and now - d.updated_at > timedelta(days=STALE_AFTER_DAYS))}


def bump(session, business_id: str) -> None:
    """Note that the business's documents or word rules changed, so its search index is rebuilt."""
    b = session.get(Business, business_id)
    b.knowledge_version = max(b.knowledge_version or 0, 0) + 1
    b.updated_at = utcnow_naive()


# ---------- reading ----------

def list_docs(business_id: str) -> List[dict]:
    now = utcnow_naive()
    with session_scope() as s:
        rows = (s.query(KnowledgeDoc).filter(KnowledgeDoc.business_id == business_id)
                .order_by(KnowledgeDoc.category, KnowledgeDoc.title).all())
        return [_summary(d, now) for d in rows]


def get_doc(business_id: str, doc_id: str) -> dict:
    with session_scope() as s:
        d = (s.query(KnowledgeDoc)
             .filter(KnowledgeDoc.business_id == business_id, KnowledgeDoc.doc_id == doc_id).first())
        if d is None:
            raise DocNotFound("Document not found.")
        return {**_summary(d, utcnow_naive()), "body": d.body}


def documents_for(business_id: str) -> List[Document]:
    """The business's documents in the form the chunker reads."""
    with session_scope() as s:
        rows = (s.query(KnowledgeDoc).filter(KnowledgeDoc.business_id == business_id)
                .order_by(KnowledgeDoc.doc_id).all())
        return [Document(doc_id=d.doc_id, title=d.title, category=d.category,
                         updated=d.updated_at.date().isoformat() if d.updated_at else None,
                         text=d.body, source=d.source) for d in rows]


def rules_for(business_id: str) -> List[WordRule]:
    """The owner's word rules, in the form the search reads."""
    with session_scope() as s:
        rows = (s.query(SearchWord).filter(SearchWord.business_id == business_id)
                .order_by(SearchWord.document_words).all())
        return [WordRule(customer=tuple(w for w in r.customer_words.split("\n") if w), document=r.document_words)
                for r in rows]


# ---------- changing ----------

def _title_from_file(source: str) -> str:
    stem = Path(source or "").stem
    return re.sub(r"[-_]+", " ", stem).strip().capitalize() if stem else ""


def _prepare(title: str, body: str, category: Optional[str], source: str = "editor") -> Tuple[str, str, str]:
    """Clean an owner's document. A pasted or uploaded markdown file may carry a `---` header with title and
    category; the fields the owner typed win over it. Last resort for the title: the file's name."""
    meta, text = parse_frontmatter((body or "").lstrip("﻿"))
    text = clean_text(text)
    if not text:
        raise KnowledgeError("The document is empty. Paste or upload some text.")
    if len(text) > MAX_DOC_CHARS:
        raise KnowledgeError(f"The document is too long ({len(text):,} characters). Keep each one under "
                             f"{MAX_DOC_CHARS:,} characters by splitting it into several documents.")
    title = " ".join((title or meta.get("title") or "").split())
    if not title:
        heading = re.search(r"^#\s+(.+)$", text, flags=re.MULTILINE)
        title = heading.group(1).strip() if heading else ""
    if not title and source != "editor":
        title = _title_from_file(source)
    if not title:
        raise KnowledgeError("Give the document a title.")
    if len(title) > MAX_TITLE_CHARS:
        raise KnowledgeError(f"Keep the title under {MAX_TITLE_CHARS} characters.")
    return title, text, _category(category or meta.get("category"))


def save_doc(business_id: str, title: str, body: str, category: Optional[str] = None,
             doc_id: Optional[str] = None, source: str = "editor", author: Optional[str] = None) -> dict:
    """Create a document (doc_id None) or replace one. Returns its summary."""
    title, text, category = _prepare(title, body, category, source)
    now = utcnow_naive()
    with session_scope() as s:
        if doc_id:
            d = (s.query(KnowledgeDoc)
                 .filter(KnowledgeDoc.business_id == business_id, KnowledgeDoc.doc_id == doc_id).first())
            if d is None:
                raise DocNotFound("Document not found.")
            d.title, d.body, d.category, d.updated_at, d.updated_by = title, text, category, now, author
            if source != "editor":
                d.source = source[:200]
        else:
            count = s.query(KnowledgeDoc).filter(KnowledgeDoc.business_id == business_id).count()
            if count >= MAX_DOCS_PER_BUSINESS:
                raise KnowledgeError(f"You already have {MAX_DOCS_PER_BUSINESS} documents. Delete or merge some first.")
            taken = {x for (x,) in s.query(KnowledgeDoc.doc_id).filter(KnowledgeDoc.business_id == business_id)}
            base = _slug(title)
            new_id, n = base, 2
            while new_id in taken:
                new_id, n = f"{base}-{n}", n + 1
            d = KnowledgeDoc(business_id=business_id, doc_id=new_id, title=title, category=category, body=text,
                             source=source[:200], created_at=now, updated_at=now, updated_by=author)
            s.add(d)
        bump(s, business_id)
        s.flush()
        return _summary(d, now)


def delete_doc(business_id: str, doc_id: str) -> None:
    with session_scope() as s:
        d = (s.query(KnowledgeDoc)
             .filter(KnowledgeDoc.business_id == business_id, KnowledgeDoc.doc_id == doc_id).first())
        if d is None:
            raise DocNotFound("Document not found.")
        s.delete(d)
        bump(s, business_id)


def import_folder(business_id: str, folder: Path, author: str = "starter documents") -> int:
    """Copy every .md/.txt file in `folder` into the business's documents (same file = same document,
    replaced). Returns how many were imported."""
    docs = load_documents(folder)
    now = utcnow_naive()
    with session_scope() as s:
        existing = {d.doc_id: d for d in s.query(KnowledgeDoc).filter(KnowledgeDoc.business_id == business_id)}
        for doc in docs:
            d = existing.get(doc.doc_id)
            if d is None:
                s.add(KnowledgeDoc(business_id=business_id, doc_id=doc.doc_id, title=doc.title,
                                   category=doc.category, body=doc.text, source=doc.source,
                                   created_at=now, updated_at=now, updated_by=author))
            else:
                d.title, d.category, d.body, d.source, d.updated_at, d.updated_by = (
                    doc.title, doc.category, doc.text, doc.source, now, author)
        bump(s, business_id)
    return len(docs)


def import_pending_folders(folder: Optional[Path] = None) -> List[str]:
    """Businesses carried over from an older database wait for their documents (knowledge_version -1):
    import KNOWLEDGE_DIR into them. Returns the business names done."""
    from app.database.migrations import IMPORT_KNOWLEDGE_FOLDER
    folder = folder or get_settings().knowledge_dir
    with session_scope() as s:
        waiting = [(b.id, b.name) for b in s.query(Business).filter(Business.knowledge_version == IMPORT_KNOWLEDGE_FOLDER)]
    done = []
    for business_id, name in waiting:
        try:
            import_folder(business_id, folder)
            done.append(name)
        except FileNotFoundError:
            with session_scope() as s:            # nothing to import; stop waiting for it
                s.get(Business, business_id).knowledge_version = 0
    return done


# ---------- search index per business ----------

_cache: Dict[str, Tuple[int, KnowledgeBase]] = {}
_lock = threading.Lock()
MAX_CACHED_INDEXES = 256   # busiest businesses stay in memory; others are rebuilt on their next search


def knowledge_for(business_id: Optional[str]) -> KnowledgeBase:
    """The business's search index, rebuilt only when its documents changed."""
    if not business_id:
        return KnowledgeBase([])
    with session_scope() as s:
        b = s.get(Business, business_id)
        version = b.knowledge_version if b is not None else 0
    with _lock:
        cached = _cache.pop(business_id, None)
        if cached and cached[0] == version:
            _cache[business_id] = cached          # re-insert: most recently used last
            return cached[1]
    settings = get_settings()
    from app.rag.chunking import chunk_documents
    kb = KnowledgeBase(chunk_documents(documents_for(business_id), settings.chunk_max_chars, settings.chunk_overlap),
                       rules_for(business_id))
    with _lock:
        _cache[business_id] = (version, kb)
        while len(_cache) > MAX_CACHED_INDEXES:
            _cache.pop(next(iter(_cache)))       # least recently used
    return kb


def clear_cache() -> None:
    with _lock:
        _cache.clear()
