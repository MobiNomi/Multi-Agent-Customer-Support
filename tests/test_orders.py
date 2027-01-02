"""Importing a shop's orders from CSV or Excel (setup panel > Orders), and what customers and the assistant see
afterwards: order numbers are per business, re-imports update instead of doubling, and nothing ever moves
between customers."""
import csv
import io
import json
import re
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook
from sqlalchemy import create_engine, inspect, text

from app import privacy
from app.business import order_import as oi
from app.business import orders as order_rules
from app.database.connection import session_scope
from app.database.migrations import ensure_schema
from app.database.models import Customer, EmailLog, Order, OrderImport, PendingAction, utcnow_naive
from app.database.seed import ACME_ID, STORE_ID
from app.main import app
from app.tools.action_tools import cancel_order
from app.tools.db_tools import get_customer_details, get_order_payments
from tests.helpers import DEMO_PASSWORD

USMAN = "owner@neelthreads.example"   # Neel Threads owner
HINA = "staff@acmecloud.example"       # AcmeCloud owner

SHOP = """Orders December 2026,,,,,,,,,
Order #,Customer Name,Mobile,Email,Items,Total (Rs),Status,Courier,CN #,Date
3001,Ayesha Malik,0300-1234567,ayesha@example.com,2 x Lawn suit (blue),"Rs. 9,000",Dispatched,TCS,770012345678,03/12/2026
3002,Bilal Ahmed,03211234567,,Kurta,4500/-,Delivered,Leopards,LE7512345678,25/11/2026
3003,Ayesha Malik,+92 300 1234567,AYESHA@example.com,Dupatta,"1,200",pending,,,26/11/2026
"""


def csv_bytes(rows):
    out = io.StringIO()
    csv.writer(out).writerows(rows)
    return out.getvalue().encode()


def preview(data, name="orders.csv", business=STORE_ID, **kw):
    return oi.preview(business, name, data if isinstance(data, bytes) else data.encode(), **kw)


def run(data, name="orders.csv", business=STORE_ID, **kw):
    return oi.run_import(business, "Usman Tariq", name, data if isinstance(data, bytes) else data.encode(), **kw)


def order(number, business=STORE_ID):
    with session_scope() as s:
        o = order_rules.find_order(s, business, number)
        if o is None:
            return None
        c = s.get(Customer, o.customer_id)
        return {"id": o.id, "number": o.number, "status": o.status, "amount": o.amount, "items": o.items,
                "courier": o.courier, "tracking": o.tracking_number, "payment": o.payment_status,
                "date": o.created_at, "customer_id": c.id, "name": c.name, "email": c.email, "phone": c.phone,
                "password": c.password_hash}


# ---------- reading files and values ----------

def test_headings_are_matched_however_the_shop_writes_them():
    p = preview(SHOP)
    assert p["columns"] == {"number": "Order #", "email": "Email", "phone": "Mobile", "name": "Customer Name",
                            "amount": "Total (Rs)", "status": "Status", "date": "Date", "items": "Items",
                            "courier": "Courier", "tracking": "CN #"}
    assert p["rows"] == 3 and p["orders"] == 3 and p["new_orders"] == 3 and p["skipped"] == 0
    assert p["new_customers"] == 2                          # Ayesha twice (email case and phone format differ)
    assert p["date_order"] == "day_first" and p["date_order_needed"] is False     # 25/11 can only be day first
    first = p["sample"][0]
    assert first == {"row": 3, "number": "3001", "change": "new", "changes": [], "name": "Ayesha Malik",
                     "email": "ayesha@example.com", "phone": "+923001234567", "status": "Dispatched",
                     "stage": "shipped", "amount": 9000.0, "date": "2026-12-03", "items": "2 x Lawn suit (blue)",
                     "courier": "TCS", "tracking_number": "770012345678", "payment": None}
    assert p["sample"][2]["status"] == "Pending" and p["sample"][2]["stage"] == "pending"
    assert p["notes"] == ["1 new customer has a phone number but no email. Their orders are saved and your team "
                          "sees them, but these customers can't sign in to check them in the chat, because "
                          "signing in needs an email."]
    with session_scope() as s:                              # a preview saves nothing
        assert s.query(OrderImport).count() == 0 and order_rules.find_order(s, STORE_ID, "3001") is None


