"""Words customers use that a business's documents don't, and how the owner fixes them.

The assistant searches documents by their words, so "car" never finds a page that says "vehicle", and
"gari" finds nothing at all. Two things help the owner:

- Word rules: "when customers say car, gari or automobile, also search for vehicle". They apply to every
  search, the assistant's and the setup panel's "Test a question". Matching uses word stems, so "cars"
  matches a rule for "car", and a short phrase like "kab milega" matches inside a longer question.
- Missed searches: every search the assistant makes for a customer that finds nothing is counted here, so
  the owner sees what customers asked about in words the documents don't use, and can add a rule or a
  document. A missed search disappears from the list once a rule or a new document makes it find something.

Missed searches hold the assistant's search words only (not the customer's message), are never linked to a
customer, and have email addresses and long numbers masked.
"""
import logging
import re
from collections import defaultdict
from datetime import timedelta
from typing import Dict, List, Optional, Sequence, Tuple, Union

from sqlalchemy.exc import IntegrityError

from app.business.knowledge import bump, knowledge_for
from app.database.connection import session_scope
from app.database.models import MissedSearch, SearchWord, utcnow_naive
from app.rag.bm25 import tokenize
from app.rag.synonyms import QUERY_SYNONYMS

logger = logging.getLogger(__name__)

MAX_RULES = 300                 # per business
MAX_WORDS_PER_RULE = 30
MAX_PHRASE_WORDS = 4            # "kab tak milega" is fine; a whole sentence isn't a word
MAX_PHRASE_CHARS = 40
MAX_DOCUMENT_WORDS = 6
MAX_DOCUMENT_CHARS = 60
MAX_QUERY_CHARS = 200
MAX_MISSES_KEPT = 500           # per business; the oldest go first
MISSED_DAYS = 90                # the list shows searches missed in the last 90 days
MISSED_SHOWN = 100

_SPLIT = re.compile(r"[,;\n\r،]+")
_LATIN_WORD = re.compile(r"[a-z0-9]+")
_EMAIL = re.compile(r"\S+@\S+")
_LONG_NUMBER = re.compile(r"\d[\d\s-]{4,}\d")


class WordError(ValueError):
    """Bad input from the owner (empty, too long, a word search ignores)."""


class RuleNotFound(LookupError):
    pass


# ---------- word rules ----------

def _clean(text: str, what: str, max_words: int, max_chars: int) -> str:
    """Lowercase words separated by single spaces, the way search sees them: "Cash-on-Delivery" ->
    "cash on delivery". Refuses what search can't use."""
    text = (text or "").strip()
    if re.search(r"[^\x00-\x7f]", text) and not _LATIN_WORD.search(text.lower()):
        raise WordError(f'Type "{text}" in English or Roman Urdu letters. Searches in Urdu script '
                        "aren't supported yet.")
    words = _LATIN_WORD.findall(text.lower())
    phrase = " ".join(words)
    if not phrase:
        raise WordError(f"Type the {what}.")
    if len(words) > max_words or len(phrase) > max_chars:
        raise WordError(f'"{phrase}" is too long. Use a word or a short phrase (up to {max_words} words).')
    if not tokenize(phrase):
        raise WordError(f'"{phrase}" is too common a word to search for. Use a more specific word.')
    return phrase


def split_words(text: Union[str, Sequence[str]]) -> List[str]:
    """ "car, Gari; automobile" -> ["car", "gari", "automobile"] (empty pieces dropped, repeats removed)."""
    pieces = _SPLIT.split(text) if isinstance(text, str) else list(text)
    out: List[str] = []
    for piece in pieces:
        if not piece.strip():
            continue
        phrase = _clean(piece, "word customers use", MAX_PHRASE_WORDS, MAX_PHRASE_CHARS)
        if phrase not in out:
            out.append(phrase)
    return out


