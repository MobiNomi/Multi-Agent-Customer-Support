"""Customers' words vs the documents' words: owner word rules ("car, gari -> vehicle"), the assistant searching
again with other words, and the list of searches that found nothing."""
import json
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, ToolMessage

from app import privacy
from app.business import knowledge, words
from app.database import connection
from app.database.connection import session_scope
from app.database.models import Business, MissedSearch, SearchWord, utcnow_naive
from app.database.seed import STORE_ID, ensure_demo_words
from app.main import app
from app.rag.chunking import chunk_documents
from app.rag.documents import Document
from app.rag.knowledge_base import KnowledgeBase
from app.rag.synonyms import WordRule
from app.tools.knowledge_tools import search_knowledge_base
from tests.fakes import tool_call
from tests.helpers import DEMO_PASSWORD

ACME = "BIZ-1001"
USMAN = "owner@neelthreads.example"     # Neel Threads owner
HINA = "staff@acmecloud.example"        # AcmeCloud owner

CAR_DOCS = [
    Document(doc_id="delivery", title="Delivery", category="delivery", source="t", updated=None,
             text="## Vehicle delivery\nWe deliver every vehicle to your door within 3 working days. Bikes take 1 day."),
    Document(doc_id="payments", title="Payments", category="billing", source="t", updated=None,
             text="## Paying for your order\nYou can pay by card, JazzCash or cash on delivery."),
]


def car_kb(*rules):
    return KnowledgeBase(chunk_documents(CAR_DOCS), rules)


def sections(results):
    return [r.chunk.section for r in results]


# ---------- the search itself ----------

def test_car_finds_nothing_until_a_word_rule_says_it_means_vehicle():
    plain = car_kb()
    assert plain.search("how long until my car arrives") == []
    assert plain.analyse("how long until my car arrives").unknown == ["long", "until", "car", "arrives"]

    kb = car_kb(WordRule(("car", "gari", "automobile"), "vehicle"))
    for question in ("how long until my car arrives", "gari kab aayegi", "when will my automobile come",
                     "Do you deliver CARS?"):                       # stems: "cars" matches the rule for "car"
        assert sections(kb.search(question))[0] == "Vehicle delivery", question
    words_ = kb.analyse("how long until my car arrives")
    assert ("car", "vehicle") in words_.added and "car" not in words_.unknown


def test_phrases_match_only_as_written_and_numbers_are_never_unknown_words():
    kb = car_kb(WordRule(("kab milega",), "delivery"))
    assert ("kab milega", "delivery") in kb.analyse("mera order kab milega?").added
    assert kb.analyse("kab order milega").added == []                # the words aren't next to each other
    assert kb.analyse("ORD-1034 status 03001234567").unknown == ["ord", "status"]


def test_a_rule_to_a_word_the_documents_dont_use_doesnt_count_as_a_fix():
    kb = car_kb(WordRule(("car",), "automobile"))
    assert kb.search("car") == [] and kb.analyse("car").unknown == ["car"]
    assert not kb.uses("automobile") and kb.uses("Vehicles")


def test_built_in_synonyms_still_apply_alongside_owner_rules():
    kb = car_kb(WordRule(("gari",), "vehicle"))
    added = kb.analyse("gari payment").added
    assert ("gari", "vehicle") in added
    assert kb.analyse("paying for gari").added == [("paying", "payment"), ("gari", "vehicle")]


# ---------- saving word rules ----------

def test_owner_rules_are_cleaned_merged_and_used_by_that_business_only():
    rule, merged, note = words.save_rule(STORE_ID, "Car, GARI; car\nautomobile", "  Vehicle ", author="Usman")
    assert rule["customer_words"] == ["car", "gari", "automobile"] and rule["document_words"] == "vehicle"
    assert not merged and not rule["in_documents"]
    assert '"car", "gari" or "automobile"' in note and "Your documents don't use \"vehicle\" yet" in note

    rule2, merged, note = words.save_rule(STORE_ID, "gaari, gari", "Vehicles")      # same stem: same rule
    assert merged and rule2["id"] == rule["id"] and rule2["customer_words"] == ["car", "gari", "automobile", "gaari"]
    assert note.startswith('Added to your rule for "vehicle".')

    # Search follows straight away (the business's index is rebuilt), for this business only.
    knowledge.save_doc(STORE_ID, "Bikes", "## Vehicle delivery\nEvery vehicle reaches you in a week.")
    assert knowledge.knowledge_for(STORE_ID).search("gaari kab milegi")[0].chunk.section == "Vehicle delivery"
    assert all(r.chunk.section != "Vehicle delivery" for r in knowledge.knowledge_for(ACME).search("car vehicle"))
    assert [r["in_documents"] for r in words.list_rules(STORE_ID) if r["document_words"] == "vehicle"] == [True]
    assert words.list_rules(ACME) == []


