"""Query expansion: customers use different words than the documents.

Keyword search only matches words that literally appear in a chunk, so "yearly" never finds "annual" and
"car" never finds "vehicle". Two lists fix that:
- QUERY_SYNONYMS below, built in for every business: when a query contains a word on the left, the words on
  the right are added to the search. Keep it small and general; add a line whenever the eval shows a miss.
- each business's own word rules (WordRule), which owners add in the setup panel: "when customers say car,
  gari or automobile, also search for vehicle". Stored in the search_words table.
"""
from dataclasses import dataclass
from typing import Tuple


@dataclass(frozen=True)
class WordRule:
    customer: Tuple[str, ...]   # words or short phrases customers use: ("car", "gari", "kab milega")
    document: str               # what the documents call it: "vehicle"

QUERY_SYNONYMS = {
    "yearly": "annual",
    "year": "annual",
    "cost": "price",
    "costs": "price",
    "pricing": "price",
    "money": "refund",
    "reimburse": "refund",
    "reimbursement": "refund",
    "billed": "charged",
    "twice": "duplicate",
    "double": "duplicate",
    "reply": "response",
    "replies": "response",
    "respond": "response",
    "pay": "payment",
    "paying": "payment",
    "pkr": "rupees",
    "login": "log",
    "signin": "log",
    "2fa": "two-factor",
    "europe": "eu",
    "european": "eu",
    "unsubscribe": "cancel",
}