def test_a_shopify_export_is_one_order_per_number_with_its_items():
    rows = [["Name", "Email", "Financial Status", "Fulfillment Status", "Total", "Created at", "Lineitem quantity",
             "Lineitem name", "Billing Name", "Billing Phone", "Cancelled at", "Payment Method", "Id"],
            ["#1001", "zara@example.com", "paid", "fulfilled", "5200", "2026-12-01 01:58:11 +0500", "2",
             "Lawn suit", "Zara Khan", "+92 300 5556667", "", "Bank card", "5432167890123"],
            ["#1001", "zara@example.com", "", "", "", "2026-12-01 01:58:11 +0500", "1", "Dupatta", "", "", "", "", ""],
            ["#1002", "omar@example.com", "pending", "unfulfilled", "3200", "2026-12-03 18:00:00 +0500", "1",
             "Kurta", "Omar Ali", "03001112222", "", "Cash on Delivery (COD)", "5432167890124"],
            ["#1003", "zara@example.com", "refunded", "", "1000", "2026-12-04 12:00:00 +0500", "1", "Shawl",
             "Zara Khan", "", "2026-12-05 10:00:00 +0500", "Bank card", "5432167890125"]]
    p = preview(csv_bytes(rows), "orders_export.csv")
    assert p["columns"]["number"] == "Name" and p["columns"]["name"] == "Billing Name"
    assert p["columns"]["payment"] == "Financial Status" and p["columns"]["quantity"] == "Lineitem quantity"
    assert (p["orders"], p["new_customers"], p["skipped"]) == (3, 2, 0)
    by_number = {o["number"]: o for o in p["sample"]}
    assert by_number["1001"]["items"] == "2 x Lawn suit, Dupatta" and by_number["1001"]["status"] == "Shipped"
    assert by_number["1001"]["payment"] == "Paid" and by_number["1001"]["amount"] == 5200
    assert by_number["1001"]["date"] == "2026-11-30"       # 01:58 in Pakistan is the evening before in UTC
    assert by_number["1002"]["status"] == "Processing" and by_number["1003"]["status"] == "Cancelled"
    assert by_number["1003"]["payment"] == "Refunded"