@pytest.mark.parametrize("customer, document, message", [
    ("", "vehicle", "Type at least one word customers use."),
    (" , ;", "vehicle", "Type at least one word customers use."),
    ("car", "", "Type the word your documents use."),
    ("the", "vehicle", "too common"),
    ("car", "the", "too common"),
    ("one two three four five", "vehicle", "too long"),
    ("گاڑی", "vehicle", "Urdu script"),
    ("vehicles, Vehicle", "vehicle", "already the word your documents use"),
])
def test_rules_that_cant_work_are_refused_with_a_reason(customer, document, message):
    with pytest.raises(words.WordError, match=message):
        words.save_rule(STORE_ID, customer, document)


def test_editing_a_rule_and_the_limits():
    rule, _, _ = words.save_rule(STORE_ID, "car", "vehicle")
    other, _, _ = words.save_rule(STORE_ID, "bike", "motorcycle")
    edited, merged, _ = words.save_rule(STORE_ID, "car, gari", "vehicle", rule_id=rule["id"])
    assert edited["customer_words"] == ["car", "gari"] and not merged
    with pytest.raises(words.WordError, match='already have a rule for "vehicle"'):
        words.save_rule(STORE_ID, "bike", "vehicle", rule_id=other["id"])
    with pytest.raises(words.RuleNotFound):
        words.save_rule(ACME, "car", "vehicle", rule_id=rule["id"])      # another business's rule
    with pytest.raises(words.WordError, match="under 30 words"):
        words.save_rule(STORE_ID, ", ".join(f"word{chr(97 + i // 26)}{chr(97 + i % 26)}" for i in range(31)), "vehicle")


def test_too_many_rules(monkeypatch):
    monkeypatch.setattr(words, "MAX_RULES", 6)       # the demo store starts with 5
    words.save_rule(STORE_ID, "car", "vehicle")
    with pytest.raises(words.WordError, match="already have 6 word rules"):
        words.save_rule(STORE_ID, "bike", "motorcycle")
    words.save_rule(STORE_ID, "gari", "vehicle")       # adding to an existing rule is still fine


# ---------- the demo store ----------

def test_the_demo_store_has_example_rules_that_find_roman_urdu_questions():
    rules = {r["document_words"]: r["customer_words"] for r in words.list_rules(STORE_ID)}
    assert rules["refund"] == ["paise wapas", "paisay wapas"] and "naap" in rules["size chart"]
    kb = knowledge.knowledge_for(STORE_ID)
    assert kb.search("paise wapas kab milenge")[0].chunk.section == "Refunds"
    assert kb.search("naap kaise lun")[0].chunk.section == "Size chart"


def test_older_databases_get_the_demo_rules_once_when_the_table_appears():
    with session_scope() as s:
        s.query(SearchWord).delete()
    connection.created_tables.discard("search_words")
    assert ensure_demo_words() is False                 # the table already existed: owner's choice stands
    connection.created_tables.add("search_words")
    assert ensure_demo_words() is True and len(words.list_rules(STORE_ID)) == 5
    assert ensure_demo_words() is False                 # never twice


# ---------- the assistant's search tool ----------

def test_the_tool_asks_for_another_search_and_counts_the_miss():
    out = search_knowledge_base.invoke({"query": "gari kab aayegi", "business_id": STORE_ID})
    assert out["results"] == [] and out["words_not_in_documents"] == ["gari", "kab", "aayegi"]
    assert "search once more with other words" in out["note"] and "Do not guess" in out["note"]
    search_knowledge_base.invoke({"query": "  Gari  KAB aayegi ", "business_id": STORE_ID})
    [miss] = words.missed(STORE_ID)
    assert miss["query"] == "gari kab aayegi" and miss["times"] == 2 and miss["words"] == ["gari", "kab", "aayegi"]
    assert words.missed(ACME) == [] and words.open_count(STORE_ID) == 1