def _out(row: SearchWord, kb) -> dict:
    return {"id": row.id, "customer_words": [w for w in row.customer_words.split("\n") if w],
            "document_words": row.document_words, "in_documents": kb.uses(row.document_words),
            "updated_at": row.updated_at.isoformat() + "Z" if row.updated_at else None,
            "updated_by": row.updated_by}


def built_in() -> List[Tuple[str, str]]:
    """The synonyms every business gets, grouped: [("yearly, year", "annual"), ...]."""
    groups: Dict[str, List[str]] = defaultdict(list)
    for customer, document in QUERY_SYNONYMS.items():
        groups[document].append(customer)
    return sorted((", ".join(words), document) for document, words in groups.items())


def list_rules(business_id: str) -> List[dict]:
    kb = knowledge_for(business_id)
    with session_scope() as s:
        rows = (s.query(SearchWord).filter(SearchWord.business_id == business_id)
                .order_by(SearchWord.document_words).all())
        return [_out(r, kb) for r in rows]


def _join(words: List[str]) -> str:
    quoted = [f'"{w}"' for w in words]
    return quoted[0] if len(quoted) == 1 else ", ".join(quoted[:-1]) + " or " + quoted[-1]


def save_rule(business_id: str, customer_words: Union[str, Sequence[str]], document_words: str,
              rule_id: Optional[int] = None, author: Optional[str] = None) -> Tuple[dict, bool, str]:
    """Add a rule (rule_id None) or replace one. A new rule for a document word that already has a rule is
    merged into it. Returns (the rule, merged, a sentence for the owner)."""
    document = _clean(document_words, "word your documents use", MAX_DOCUMENT_WORDS, MAX_DOCUMENT_CHARS)
    same = set(tokenize(document))
    customer = [w for w in split_words(customer_words) if set(tokenize(w)) != same]
    if not customer:
        if split_words(customer_words):
            raise WordError(f'"{document}" is already the word your documents use. Type the other words '
                            "customers use for it.")
        raise WordError("Type at least one word customers use.")
    now = utcnow_naive()
    merged = False
    with session_scope() as s:
        mine = s.query(SearchWord).filter(SearchWord.business_id == business_id)
        # "Vehicles" and "vehicle" are the same document word: search sees the same stem.
        same_doc = next((r for r in mine.all() if tokenize(r.document_words) == tokenize(document)), None)
        if rule_id is None:
            if same_doc is not None:
                current = [w for w in same_doc.customer_words.split("\n") if w]
                new = [w for w in customer if w not in current]
                customer, row, merged = current + new, same_doc, True
                document = same_doc.document_words
            elif mine.count() >= MAX_RULES:
                raise WordError(f"You already have {MAX_RULES} word rules. Remove some you don't need first.")
            else:
                row = SearchWord(business_id=business_id, document_words=document, created_at=now)
                s.add(row)
        else:
            row = mine.filter(SearchWord.id == rule_id).first()
            if row is None:
                raise RuleNotFound("That word rule doesn't exist any more.")
            if same_doc is not None and same_doc.id != row.id:
                raise WordError(f'You already have a rule for "{document}". Add these words to that one.')
            row.document_words = document
        if len(customer) > MAX_WORDS_PER_RULE:
            raise WordError(f"Keep each rule under {MAX_WORDS_PER_RULE} words. Start a new rule for a different "
                            "word your documents use.")
        row.customer_words = "\n".join(customer)
        row.updated_at, row.updated_by = now, author
        bump(s, business_id)
        s.flush()
        rule_id = row.id
    rule = next(r for r in list_rules(business_id) if r["id"] == rule_id)
    if merged:
        note = f'Added to your rule for "{document}".'
    else:
        note = f'Saved. Searches with {_join(customer)} now also look for "{document}".'
    if not rule["in_documents"]:
        note += f' Your documents don\'t use "{document}" yet, so this finds nothing until a document does.'
    return rule, merged, note