def test_amounts_phones_dates_and_statuses_are_read_the_way_people_write_them():
    for raw, value in (("Rs. 4,500", 4500), ("4500/-", 4500), ("1,00,000", 100000), ("$149.00", 149),
                       ("149,50", 149.5), ("1.234,56", 1234.56), ("PKR 2,500.75", 2500.75), (3200.0, 3200), ("", None)):
        assert oi.parse_amount(raw) == value, raw
    for bad in ("abc", "-200", "(50)", True):
        with pytest.raises(ValueError):
            oi.parse_amount(bad)
    for raw, phone in (("0300-1234567", "+923001234567"), ("+92 300 1234567", "+923001234567"),
                       ("923001234567", "+923001234567"), (3001234567, "+923001234567"),   # Excel ate the 0
                       ("0092 300 1234567", "+923001234567"), ("0300-1234567 / 0321-7654321", "+923001234567"),
                       ("042-35761234", "+924235761234"), ("", None)):
        assert oi.normalize_phone(raw, "92") == phone, raw
    assert oi.normalize_phone("(415) 555-0123", "1") == "+14155550123"
    assert oi.normalize_phone("0300-1234567", "1") == "03001234567"             # not turned into +1 300...
    for bad in ("9.23E+11", "12", "call me"):
        with pytest.raises(ValueError):
            oi.normalize_phone(bad, "92")
    noon = lambda *d: datetime(*d, 12)                                          # a day without a time
    for raw, when in (("2026-12-03", noon(2026, 12, 3)), ("03/12/2026", noon(2026, 12, 3)),
                      ("3-12-26", noon(2026, 12, 3)), ("3 Dec 2026", noon(2026, 12, 3)),
                      ("December 3, 2026", noon(2026, 12, 3)), ("Thu, 03 Dec 2026 14:30", datetime(2026, 12, 3, 14, 30)),
                      ("2026-12-03T10:00:00Z", datetime(2026, 12, 3, 10)),
                      ("2026-12-03 10:00:00 +0500", datetime(2026, 12, 3, 5)),
                      ("03/12/2026 2:05 PM", datetime(2026, 12, 3, 14, 5)),
                      (datetime(2026, 12, 3), noon(2026, 12, 3)), (46359, noon(2026, 12, 3))):
        assert oi.parse_date(raw) == when, raw
    assert oi.parse_date("03/12/2026", day_first=False) == noon(2026, 3, 12)
    assert oi.parse_date("31/31/2026") is None and oi.parse_date("soon") is None
    assert oi.date_order(["03/04/2026", "25/04/2026"], "PKR") == ("day_first", False)
    assert oi.date_order(["04/25/2026"], "PKR") == ("month_first", False)
    assert oi.date_order(["03/04/2026"], "PKR") == ("day_first", True)          # can't tell: the owner chooses
    assert oi.date_order(["03/04/2026"], "USD") == ("month_first", True)
    assert oi.date_order(["2026-04-03"], "PKR") == ("day_first", False)
    stages = {"Processing": "processing", "wc-processing": "processing", "Pending payment": "pending",
              "on-hold": "pending", "Confirmed": "processing", "Ready to ship": "processing",
              "Unfulfilled": "processing", "Awaiting courier": "processing", "Ready for pickup": "processing",
              "Dispatched": "shipped", "Booked": "shipped", "In transit": "shipped",
              "Out for delivery": "shipped", "Delivery attempted": "shipped", "Undelivered": "shipped",
              "Fulfilled": "shipped", "Delivered": "delivered", "Completed": "delivered", "Cancelled": "cancelled",
              "Canceled": "cancelled", "RTO": "returned", "Return to origin": "returned", "Refunded": "refunded",
              "Partially refunded": "refunded", "Placed": "other", "": "other"}
    assert {s: order_rules.stage(s) for s in stages} == stages
    assert [order_rules.tidy_words(w) for w in ("out_for_delivery", "DELIVERED", "RTO", "wc-completed")] == \
        ["Out for delivery", "Delivered", "RTO", "Completed"]
    assert [order_rules.payment_words(w) for w in ("cod", "Cash on Delivery (COD)", "partially_refunded", "paid")] == \
        ["Cash on delivery", "Cash on delivery", "Partly refunded", "Paid"]
    assert [order_rules.normalize_number(n) for n in (" #1001 ", "ord-2001", 1001.0, "SO/26/7")] == \
        ["1001", "ORD-2001", "1001", "SO/26/7"]


def test_excel_files_are_read_with_their_numbers_dates_and_best_sheet():
    book = Workbook()
    book.active.title = "Notes"
    book.active.append(["Read me: orders are on the next sheet"])
    ws = book.create_sheet("Orders")
    ws.append(["Shop orders"])
    ws.append([])
    ws.append(["Order No", "Name", "Contact No", "E-mail", "Product", "Amount", "Order Status", "Order Date"])
    ws.append([5001, "Hira Shah", 3451112223, "hira@example.com", "Shawl", 2500.0, "Packed", datetime(2026, 12, 9)])
    ws.append([5002.0, "Kamran", None, "kamran@example.com", "Kurta", "3,100", "OUT_FOR_DELIVERY", "09/12/2026"])
    buf = io.BytesIO()
    book.save(buf)
    p = preview(buf.getvalue(), "December.xlsx")
    assert p["kind"] == "xlsx" and p["sheet"] == "Orders" and p["rows"] == 2 and p["skipped"] == 0
    assert p["columns"]["phone"] == "Contact No" and p["columns"]["email"] == "E-mail"
    one, two = p["sample"]
    assert (one["number"], one["phone"], one["amount"], one["date"], one["status"]) == \
        ("5001", "+923451112223", 2500, "2026-12-09", "Packed")
    assert (two["number"], two["status"], two["stage"], two["amount"]) == ("5002", "Out for delivery", "shipped", 3100)


def test_csv_files_from_excel_in_other_languages_and_encodings():
    semicolons = "Notiz;Order ID;E-Mail;Total;Status\n;A-1;a@example.com;19,99;Versandt\n".encode("cp1252")
    p = preview(semicolons)                           # Excel in Europe: ";" between columns, "," for decimals
    assert p["columns"]["number"] == "Order ID" and p["sample"][0]["amount"] == 19.99
    assert p["notes"][0].startswith("The assistant shows these statuses as written") and "“Versandt” (1)" in p["notes"][0]
    urdu = "\ufeffOrder Number,Customer Name,Email,Total\n7001,فاطمہ نور,f@example.com,1500\n".encode("utf-8")
    assert preview(urdu)["sample"][0]["name"] == "فاطمہ نور"
    excel_windows = "Order Number,Customer Name,Email,Total\n7002,Zoë Café,z@example.com,1500\n".encode("cp1252")
    assert preview(excel_windows)["sample"][0]["name"] == "Zoë Café"


