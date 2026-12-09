"""The RAG tool: lets an agent look up the business's own documents before answering."""
from typing import Annotated, Any, Dict, Optional

from langchain_core.tools import InjectedToolArg, tool

from app.business.knowledge import knowledge_for
from app.config import get_settings

NO_RESULTS_NOTE = ("No relevant documents found. Do not guess: tell the customer you don't have that "
                   "information and offer to connect them with a human agent.")


@tool
def search_knowledge_base(query: str, business_id: Annotated[Optional[str], InjectedToolArg] = None) -> Dict[str, Any]:
    """Search the company's help documents: prices and plans, payments and refunds, orders and cancellations,
    delivery, returns, account and security help, troubleshooting, privacy and FAQs. Use a short, specific
    query such as 'refund annual plan' or 'delivery time Lahore'. One search is usually enough; search again
    only with clearly different words, and if the results still don't answer the question, say so instead of
    searching more."""
    # business_id comes from the signed-in customer (filled by the tool executor), so a customer can only
    # ever search their own business's documents.
    results = knowledge_for(business_id).search(query, k=get_settings().retrieval_top_k)
    if not results:
        return {"results": [], "note": NO_RESULTS_NOTE}
    return {
        "results": [
            {
                "source": r.chunk.header,
                "chunk_id": r.chunk.chunk_id,
                "score": round(r.score, 2),
                "text": r.chunk.text,
            }
            for r in results
        ]
    }