def delete_rule(business_id: str, rule_id: int) -> None:
    with session_scope() as s:
        row = (s.query(SearchWord)
               .filter(SearchWord.business_id == business_id, SearchWord.id == rule_id).first())
        if row is None:
            raise RuleNotFound("That word rule doesn't exist any more.")
        s.delete(row)
        bump(s, business_id)


# ---------- missed searches ----------

def mask(query: str) -> str:
    """The search text as stored: lowercase, one space between words, emails and long numbers hidden."""
    q = _EMAIL.sub("***@***", query or "")
    q = _LONG_NUMBER.sub("***", q)
    return " ".join(q.lower().split())[:MAX_QUERY_CHARS].strip()


def record_miss(business_id: Optional[str], query: str) -> None:
    """Count a search that found nothing. Never raises: a failure here must not break the chat."""
    q = mask(query)
    if not business_id or not tokenize(q):
        return
    now = utcnow_naive()
    for _ in range(2):           # two chats missing the same new search at once: the second one counts it
        try:
            with session_scope() as s:
                row = (s.query(MissedSearch)
                       .filter(MissedSearch.business_id == business_id, MissedSearch.query == q).first())
                if row is not None:
                    row.times, row.last_seen = (row.times or 0) + 1, now
                    return
                s.add(MissedSearch(business_id=business_id, query=q, times=1, first_seen=now, last_seen=now))
                s.flush()
                _trim(s, business_id)
            return
        except IntegrityError:
            continue
        except Exception:   # noqa: BLE001 - logged and ignored on purpose
            logger.warning("Could not record a missed search for %s", business_id, exc_info=True)
            return


def _trim(s, business_id: str) -> None:
    old = [i for (i,) in (s.query(MissedSearch.id).filter(MissedSearch.business_id == business_id)
                          .order_by(MissedSearch.last_seen.desc(), MissedSearch.id.desc())
                          .offset(MAX_MISSES_KEPT).all())]
    if old:
        s.query(MissedSearch).filter(MissedSearch.id.in_(old)).delete(synchronize_session=False)


def missed(business_id: str) -> List[dict]:
    """Searches from the last MISSED_DAYS that still find nothing, most frequent first, with the words the
    documents don't use."""
    cutoff = utcnow_naive() - timedelta(days=MISSED_DAYS)
    with session_scope() as s:
        rows = [(r.id, r.query, r.times, r.first_seen, r.last_seen) for r in
                s.query(MissedSearch).filter(MissedSearch.business_id == business_id,
                                             MissedSearch.dismissed_at.is_(None),
                                             MissedSearch.last_seen >= cutoff)
                .order_by(MissedSearch.last_seen.desc()).limit(MAX_MISSES_KEPT)]
    kb = knowledge_for(business_id)
    out = []
    for miss_id, query, times, first_seen, last_seen in rows:
        found = kb.lookup(query, k=1)
        if found.results or not found.words.unknown:
            continue                       # fixed by a word rule or a new document
        out.append({"id": miss_id, "query": query, "times": times, "words": found.words.unknown,
                    "first_seen": first_seen.isoformat() + "Z" if first_seen else None,
                    "last_seen": last_seen.isoformat() + "Z" if last_seen else None})
    out.sort(key=lambda m: m["times"], reverse=True)    # stable: newest first among equal counts
    return out[:MISSED_SHOWN]


def open_count(business_id: str) -> int:
    return len(missed(business_id))


def dismiss(business_id: str, miss_id: int) -> None:
    with session_scope() as s:
        row = (s.query(MissedSearch)
               .filter(MissedSearch.business_id == business_id, MissedSearch.id == miss_id).first())
        if row is None:
            raise RuleNotFound("That search isn't on the list any more.")
        row.dismissed_at = utcnow_naive()


def dismiss_all(business_id: str) -> int:
    with session_scope() as s:
        return (s.query(MissedSearch)
                .filter(MissedSearch.business_id == business_id, MissedSearch.dismissed_at.is_(None))
                .update({MissedSearch.dismissed_at: utcnow_naive()}, synchronize_session=False))