def test_files_that_cant_be_used_say_what_to_do(monkeypatch):
    cases = [(b"", "x.csv", "empty"), (b"data", "orders.xls", "old Excel file"), (b"PK\x03\x04junk", "o.xlsx", "isn't a working Excel"),
             (b"just one line\n", "o.csv", "No orders found"), (b"x", "o.pdf", "Upload a CSV or Excel")]
    for data, name, message in cases:
        with pytest.raises(oi.OrderFileError, match=message):
            preview(data, name)
    monkeypatch.setattr(oi, "MAX_ROWS", 3)
    big = "Order Number,Email,Total\n" + "".join(f"{i},a{i}@example.com,10\n" for i in range(5))
    with pytest.raises(oi.OrderFileError, match="more than 3 rows"):
        preview(big)
    monkeypatch.setattr(oi, "MAX_UNZIPPED_BYTES", 100)
    book, buf = Workbook(), io.BytesIO()
    book.active.append(["Order Number", "Email", "Total"])
    book.save(buf)
    with pytest.raises(oi.OrderFileError, match="too big to read"):
        preview(buf.getvalue(), "o.xlsx")


def test_the_sample_file_imports_cleanly():
    with open("app/static/orders-sample.csv", "rb") as f:
        p = preview(f.read(), "orders-sample.csv")
    assert (p["orders"], p["new_orders"], p["new_customers"], p["skipped"], p["notes"]) == (4, 4, 3, 0, [])
    assert set(p["columns"]) == {"number", "date", "name", "email", "phone", "items", "amount", "status",
                                 "courier", "tracking", "payment"}


# ---------- importing ----------

def test_importing_creates_customers_and_orders_and_the_same_file_again_changes_nothing():
    done = run(SHOP)
    assert (done["new_orders"], done["updated_orders"], done["new_customers"], done["skipped"]) == (3, 0, 2, 0)
    a = order("#3001")
    assert a["id"] != "3001" and a["id"].startswith("ORD-") and a["number"] == "3001"
    assert (a["name"], a["email"], a["phone"], a["password"]) == ("Ayesha Malik", "ayesha@example.com",
                                                                   "+923001234567", None)
    assert (a["status"], a["amount"], a["courier"], a["tracking"], a["date"]) == \
        ("Dispatched", 9000, "TCS", "770012345678", datetime(2026, 12, 3, 12))
    assert order("3003")["customer_id"] == a["customer_id"]                 # one Ayesha
    bilal = order("3002")
    assert bilal["email"] == f"{bilal['customer_id'].lower()}@no-email.invalid" and bilal["phone"] == "+923211234567"
    with session_scope() as s:
        record = s.query(OrderImport).one()
        assert (record.business_id, record.file_name, record.created_by, record.rows, record.orders_added,
                record.customers_added) == (STORE_ID, "orders.csv", "Usman Tariq", 3, 3, 2)
        assert s.query(Order).filter(Order.import_id == record.id).count() == 3
        assert s.get(Customer, a["customer_id"]).role == "customer"
    again = run(SHOP)
    assert (again["new_orders"], again["updated_orders"], again["unchanged_orders"], again["new_customers"]) == (0, 0, 3, 0)
    with session_scope() as s:
        assert s.query(Order).filter(Order.business_id == STORE_ID).count() == 5         # 2 demo + 3, not doubled
        assert s.query(Customer).filter(Customer.business_id == STORE_ID, Customer.role == "customer").count() == 3


