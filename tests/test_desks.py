"""Which desk gets which question. Delivery, tracking and returns go to the orders and billing desk: it is the
one that can look up the customer's own orders. (The live routing checks are in test_live.py.)"""
from fastapi.testclient import TestClient

from app.graph.agents import AGENT_TOOLS, PROMPT_TEMPLATES
from app.graph.router import router_prompt
from app.main import app
from app.tools.db_tools import get_order_payments


def desk_lines(prompt):
    return {line.split(":")[0].strip("- ").split(" ")[0]: line for line in prompt.splitlines() if line.startswith("- ")}


def test_the_router_sends_orders_delivery_and_returns_to_the_orders_and_billing_desk():
    lines = desk_lines(router_prompt("Neel Threads", "Women's clothing, delivered across Pakistan"))
    for words in ("delivery and shipping", "tracking and order status", "when will my order arrive",
                  "returns", "refunds", "cancelling"):
        assert words in lines["billing"], words
    assert "orders and billing desk" in lines["billing"]
    assert "delivery" not in lines["general"] and "policies" not in lines["general"]   # no two desks claim it


def test_the_orders_and_billing_desk_can_check_an_order_and_its_delivery_rules():
    prompt = PROMPT_TEMPLATES["billing_agent"]
    assert prompt.startswith("You are the Orders and Billing Support Agent")
    assert "delivery" in prompt and "status" in prompt
    assert get_order_payments in AGENT_TOOLS["billing_agent"]


def test_customers_see_the_desk_called_orders_and_billing():
    with TestClient(app) as c:
        js = c.get("/static/app.js").text
    assert 'billing_agent:    { name: "Orders & billing"' in js
    assert 'billing: "an orders or billing question"' in js