def test_missed_searches_hide_emails_and_long_numbers_and_never_break_the_chat():
    words.record_miss(STORE_ID, "refund for ali@example.com on 0300-1234567 zzz")
    with session_scope() as s:
        assert [m.query for m in s.query(MissedSearch)] == ["refund for ***@*** on *** zzz"]
    words.record_miss(None, "anything")                       # no business: ignored
    words.record_miss(STORE_ID, "the and of")                 # only filler words: ignored
    with session_scope() as s:
        assert s.query(MissedSearch).count() == 1


def test_a_word_rule_or_a_new_document_takes_a_search_off_the_list():
    words.record_miss(STORE_ID, "gari kab aayegi")
    words.record_miss(STORE_ID, "eid hamper")
    assert {m["query"] for m in words.missed(STORE_ID)} == {"gari kab aayegi", "eid hamper"}
    words.save_rule(STORE_ID, "kab aayegi", "delivery times")
    knowledge.save_doc(STORE_ID, "Eid hampers", "## Eid hampers\nEvery Eid hamper is Rs 3,000.")
    assert words.missed(STORE_ID) == []


def test_the_list_keeps_the_newest_500_and_old_ones_are_cleaned_up(monkeypatch):
    monkeypatch.setattr(words, "MAX_MISSES_KEPT", 3)
    for q in ("qqa", "qqb", "qqc", "qqd"):
        words.record_miss(STORE_ID, q)
    with session_scope() as s:
        assert sorted(m.query for m in s.query(MissedSearch)) == ["qqb", "qqc", "qqd"]
        s.query(MissedSearch).filter(MissedSearch.query == "qqb").update(
            {MissedSearch.last_seen: utcnow_naive() - timedelta(days=400)})
    assert [m["query"] for m in words.missed(STORE_ID)] == ["qqd", "qqc"]   # older than 90 days: hidden
    with TestClient(app) as c:                    # the server's start-up clean-up (180 days by default)
        privacy.cleanup(c.app.state.graph.checkpointer, days=180)
    with session_scope() as s:
        assert sorted(m.query for m in s.query(MissedSearch)) == ["qqc", "qqd"]


# ---------- the setup panel ----------

@pytest.fixture
def owner():
    with TestClient(app) as c:
        res = c.post("/api/v1/staff/login", json={"email": USMAN, "password": DEMO_PASSWORD})
        c.headers["Authorization"] = f"Bearer {res.json()['access_token']}"
        yield c


def test_owners_add_fix_and_remove_rules_in_the_setup_panel(owner):
    data = owner.get("/api/v1/setup/words").json()
    assert len(data["rules"]) == 5 and data["max_rules"] == 300
    assert {"customer_words": "money, reimburse, reimbursement", "document_words": "refund"} in data["built_in"]

    test = owner.post("/api/v1/setup/knowledge/search", json={"query": "gari kab aayegi"}).json()
    assert test["results"] == [] and test["unknown_words"] == ["gari", "kab", "aayegi"]
    assert "tell the assistant which word they use" in test["note"]

    res = owner.post("/api/v1/setup/words", json={"customer_words": "kab aayegi, kab aaye gi", "document_words": "delivery times"})
    assert res.status_code == 201, res.text
    saved = res.json()
    assert saved["merged"] is True and "kab aayegi" in saved["rule"]["customer_words"]   # the demo rule for it
    assert saved["rule"]["in_documents"] and saved["rule"]["updated_by"] == "Usman Tariq"

    test = owner.post("/api/v1/setup/knowledge/search", json={"query": "gari kab aayegi"}).json()
    assert test["results"][0]["source"] == "Delivery and shipping > Delivery times"
    assert {"word": "kab aayegi", "added": "delivery times"} in test["also_searched"] and test["unknown_words"] == ["gari"]

    res = owner.post("/api/v1/setup/words", json={"customer_words": "the", "document_words": "delivery"})
    assert res.status_code == 422 and "too common" in res.json()["detail"]

    new = owner.post("/api/v1/setup/words", json={"customer_words": "gari", "document_words": "Vehicle"}).json()
    assert new["merged"] is False and new["rule"]["in_documents"] is False
    assert "don't use \"vehicle\" yet" in new["note"]
    rule_id = new["rule"]["id"]
    res = owner.put(f"/api/v1/setup/words/{rule_id}", json={"customer_words": "gari, gaari", "document_words": "vehicle"})
    assert res.status_code == 200 and res.json()["rule"]["customer_words"] == ["gari", "gaari"]

    hina = owner.post("/api/v1/staff/login", json={"email": HINA, "password": DEMO_PASSWORD}).json()["access_token"]
    other = {"Authorization": f"Bearer {hina}"}
    assert owner.delete(f"/api/v1/setup/words/{rule_id}", headers=other).status_code == 404
    assert owner.put(f"/api/v1/setup/words/{rule_id}", headers=other,
                     json={"customer_words": "x1", "document_words": "y"}).status_code == 404
    assert owner.get("/api/v1/setup/words", headers=other).json()["rules"] == []

    assert owner.delete(f"/api/v1/setup/words/{rule_id}").status_code == 204
    assert owner.delete(f"/api/v1/setup/words/{rule_id}").status_code == 404
    assert len(owner.get("/api/v1/setup/words").json()["rules"]) == 5