def test_an_update_file_with_just_numbers_and_statuses_updates_without_wiping():
    run(SHOP)
    update = "Order #,Status,Tracking number\n3001,Delivered,\n#3003,Dispatched,LE999\n3002,,\n9999,Delivered,\n"
    p = preview(update)
    assert (p["updated_orders"], p["unchanged_orders"], p["skipped"]) == (2, 1, 1)
    changes = {o["number"]: o for o in p["sample"]}
    assert changes["3003"]["changes"] == ["status", "tracking"] and changes["3001"]["changes"] == ["status"]
    assert changes["3001"]["email"] == "ayesha@example.com"          # the saved customer is shown
    assert p["problems"] == [{"row": 5, "order": "9999",
                              "message": "New order, but no column is chosen for the order total."}]
    assert p["notes"] == []
    run(update)
    a, c = order("3001"), order("3003")
    assert (a["status"], a["tracking"], a["courier"], a["amount"]) == ("Delivered", "770012345678", "TCS", 9000)
    assert (c["status"], c["tracking"]) == ("Dispatched", "LE999")
    assert order("9999") is None


def test_orders_never_move_between_customers_or_onto_team_accounts():
    run(SHOP)
    file = ("Order Number,Email,Total,Status\n"
            "3001,someone.else@example.com,9000,Delivered\n"      # Ayesha's order with another email
            "3010,owner@neelthreads.example,500,Processing\n"     # the owner's own address
            "3011,fatima@example.com,700,Processing\n"            # an existing customer: her account gets it
            "3012,a@example.com,100,Processing\n3012,b@example.com,100,Processing\n")
    p = run(file)
    assert [x["order"] for x in p["problems"]] == ["3001", "3010", "3012"]
    assert "saved for a different customer" in p["problems"][0]["message"]
    assert "belongs to someone on your team" in p["problems"][1]["message"]
    assert "different emails" in p["problems"][2]["message"]
    assert order("3001")["status"] == "Dispatched" and order("3001")["email"] == "ayesha@example.com"
    f = order("3011")
    assert (f["customer_id"], f["name"]) == ("CUS-2001", "Fatima Noor")
    with session_scope() as s:
        assert s.query(Order).filter(Order.customer_id == "STF-1002").count() == 0


def test_order_numbers_belong_to_one_business():
    run("Order Number,Email,Total,Status\nORD-2001,x@acme.example,10,Processing\n", business=ACME_ID)
    acme, store = order("ORD-2001", ACME_ID), order("ORD-2001", STORE_ID)
    assert acme["id"] != store["id"] and acme["email"] == "x@acme.example" and store["customer_id"] == "CUS-2001"
    assert store["amount"] == 4500                                  # Neel Threads' order untouched


def test_an_order_without_a_date_has_no_date_rather_than_today():
    run("Order Number,Email,Total,Status\n6001,nodate@example.com,100,Processing\n")
    o = order("6001")
    assert o["date"] is None
    with session_scope() as s:
        assert s.get(Customer, o["customer_id"]).plan == "Customer"     # the chat shows no plan for shop customers
    details = get_customer_details.invoke({"customer_id": o["customer_id"]})
    assert details["orders"] == [{"order_id": "6001", "date": None, "amount": 100, "status": "Processing"}]


def test_a_customer_imported_with_only_a_phone_gets_their_email_later():
    run("Order Number,Phone,Total\n4001,0300-7778889,1000\n")
    first = order("4001")
    assert first["email"].endswith("@no-email.invalid")
    p = run("Order Number,Phone,Email,Total\n4001,0300 7778889,late@example.com,1000\n4002,03007778889,late@example.com,2000\n")
    assert (p["new_customers"], p["skipped"]) == (0, 0)
    assert order("4001")["email"] == order("4002")["email"] == "late@example.com"
    assert order("4002")["customer_id"] == first["customer_id"]


def test_an_order_cancelled_in_the_chat_stays_cancelled():
    run(SHOP)
    a = order("3003")
    with session_scope() as s:
        s.add(PendingAction(id="ACT-TEST0001", customer_id=a["customer_id"], kind="cancel_order", subject="3003",
                            status="completed", summary="Cancel order 3003", created_at=utcnow_naive(),
                            payload=json.dumps({"order_id": a["id"], "order_number": "3003", "refunds": []})))
        s.query(Order).filter(Order.id == a["id"]).update({"status": "Cancelled"})
    p = run("Order Number,Status\n3003,Processing\n")
    assert p["unchanged_orders"] == 1 and "cancelled by the customer in the chat" in p["notes"][0]
    assert order("3003")["status"] == "Cancelled"


