"""Step 4: the search API the agents use. Built once at startup from the knowledge folder."""
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from app.config import get_settings
from app.rag.bm25 import BM25Index, content_words, stem, tokenize
from app.rag.chunking import Chunk, chunk_documents
from app.rag.documents import load_documents
from app.rag.synonyms import QUERY_SYNONYMS, WordRule

HEADER_WEIGHT = 2  # words in "Title > Section" count double: headings say what a chunk is about


@dataclass(frozen=True)
class SearchResult:
    chunk: Chunk
    score: float


@dataclass(frozen=True)
class QueryWords:
    """How a query was searched: the stems BM25 looked for, the words added for customers' words, and the
    customer's words that neither the documents nor any word rule cover (what an owner may want to fix)."""
    tokens: List[str]
    added: List[Tuple[str, str]] = field(default_factory=list)   # (customer's word, what was searched too)
    unknown: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class Lookup:
    results: List[SearchResult]
    words: QueryWords


def _is_id_like(word: str) -> bool:
    """Order numbers, amounts, phone numbers: never words an owner should 'fix'."""
    return any(ch.isdigit() for ch in word) or len(word) < 2


class KnowledgeBase:
    def __init__(self, chunks: List[Chunk], rules: Sequence[WordRule] = ()):
        self.chunks = chunks
        self.doc_ids = sorted({c.doc_id for c in chunks})
        self.index = BM25Index([tokenize(c.header) * HEADER_WEIGHT + tokenize(c.text) for c in chunks])
        self.rules = list(rules)
        # Each customer phrase as stems, with what it adds. Matched against the query's stems, so "cars" and
        # "Car" match a rule for "car", and "kab milega" matches inside "mera order kab milega".
        self._phrases = [(tuple(tokenize(phrase)), rule.document, tokenize(rule.document))
                         for rule in self.rules for phrase in rule.customer]
        self._phrases = [p for p in self._phrases if p[0]]

    @classmethod
    def from_folder(cls, folder: Path, max_chars: int = 1200, overlap: int = 150) -> "KnowledgeBase":
        return cls(chunk_documents(load_documents(folder), max_chars, overlap))

    def uses(self, text: str) -> bool:
        """True if the documents contain at least one of the words in `text`."""
        return any(t in self.index.idf for t in tokenize(text))

    def analyse(self, query: str) -> QueryWords:
        """The words to search for: the query's own, plus built-in synonyms and the business's word rules."""
        words = content_words(query)
        stems = stem(words)
        known = self.index.idf
        covered = [s in known for s in stems]
        extra: List[str] = []
        added: List[Tuple[str, str]] = []

        def add(i: int, j: int, text: str) -> None:
            extra.append(text)
            pair = (" ".join(words[i:j]), text)
            if pair not in added:
                added.append(pair)
            if any(t in known for t in tokenize(text)):
                covered[i:j] = [True] * (j - i)

        for i, w in enumerate(words):
            if w in QUERY_SYNONYMS:
                add(i, i + 1, QUERY_SYNONYMS[w])
        for phrase, document, _ in self._phrases:
            n = len(phrase)
            for start in range(len(stems) - n + 1):
                if tuple(stems[start:start + n]) == phrase:
                    add(start, start + n, document)
        unknown = []
        for w, ok in zip(words, covered):
            if not ok and not _is_id_like(w) and w not in unknown:
                unknown.append(w)
        return QueryWords(tokens=stems + tokenize(" ".join(extra)), added=added, unknown=unknown)

    def lookup(self, query: str, k: int = 4, category: Optional[str] = None,
               min_relative_score: float = 0.2) -> Lookup:
        """Top-k chunks for the query, and how its words were searched. Chunks scoring under 20% of the best
        match are dropped as noise."""
        words = self.analyse(query)
        if not words.tokens or not self.chunks:
            return Lookup([], words)
        ranked = sorted(
            (SearchResult(chunk, score) for chunk, score in zip(self.chunks, self.index.scores(words.tokens))
             if score > 0 and (category is None or chunk.category == category)),
            key=lambda r: r.score, reverse=True,
        )
        if not ranked:
            return Lookup([], words)
        cutoff = ranked[0].score * min_relative_score
        return Lookup([r for r in ranked[:k] if r.score >= cutoff], words)

    def search(self, query: str, k: int = 4, category: Optional[str] = None,
               min_relative_score: float = 0.2) -> List[SearchResult]:
        return self.lookup(query, k, category, min_relative_score).results


def tokenize_query(text: str) -> List[str]:
    """The stems searched for `text` with only the built-in synonyms (yearly -> annual)."""
    extra = " ".join(QUERY_SYNONYMS[w] for w in content_words(text) if w in QUERY_SYNONYMS)
    return tokenize(f"{text} {extra}")


@lru_cache(maxsize=1)
def get_knowledge_base() -> KnowledgeBase:
    s = get_settings()
    return KnowledgeBase.from_folder(s.knowledge_dir, s.chunk_max_chars, s.chunk_overlap)
