"""The RAG tool: lets an agent look up the business's own documents before answering."""
from typing import Annotated, Any, Dict, Optional

from langchain_core.tools import InjectedToolArg, tool

from app.business import words
from app.business.knowledge import knowledge_for
from app.config import get_settings

NO_RESULTS_NOTE = ("Nothing found: the documents don't use these words. If this was your first search for this "
                   "question, search once more with other words for the same thing (a more common or more "
                   "formal word, or the English word for an Urdu one). Do not guess: if the documents still "
                   "don't answer it, tell the customer you don't have that information and offer to connect them "
                   "with a human agent.")


@tool
def search_knowledge_base(query: str, business_id: Annotated[Optional[str], InjectedToolArg] = None) -> Dict[str, Any]:
    """Search the company's help documents: prices and plans, payments and refunds, orders and cancellations,
    delivery, returns, account and security help, troubleshooting, privacy and FAQs. The search matches words,
    so write a short query with the words such documents usually use, and when the customer's word is informal
    or not English, add the usual English word too: for 'meri gari kab aayegi' search 'car vehicle delivery
    time'; for 'refund annual plan' just that. If nothing is found, search once more with different words; if
    the results still don't answer the question, say so instead of searching more."""
    # business_id comes from the signed-in customer (filled by the tool executor), so a customer can only
    # ever search their own business's documents.
    found = knowledge_for(business_id).lookup(query, k=get_settings().retrieval_top_k)
    if not found.results:
        words.record_miss(business_id, query)       # shown to the owner in the setup panel
        out: Dict[str, Any] = {"results": [], "note": NO_RESULTS_NOTE}
        if found.words.unknown:
            out["words_not_in_documents"] = found.words.unknown
        return out
    return {
        "results": [
            {
                "source": r.chunk.header,
                "chunk_id": r.chunk.chunk_id,
                "score": round(r.score, 2),
                "text": r.chunk.text,
            }
            for r in found.results
        ]
    }