def test_an_import_is_all_or_nothing(monkeypatch):
    monkeypatch.setattr(oi, "_next_numbers", lambda s, n: ["CUS-2001"] * n)     # IDs that are already taken
    with pytest.raises(oi.ImportBusy, match="Try the import again"):
        run(SHOP)
    with session_scope() as s:
        assert s.query(OrderImport).count() == 0 and order_rules.find_order(s, STORE_ID, "3001") is None


# ---------- what customers and the assistant see ----------

def test_the_assistant_sees_imported_orders_by_their_number(client):
    run(SHOP)
    cid = order("3001")["customer_id"]
    res = get_order_payments.invoke({"order_id": "#3001", "customer_id": cid})
    assert (res["order_id"], res["order_status"], res["total_order_amount"], res["courier"], res["tracking_number"],
            res["order_date"], res["items"], res["currency"]) == \
        ("3001", "Dispatched", 9000, "TCS", "770012345678", "2026-12-03", "2 x Lawn suit (blue)", "PKR")
    assert "not found" in get_order_payments.invoke({"order_id": "3002", "customer_id": cid})["error"]    # Bilal's
    details = get_customer_details.invoke({"customer_id": cid})
    assert [o["order_id"] for o in details["orders"]] == ["3001", "3003"]              # newest first
    assert "tracking_number" not in details["orders"][1]                             # empty details left out
    assert "can't be cancelled" in cancel_order.invoke({"order_id": "3001", "reason": "x", "customer_id": cid})["error"]
    assert cancel_order.invoke({"order_id": "#3003", "reason": "x", "customer_id": cid})["status"] == "needs_confirmation"
    fatima = get_customer_details.invoke({"customer_id": "CUS-2001"})["orders"]
    assert [o["order_id"] for o in fatima] == ["ORD-2001", "ORD-2002"] and fatima[1]["courier"] == "TCS"


def test_a_customer_signs_in_with_an_imported_order_number(client):
    run(SHOP)
    res = client.post("/api/v1/auth/code", json={"business": "neel-threads", "order_id": "#3001",
                                                 "email": "Ayesha@Example.com"})
    assert res.status_code == 202 and "If 3001 belongs to an account" in res.json()["note"]
    with session_scope() as s:
        mail = s.query(EmailLog).filter(EmailLog.kind == "sign_in_code").one()
        code = re.search(r"\n(\d{6})\n", mail.body).group(1)
    ok = client.post("/api/v1/auth/code/verify", json={"business": "neel-threads", "challenge": res.json()["challenge"],
                                                       "code": code})
    assert ok.status_code == 200 and ok.json()["customer"]["name"] == "Ayesha Malik"
    other = client.post("/api/v1/auth/code", json={"business": "acmecloud", "order_id": "3001",
                                                   "email": "ayesha@example.com"})
    assert other.status_code == 202
    with session_scope() as s:
        assert s.query(EmailLog).filter(EmailLog.kind == "sign_in_code").count() == 1   # no code for AcmeCloud


def test_the_data_download_and_account_deletion_cover_phone_and_order_details(client):
    run(SHOP)
    a = order("3001")
    data = privacy.export_customer(a["customer_id"], app.state.graph)
    assert data["account"]["phone"] == "+923001234567"
    assert {o["order_id"] for o in data["orders"]} == {"3001", "3003"}
    assert next(o for o in data["orders"] if o["order_id"] == "3001")["tracking_number"] == "770012345678"
    privacy.delete_customer(a["customer_id"], app.state.graph.checkpointer)
    with session_scope() as s:
        assert s.get(Customer, a["customer_id"]).phone is None
    p = run(SHOP)          # the shop's file still has her: her old orders stay with the deleted account
    assert [x["order"] for x in p["problems"]] == ["3001", "3003"]


# ---------- setup panel API ----------

@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


def owner(client, email=USMAN):
    token = client.post("/api/v1/staff/login", json={"email": email, "password": DEMO_PASSWORD}).json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


def post(client, kind, data, headers, **params):
    return client.post(f"/api/v1/setup/orders/{kind}", params={"filename": "orders.csv", **params},
                       content=data.encode() if isinstance(data, str) else data,
                       headers={**headers, "Content-Type": "application/octet-stream"})