def test_a_customers_missed_search_reaches_the_owner_who_fixes_it(owner, fake_llm):
    with TestClient(app) as customer:
        customer.post("/api/v1/auth/login", json={"email": "fatima@example.com", "password": DEMO_PASSWORD,
                                                  "business": "neel-threads"})
        fake_llm.agent_replies = [
            tool_call("search_knowledge_base", {"query": "gari kab aayegi"}, call_id="a"),
            tool_call("search_knowledge_base", {"query": "delivery time"}, call_id="b"),     # the second try
            AIMessage(content="Delivery takes 2 to 5 working days. [Delivery and shipping > Delivery times]"),
        ]
        data = customer.post("/api/v1/chat", json={"message": "meri gari kab aayegi"}).json()
        assert data["sources"] == ["Delivery and shipping > Delivery times"]
        state = app.state.graph.get_state({"configurable": {"thread_id": f"CUS-2001:{data['session_id']}"}})
        first = [json.loads(m.content) for m in state.values["messages"]
                 if isinstance(m, ToolMessage) and m.name == "search_knowledge_base"][0]
        assert first["results"] == [] and first["words_not_in_documents"] == ["gari", "kab", "aayegi"]

    assert owner.get("/api/v1/setup/business").json()["progress"]["missed_searches"] == 1
    [miss] = owner.get("/api/v1/setup/missed").json()["searches"]
    assert miss["query"] == "gari kab aayegi" and miss["times"] == 1 and miss["words"] == ["gari", "kab", "aayegi"]

    # One click in the list: "when customers say kab aayegi, search for delivery times".
    owner.post("/api/v1/setup/words", json={"customer_words": "kab aayegi", "document_words": "delivery times"})
    assert owner.get("/api/v1/setup/missed").json()["searches"] == []
    assert owner.get("/api/v1/setup/business").json()["progress"]["missed_searches"] == 0


def test_owners_dismiss_searches_one_by_one_or_all_at_once(owner):
    for q in ("qqa", "qqb", "qqc"):
        words.record_miss(STORE_ID, q)
    words.record_miss(ACME, "qqz")
    listed = owner.get("/api/v1/setup/missed").json()["searches"]
    assert len(listed) == 3
    assert owner.post(f"/api/v1/setup/missed/{listed[0]['id']}/dismiss").status_code == 204
    assert len(owner.get("/api/v1/setup/missed").json()["searches"]) == 2
    words.record_miss(STORE_ID, listed[0]["query"])          # missed again: stays hidden
    assert len(owner.get("/api/v1/setup/missed").json()["searches"]) == 2
    acme_id = words.missed(ACME)[0]["id"]
    assert owner.post(f"/api/v1/setup/missed/{acme_id}/dismiss").status_code == 404   # not this owner's
    assert owner.post("/api/v1/setup/missed/dismiss-all").status_code == 204
    assert owner.get("/api/v1/setup/missed").json()["searches"] == []
    assert len(words.missed(ACME)) == 1