def test_owners_check_then_import_then_find_orders(client):
    assert post(client, "preview", SHOP, {}).status_code == 401
    assert client.get("/api/v1/setup/orders").status_code == 401
    customer = TestClient(app)
    customer.post("/api/v1/auth/login", json={"email": "fatima@example.com", "password": DEMO_PASSWORD})
    assert customer.get("/api/v1/setup/orders").status_code in (401, 403)
    h = owner(client)
    p = post(client, "preview", SHOP, h)
    assert p.status_code == 200 and p.json()["can_import"] is True
    cols = {**p.json()["columns"]}
    cols.pop("phone")
    fixed = post(client, "preview", SHOP, h, columns=json.dumps(cols), date_order="month_first").json()
    assert fixed["columns"] == cols and fixed["skipped"] == 1            # Bilal has only a phone
    assert fixed["sample"][0]["date"] == "2026-03-12"
    assert post(client, "preview", SHOP, h, columns="[1]").status_code == 422
    done = post(client, "import", SHOP, h)
    assert done.status_code == 200 and done.json()["new_orders"] == 3 and done.json()["import_id"]
    listing = client.get("/api/v1/setup/orders", headers=h).json()
    assert (listing["total"], listing["customers"], listing["by_stage"]) == \
        (5, 3, {"processing": 1, "delivered": 2, "shipped": 1, "pending": 1})
    assert listing["imports"][0]["orders_added"] == 3 and listing["imports"][0]["created_by"] == "Usman Tariq"
    for q, numbers in (("3001", ["3001"]), ("#3002", ["3002"]), ("0321 1234567", ["3002"]), ("ayesha", ["3001", "3003"]),
                       ("LE751", ["3002"]), ("fatima", ["ORD-2001", "ORD-2002"])):
        found = client.get("/api/v1/setup/orders", params={"q": q}, headers=h).json()
        assert sorted(o["number"] for o in found["orders"]) == numbers, q
    row = client.get("/api/v1/setup/orders", params={"q": "3002"}, headers=h).json()["orders"][0]
    assert row["email"] is None and row["phone"] == "+923211234567" and row["stage"] == "delivered"
    assert client.get("/api/v1/setup/business", headers=h).json()["progress"]["orders"] == 5
    acme = client.get("/api/v1/setup/orders", params={"q": "3001"}, headers=owner(client, HINA)).json()
    assert acme["orders"] == [] and acme["total"] == 2                  # each owner sees only their own orders


def test_the_order_endpoints_are_limited(client, monkeypatch):
    h = owner(client)
    monkeypatch.setattr(oi, "MAX_FILE_BYTES", 50)
    assert post(client, "preview", SHOP, h).status_code == 413
    monkeypatch.setattr(oi, "MAX_FILE_BYTES", 5 * 1024 * 1024)
    bad = post(client, "preview", "just text", h)
    assert bad.status_code == 422 and "No orders found" in bad.json()["detail"]
    client.app.state.import_limiter.reset()
    client.app.state.import_limiter.max_events = 1
    try:
        post(client, "preview", SHOP, h)
        limited = post(client, "import", SHOP, h)
        assert limited.status_code == 429 and limited.headers["Retry-After"]
    finally:
        client.app.state.import_limiter.max_events = 60


# ---------- upgrading an old database ----------

def test_old_orders_are_known_by_their_id_after_the_upgrade(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'old.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE customers (id VARCHAR PRIMARY KEY, name VARCHAR NOT NULL, "
                          "email VARCHAR NOT NULL, plan VARCHAR, created_at DATETIME)"))
        conn.execute(text("CREATE TABLE orders (id VARCHAR PRIMARY KEY, customer_id VARCHAR NOT NULL, "
                          "amount FLOAT NOT NULL, status VARCHAR NOT NULL, created_at DATETIME)"))
        conn.execute(text("INSERT INTO customers VALUES ('CUS-1','A','a@example.com','Pro',NULL)"))
        conn.execute(text("INSERT INTO orders VALUES ('ORD-1','CUS-1',10,'Delivered',NULL)"))
    added = ensure_schema(engine)
    assert {"orders.number", "orders.tracking_number", "orders.courier", "customers.phone"} <= set(added)
    with engine.connect() as conn:
        assert tuple(conn.execute(text("SELECT number, business_id FROM orders")).one()) == ("ORD-1", "BIZ-1001")
    indexes = {i["name"]: i for i in inspect(engine).get_indexes("orders")}
    assert indexes["uq_orders_business_number"]["unique"]
    assert ensure_schema(engine) == []
