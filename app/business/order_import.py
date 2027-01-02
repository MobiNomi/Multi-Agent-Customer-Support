"""Import a business's orders and customers from a CSV or Excel file (setup panel > Orders).

What the owner uploads
    A CSV (from Shopify, WooCommerce, or any spreadsheet saved as CSV) or an Excel .xlsx file. One row per
    order, or one row per item of an order (Shopify does that): rows with the same order number are one order.
    The columns are guessed from their headings ("Order #", "Email", "Phone", "Total", "Status", "Tracking
    number", Shopify's and WooCommerce's own names...) and the owner can correct the guess before importing.

What happens to each order
    - New order number: the order is added for the customer with that email (or, without an email, that
      phone number). A customer who isn't here yet is created, without a password: they sign in with the
      order number and an emailed code, or set a password with "Forgot password".
    - Order number already here: the order is updated with what the file says (status, tracking, ...). Empty
      cells never wipe what's saved, so a file with only "Order #, Status, Tracking" is a fine update.
    - Importing the same file twice changes nothing.

Rules that protect customers
    - Nothing moves between customers: if the file gives an order a different email than the customer it is
      saved for, that order is skipped and listed.
    - Rows with a team member's email are skipped: orders are never attached to staff accounts.
    - An order the customer cancelled in the chat stays cancelled, whatever the file says.
    - Names and emails of existing customers are never changed; only a missing phone (or the missing email of
      a customer imported with only a phone) is filled in.
    - Everything is checked first (the preview) and then saved in one go: either the whole file is imported,
      or nothing is.
"""
import csv
import io
import json
import logging
import math
import re
import secrets
import threading
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from sqlalchemy import null
from sqlalchemy.exc import IntegrityError

from app.auth.service import EMAIL_PATTERN
from app.business import orders as order_rules
from app.database.connection import session_scope
from app.database.models import (STAFF_ROLES, Business, Customer, Order, OrderImport, PendingAction,
                                 utcnow_naive)
from app.textnorm import normalize_text

logger = logging.getLogger(__name__)

MAX_FILE_BYTES = 5 * 1024 * 1024
MAX_UNZIPPED_BYTES = 80 * 1024 * 1024      # an .xlsx is a zip; refuse one that would unpack to something huge
MAX_ROWS = 20_000
MAX_COLUMNS = 200
SAMPLE_SIZE = 8
MAX_PROBLEMS = 100
NO_EMAIL_DOMAIN = "no-email.invalid"       # customers imported with only a phone; never emailed
PLACED = "Placed"                          # the status of a new order when the file says nothing about it
COUNTRY_CODES = {"PKR": "92", "INR": "91", "AED": "971", "SAR": "966", "GBP": "44", "USD": "1"}
TRUNK_ZERO = {"92", "91", "971", "966", "44"}   # countries where local numbers start with 0: 0300 -> +92 300


class OrderFileError(ValueError):
    """The file can't be used at all; the message says what to do."""


class ImportBusy(RuntimeError):
    """Another import for the same business is running."""


# ---------- columns ----------

@dataclass(frozen=True)
class Role:
    key: str
    label: str
    hint: str
    aliases: Tuple[str, ...]                 # column headings, lowercased, letters and digits only ("#" -> "no")
    contains: str = ""                       # fallback: a heading matching this pattern...
    excludes: str = ""                       # ...and not this one
    more: bool = False                       # shown under "More columns" in the setup panel


ROLES = (
    Role("number", "Order number", "Required. What the customer sees on their receipt, like #1001.",
         ("ordernumber", "orderno", "ordernum", "orderid", "order", "orderref", "orderreference", "ordercode",
          "invoiceno", "invoicenumber", "invoice", "invoiceid", "salesorderno", "sono", "refno"),
         r"order.*(no|num|id|ref|code)|invoice", r"date|status|total|amount|note|qty|quantity|item|product"),
    Role("email", "Email", "New orders need an email or a phone number. Customers sign in with their email.",
         ("email", "emailaddress", "customeremail", "billingemail", "emailbilling", "buyeremail", "useremail",
          "contactemail", "customeremailaddress", "mail"), r"e?mail", r"marketing|accepts|opt|subscri"),
    Role("phone", "Phone", "Used to recognise customers without an email.",
         ("phone", "phoneno", "phonenumber", "mobile", "mobileno", "mobilenumber", "cell", "cellno", "cellphone",
          "contact", "contactno", "contactnumber", "whatsapp", "whatsappno", "whatsappnumber", "billingphone",
          "phonebilling", "shippingphone", "phoneshipping", "customerphone", "customermobile", "customercontact",
          "tel", "telephone", "buyerphone", "consigneephone", "receiverphone"),
         r"phone|mobile|whatsapp|contact|cell", r"email|name|person"),
    Role("name", "Customer name", "Only used for new customers.",
         ("customername", "customer", "fullname", "name", "billingname", "shippingname", "buyername", "buyer",
          "clientname", "client", "recipient", "recipientname", "consignee", "consigneename", "receivername"),
         r"(customer|buyer|recipient|consignee|client|receiver).*name|^name", r"product|item|company|courier|file|shop"),
    Role("amount", "Order total", "Required for new orders.",
         ("total", "ordertotal", "totalamount", "grandtotal", "ordertotalamount", "amount", "orderamount",
          "totalprice", "amountpkr", "totalpkr", "totalrs", "amountrs", "codamount", "codvalue", "payable",
          "payableamount", "netamount", "ordervalue", "billamount", "invoiceamount", "invoicetotal", "netsales",
          "value", "price"),
         r"total|amount|price", r"qty|quantity|tax|discount|shipping|subtotal|refund|items|count|weight|"
                                 r"outstanding|duties|lineitem|tip"),
    Role("status", "Status", "Processing, Dispatched, Delivered, Cancelled... in your own words.",
         ("status", "orderstatus", "state", "deliverystatus", "shipmentstatus", "shippingstatus", "currentstatus",
          "orderstate", "trackingstatus", "courierstatus"),
         r"status", r"payment|financial|fulfil|email|marketing|risk|tax"),
    Role("date", "Order date", "When the order was placed.",
         ("orderdate", "date", "createdat", "created", "datecreated", "orderdatetime", "placedat", "purchasedate",
          "dateplaced", "orderplaced", "orderplacedat", "datetime", "bookingdate", "orderedon", "orderdatecreated"),
         r"date|createdat|placed", r"deliver|ship|fulfil|paid|cancel|due|update|modif|expect|dispatch|return|"
                                   r"birth|dob|processed"),
    Role("items", "Items", "What was ordered.",
         ("items", "products", "product", "productname", "productnames", "productsname", "item", "itemname",
          "itemnames", "lineitemname", "lineitems", "orderitems", "productdetails", "itemdetails",
          "orderdetails", "description", "productdescription", "itemdescription", "articles", "article"),
         r"product|item", r"qty|quantity|price|count|sku|id|total|tax|discount|weight|vendor|fulfil|requires|"
                           r"taxable|compare|sold"),
    Role("courier", "Courier", "TCS, Leopards, M&P...",
         ("courier", "couriername", "couriercompany", "courierservice", "carrier", "carriername", "shippingcarrier",
          "shippingcompany", "shippingpartner", "deliverypartner", "deliverycompany", "deliveryservice",
          "logistics", "logisticspartner", "trackingcompany", "shippedvia", "shipvia"),
         r"courier|carrier|logistic", r"tracking|status|no$|number|id$|charge|fee|cost"),
    Role("tracking", "Tracking number", "The courier's tracking or CN number.",
         ("trackingnumber", "trackingno", "tracking", "trackingid", "trackingcode", "trackingnum", "cn", "cnno",
          "cnnumber", "consignmentno", "consignmentnumber", "consignment", "consignmentid", "awb", "awbno",
          "awbnumber", "waybill", "waybillno", "shipmentno", "shipmentnumber", "shipmentid", "parcelid",
          "parcelno", "bookingno", "bookingnumber"),
         r"tracking|consignment|waybill|awb", r"company|status|url|link|courier|carrier"),
    Role("payment", "Payment", "Paid, Cash on delivery, Refunded...",
         ("paymentstatus", "financialstatus", "payment", "paymentmethod", "paymentmode", "paymenttype",
          "modeofpayment", "paymentoption", "paymentgateway", "paid"),
         r"payment|financial", r"ref|id$|date|due|term|amount|reference|at$"),
    Role("first_name", "First name", "If the name is split in two columns.",
         ("firstname", "firstnamebilling", "billingfirstname", "shippingfirstname", "firstnameshipping",
          "customerfirstname"), more=True),
    Role("last_name", "Last name", "If the name is split in two columns.",
         ("lastname", "lastnamebilling", "billinglastname", "shippinglastname", "lastnameshipping",
          "customerlastname", "surname"), more=True),
    Role("quantity", "Item quantity", "When each row is one item: how many.",
         ("lineitemquantity", "quantity", "qty", "itemquantity", "productquantity"), r"qty|quantity",
         r"total|sold|price", more=True),
    Role("fulfillment", "Fulfillment status", "Shopify: fulfilled or unfulfilled.",
         ("fulfillmentstatus", "fulfilmentstatus"), r"fulfil.*status", more=True),
    Role("cancelled_at", "Cancelled at", "Shopify: filled in for cancelled orders.",
         ("cancelledat", "canceledat", "cancelleddate", "canceldate", "cancellationdate"), r"cancel.*(at|date|on)$",
         more=True),
)
ROLE_KEYS = tuple(r.key for r in ROLES)
_ALL_ALIASES = {a for r in ROLES for a in r.aliases}


def _key(heading) -> str:
    text = normalize_text(str(heading or "")).lower().replace("#", "no").replace("&", "and")
    return re.sub(r"[^a-z0-9]", "", text)


def roles_out() -> List[dict]:
    return [{"key": r.key, "label": r.label, "hint": r.hint, "more": r.more} for r in ROLES]


# ---------- reading the file ----------

@dataclass
class Table:
    kind: str                                 # csv or xlsx
    sheet: Optional[str]
    headers: List[str]
    rows: List[Tuple[int, list]]              # (row number in the file, values), empty rows left out


def _decode(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):        # Excel's "Unicode text"
        return data.decode("utf-16")
    for encoding in ("utf-8-sig", "cp1252"):                # cp1252: Excel on Windows, "CSV (comma delimited)"
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def _delimiter(text: str) -> str:
    lines = [line for line in text[:50_000].splitlines() if line.strip()][:20]
    best, best_score = ",", -1
    for d in (",", ";", "\t", "|"):
        widths = [len(r) for r in csv.reader(lines, delimiter=d)]
        if not widths:
            continue
        top = max(set(widths), key=widths.count)
        score = widths.count(top) * top if top > 1 else 0
        if score > best_score:
            best, best_score = d, score
    return best


def _csv_rows(data: bytes) -> List[list]:
    text = _decode(data)
    if "\x00" in text:
        raise OrderFileError("This doesn't look like a CSV file. Export your orders as CSV or Excel (.xlsx).")
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=_delimiter(text))
    rows = []
    try:
        for row in reader:
            rows.append(row[:MAX_COLUMNS])
            if len(rows) > MAX_ROWS + 20:
                break
    except csv.Error as exc:
        raise OrderFileError(f"The CSV file couldn't be read ({exc}). Open it in Excel or Google Sheets and "
                             "save it as CSV again.") from exc
    return rows


def _xlsx_sheets(data: bytes) -> List[Tuple[str, List[list]]]:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if sum(i.file_size for i in z.infolist()) > MAX_UNZIPPED_BYTES:
                raise OrderFileError("This Excel file is too big to read. Save the orders sheet as CSV and upload that.")
    except zipfile.BadZipFile as exc:
        raise OrderFileError("This isn't a working Excel (.xlsx) file. Open it in Excel and save it again, "
                             "or export the orders as CSV.") from exc
    from openpyxl import load_workbook
    try:
        book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:
        raise OrderFileError("This Excel file couldn't be read. Open it in Excel and save it again, or export "
                             "the orders as CSV.") from exc
    sheets = []
    try:
        for ws in book.worksheets:
            rows = []
            for values in ws.iter_rows(max_col=MAX_COLUMNS, values_only=True):
                rows.append(list(values))
                if len(rows) > MAX_ROWS + 20:
                    break
            sheets.append((ws.title, rows))
    finally:
        book.close()
    return sheets


def _is_blank(value) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _header_index(rows: List[list]) -> int:
    """The heading row: the one among the first ten that uses the most known column names."""
    best, best_hits = None, 0
    for i, row in enumerate(rows[:10]):
        hits = sum(1 for v in row if _key(v) in _ALL_ALIASES)
        if hits > best_hits:
            best, best_hits = i, hits
    if best is not None:
        return best
    return next((i for i, row in enumerate(rows) if sum(not _is_blank(v) for v in row) >= 2), 0)


def _table(kind: str, sheet: Optional[str], rows: List[list]) -> Table:
    if not rows:
        return Table(kind, sheet, [], [])
    h = _header_index(rows)
    width = max(len(r) for r in rows[h:h + MAX_ROWS + 1])
    headers, seen = [], {}
    for i in range(width):
        raw = rows[h][i] if i < len(rows[h]) else None
        name = re.sub(r"\s+", " ", normalize_text(str(raw))).strip()[:80] if not _is_blank(raw) else f"Column {i + 1}"
        seen[name] = seen.get(name, 0) + 1
        headers.append(name if seen[name] == 1 else f"{name} ({seen[name]})")
    body = []
    for n, row in enumerate(rows[h + 1:], start=h + 2):
        if all(_is_blank(v) for v in row):
            continue
        values = list(row) + [None] * (width - len(row))
        if [_text(v, 80) for v in values] == [x if not x.startswith("Column ") else "" for x in headers]:
            continue                                        # the heading row repeated (exports with pages)
        body.append((n, values[:width]))
    return Table(kind, sheet, headers, body)


def read_table(filename: str, data: bytes) -> Table:
    name = (filename or "").strip().lower()
    if not data:
        raise OrderFileError("The file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise OrderFileError(f"The file is too big. The limit is {MAX_FILE_BYTES // 1024 // 1024} MB: split it "
                             "into smaller files.")
    if name.endswith(".xls"):
        raise OrderFileError("That's an old Excel file (.xls). Open it in Excel, use Save As > Excel Workbook "
                             "(.xlsx) or CSV, and upload that.")
    if name.endswith((".numbers", ".ods")):
        raise OrderFileError("Export the sheet as CSV or Excel (.xlsx) and upload that.")
    if name.endswith((".xlsx", ".xlsm")) or data[:2] == b"PK":
        sheets = _xlsx_sheets(data)
        tables = [_table("xlsx", title, rows) for title, rows in sheets]
        tables = [t for t in tables if t.rows] or tables
        if not tables:
            raise OrderFileError("The Excel file has no sheets.")
        table = max(tables, key=lambda t: (sum(1 for h in t.headers if _key(h) in _ALL_ALIASES), len(t.rows)))
    elif name.endswith((".csv", ".txt", ".tsv")) or not name.rpartition(".")[1]:
        table = _table("csv", None, _csv_rows(data))
    else:
        raise OrderFileError("Upload a CSV or Excel (.xlsx) file.")
    if not table.headers or not table.rows:
        raise OrderFileError("No orders found: the file needs a heading row and at least one order below it.")
    if len(table.rows) > MAX_ROWS:
        raise OrderFileError(f"The file has more than {MAX_ROWS:,} rows. Split it into smaller files and import "
                             "them one after another.")
    return table


# ---------- guessing which column is which ----------

def guess_columns(table: Table) -> Dict[str, str]:
    keys = [_key(h) for h in table.headers]
    shopify = "financialstatus" in keys and "lineitemname" in keys    # Shopify's "Name" is the order number
    used, mapping = set(), {}
    for role in ROLES:
        aliases = role.aliases
        if shopify and role.key == "number":
            aliases = ("name",) + aliases
        elif shopify and role.key == "name":
            aliases = tuple(a for a in aliases if a != "name")
        for alias in aliases:
            i = next((i for i, k in enumerate(keys) if k == alias and i not in used), None)
            if i is not None:
                mapping[role.key] = table.headers[i]
                used.add(i)
                break
    for role in ROLES:
        if role.key in mapping or not role.contains:
            continue
        for i, k in enumerate(keys):
            if i not in used and re.search(role.contains, k) and not (role.excludes and re.search(role.excludes, k)):
                mapping[role.key] = table.headers[i]
                used.add(i)
                break
    if "number" not in mapping:                        # a column nobody named, full of "#1001"
        for i, heading in enumerate(table.headers):
            if i in used:
                continue
            values = [_text(v[i], 50) for _, v in table.rows[:50] if not _is_blank(v[i])]
            if values and sum(bool(re.fullmatch(r"#\s?\d+", v)) for v in values) >= 0.8 * len(values):
                mapping["number"] = heading
                break
    if "name" in mapping:                              # one name column is enough
        mapping.pop("first_name", None)
        mapping.pop("last_name", None)
    return mapping


def clean_columns(table: Table, columns: Optional[Dict[str, str]]) -> Dict[str, str]:
    """The owner's choice of columns (role -> heading), or the guess. Unknown roles and headings are dropped."""
    if columns is None:
        return guess_columns(table)
    headers = set(table.headers)
    return {k: v for k, v in columns.items() if k in ROLE_KEYS and isinstance(v, str) and v in headers}


# ---------- reading values ----------

def _text(value, limit: int = 200) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, float):
        value = int(value) if value.is_integer() else value
    if isinstance(value, datetime):
        value = value.strftime("%Y-%m-%d %H:%M") if value.time() != time(0) else value.strftime("%Y-%m-%d")
    elif isinstance(value, date):
        value = value.strftime("%Y-%m-%d")
    text = re.sub(r"\s+", " ", normalize_text(str(value))).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def parse_amount(value) -> Optional[float]:
    """ "Rs. 4,500", "4500/-", "1,00,000", "$149.00", "149,50" -> a number; None if empty. ValueError if not a number."""
    if _is_blank(value):
        return None
    if isinstance(value, bool):
        raise ValueError
    if isinstance(value, (int, float)):
        x = float(value)
    else:
        text = normalize_text(str(value)).strip()
        negative = text.startswith("-") or (text.startswith("(") and text.endswith(")"))
        t = re.sub(r"[^\d.,]", "", re.sub(r"[A-Za-z]+\.?", " ", text))
        if not re.search(r"\d", t):
            raise ValueError
        if "," in t and "." in t:
            t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
        elif "," in t:
            if re.fullmatch(r"\d{1,3}(,\d{3})+", t) or re.fullmatch(r"\d{1,2}(,\d{2})+,\d{3}", t):
                t = t.replace(",", "")                          # 4,500 and 1,00,000
            elif re.fullmatch(r"\d+,\d{1,2}", t):
                t = t.replace(",", ".")                         # 149,50
            else:
                t = t.replace(",", "")
        elif t.count(".") > 1:
            t = t.replace(".", "")
        x = float(t.strip(".") or "x")
        if negative:
            x = -x
    if not math.isfinite(x) or x < 0 or x > 1e10:
        raise ValueError
    return round(x, 2)


def normalize_email(value) -> Optional[str]:
    """Lowercase email, None if empty, ValueError if it isn't one."""
    text = normalize_text(_text(value, 300)).strip().lower()
    text = re.sub(r"^mailto:", "", text)
    text = re.split(r"[;,\s]+", text)[0] if text else ""
    if not text:
        return None
    if len(text) > 254 or not EMAIL_PATTERN.match(text):
        raise ValueError
    return text


def normalize_phone(value, country: Optional[str]) -> Optional[str]:
    """ "0300-1234567" -> "+923001234567" (for a PKR business). None if empty, ValueError if it can't be a phone."""
    text = _text(value, 100)
    if not text:
        return None
    if re.fullmatch(r"[\d.]+e\+?\d+", text, re.I):         # Excel turned it into 9.23E+11: digits are lost
        raise ValueError
    first = re.split(r"\s*(?:/|,|;|\||\bor\b)\s*", text)[0]
    plus = first.lstrip().startswith("+")
    digits = re.sub(r"\D", "", first)
    if digits.startswith("00"):
        digits, plus = digits[2:], True
    if not plus and country:
        if digits.startswith("0") and country in TRUNK_ZERO and 9 <= len(digits) <= 12:
            digits = country + digits[1:]
        elif country == "92" and len(digits) == 10 and digits.startswith("3"):   # Excel dropped the leading 0
            digits = "92" + digits
        elif country == "1" and len(digits) == 10:
            digits = "1" + digits
        elif not (digits.startswith(country) and len(digits) >= 11):
            if 7 <= len(digits) <= 15:
                return digits                                   # a local number we can't place; kept as written
            raise ValueError
    elif not plus:
        if 7 <= len(digits) <= 15:
            return digits
        raise ValueError
    if not 8 <= len(digits) <= 15:
        raise ValueError
    return "+" + digits


_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                       "nov", "dec"), start=1)}
_ISO = re.compile(r"^(\d{4})-(\d{1,2})-(\d{1,2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?)?\s*"
                  r"(Z|UTC|GMT|[+-]\d{2}:?\d{2})?$", re.I)
_NUMERIC = re.compile(r"^(\d{1,4})[/.\-](\d{1,2})[/.\-](\d{1,4})(?:[ T,]+(\d{1,2}):(\d{2})(?::(\d{2}))?\s*"
                      r"([ap]\.?m\.?)?)?$", re.I)
_CLOCK = re.compile(r"(\d{1,2}):(\d{2})(?::(\d{2}))?\s*([ap]\.?m\.?)?", re.I)


def _at(y, mo, d, hh=None, mm=None, ss=None, ampm=None, offset=None) -> Optional[datetime]:
    try:
        if y < 100:
            y += 2000
        if hh is None:
            return datetime(y, mo, d, 12) if 1990 <= y <= 2100 else None    # a day: noon, so no time zone moves it
        hh = int(hh)
        if ampm:
            hh = hh % 12 + (12 if ampm.lower().startswith("p") else 0)
        when = datetime(y, mo, d, hh, int(mm or 0), int(ss or 0))
    except ValueError:
        return None
    if not 1990 <= when.year <= 2100:
        return None
    if offset and offset.upper() not in ("Z", "UTC", "GMT"):
        sign = 1 if offset[0] == "+" else -1
        digits = offset[1:].replace(":", "")
        when -= sign * timedelta(hours=int(digits[:2]), minutes=int(digits[2:]))
    return when


def parse_date(value, day_first: bool = True) -> Optional[datetime]:
    """An order date as naive UTC, or None if it can't be read. Dates without a time are stored at noon."""
    if _is_blank(value):
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            value = value.astimezone(timezone.utc).replace(tzinfo=None)
        return value.replace(hour=12) if value.time() == time(0) else value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, 12)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime(1899, 12, 30, 12) + timedelta(days=int(value)) if 30_000 < value < 80_000 else None
    text = normalize_text(str(value)).strip()
    m = _ISO.match(text)
    if m:
        y, mo, d, hh, mm, ss, off = m.groups()
        return _at(int(y), int(mo), int(d), hh, mm, ss, None, off)
    m = _NUMERIC.match(text)
    if m:
        a, b, c, hh, mm, ss, ampm = m.groups()
        if len(a) == 4:
            return _at(int(a), int(b), int(c), hh, mm, ss, ampm)
        day, month = (int(a), int(b)) if day_first else (int(b), int(a))
        return _at(int(c), month, day, hh, mm, ss, ampm)
    low = text.lower().replace(",", " ")
    clock = _CLOCK.search(low)
    rest = low[:clock.start()] + " " + low[clock.end():] if clock else low
    month = next((_MONTHS[w[:3]] for w in re.findall(r"[a-z]+", rest) if w[:3] in _MONTHS and len(w) >= 3), None)
    numbers = re.findall(r"\d+", rest)
    year = next((int(n) for n in numbers if len(n) == 4), None)
    day = next((int(n) for n in numbers if len(n) <= 2), None)
    if month and year and day:
        return _at(year, month, day, *(clock.groups() if clock else (None, None, None, None)))
    return None


def date_order(values: List, currency: str) -> Tuple[str, bool]:
    """("day_first" | "month_first", whether the file can't tell). 03/04/2026 needs a choice; 25/04/2026 doesn't."""
    first_big = second_big = seen = False
    for v in values:
        if not isinstance(v, str):
            continue
        m = _NUMERIC.match(normalize_text(v).strip())
        if m and len(m.group(1)) <= 2:
            seen = True
            first_big |= int(m.group(1)) > 12
            second_big |= int(m.group(2)) > 12
    default = "month_first" if currency == "USD" else "day_first"
    if first_big and not second_big:
        return "day_first", False
    if second_big and not first_big:
        return "month_first", False
    return default, seen and not (first_big or second_big)


# ---------- the plan: what importing would do ----------

@dataclass
class Group:
    number: str
    row: int
    rows: List[int] = field(default_factory=list)
    emails: List[str] = field(default_factory=list)
    phone: Optional[str] = None
    name: str = ""
    amounts: List[float] = field(default_factory=list)
    bad_amount: Optional[str] = None
    status: str = ""
    fulfillment: Optional[str] = None
    cancelled: bool = False
    date: Optional[datetime] = None
    items: List[str] = field(default_factory=list)
    courier: str = ""
    tracking: List[str] = field(default_factory=list)
    payment: str = ""


@dataclass
class NewCustomer:
    key: str
    name: str
    email: Optional[str]
    phone: Optional[str]
    id: Optional[str] = None


@dataclass
class Planned:
    row: int
    number: str
    kind: str                                  # new, update, same
    existing_id: Optional[str]
    customer: str                              # an existing customer ID, or a NewCustomer key
    values: dict
    changes: List[str]
    show: dict                                 # for the preview table


@dataclass
class Plan:
    rows: int
    orders: List[Planned] = field(default_factory=list)
    problems: List[dict] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    new_customers: Dict[str, NewCustomer] = field(default_factory=dict)
    fill: Dict[str, dict] = field(default_factory=dict)      # existing customer ID -> {"phone": ..., "email": ...}

    def count(self, kind: str) -> int:
        return sum(1 for o in self.orders if o.kind == kind)


@dataclass
class _Known:
    id: str
    email: str
    phone: Optional[str]
    role: str
    name: str

    @property
    def placeholder(self) -> bool:
        return self.email.endswith("@" + NO_EMAIL_DOMAIN)


def _groups(table: Table, columns: Dict[str, str], day_first: bool, country: Optional[str], plan: Plan,
            tally: Dict[str, int]) -> List[Group]:
    index = {role: table.headers.index(h) for role, h in columns.items()}

    def cell(values, role):
        i = index.get(role)
        return values[i] if i is not None and i < len(values) else None

    groups: Dict[str, Group] = {}
    last: Optional[Group] = None
    for n, values in table.rows:
        raw_number = cell(values, "number")
        try:
            email = normalize_email(cell(values, "email"))
        except ValueError:
            email, tally["bad_emails"] = None, tally["bad_emails"] + 1
        try:
            phone = normalize_phone(cell(values, "phone"), country)
        except ValueError:
            phone, tally["bad_phones"] = None, tally["bad_phones"] + 1
        if _is_blank(raw_number):
            # An item row under its order (merged cells in Excel leave the number empty).
            if last is not None and not _is_blank(cell(values, "items")) and email in (None, *last.emails):
                group = last
            else:
                plan.problems.append({"row": n, "order": None, "message": "No order number."})
                continue
        else:
            number = order_rules.normalize_number(raw_number)
            if not order_rules.valid_number(number):
                shown = _text(raw_number, 40)
                plan.problems.append({"row": n, "order": shown, "message": (
                    "The order number is too long or uses characters other than letters, digits and - _ / ."
                    if len(number) <= 60 else "The order number is too long.")})
                continue
            group = groups.get(number)
            if group is None:
                group = groups[number] = Group(number=number, row=n)
        last = group
        group.rows.append(n)
        if email and email not in group.emails:
            group.emails.append(email)
        group.phone = group.phone or phone
        if not group.name:
            group.name = _text(cell(values, "name"), 100) or " ".join(
                x for x in (_text(cell(values, "first_name"), 50), _text(cell(values, "last_name"), 50)) if x)
        try:
            amount = parse_amount(cell(values, "amount"))
            if amount is not None:
                group.amounts.append(amount)
        except ValueError:
            group.bad_amount = group.bad_amount or _text(cell(values, "amount"), 30)
        group.status = group.status or _text(cell(values, "status"), 60)
        if group.fulfillment is None and "fulfillment" in index:
            group.fulfillment = _text(cell(values, "fulfillment"), 40)
        group.cancelled = group.cancelled or not _is_blank(cell(values, "cancelled_at"))
        if group.date is None and not _is_blank(cell(values, "date")):
            group.date = parse_date(cell(values, "date"), day_first)
            if group.date is None:
                tally["bad_dates"] += 1
        item = _text(cell(values, "items"), 200)
        if item:
            qty = _text(cell(values, "quantity"), 10)
            qty = int(float(qty)) if re.fullmatch(r"\d+(\.0+)?", qty) else None
            line = f"{qty} x {item}" if qty and qty > 1 else item
            if line not in group.items:
                group.items.append(line)
        group.courier = group.courier or _text(cell(values, "courier"), 60)
        tracking = _text(cell(values, "tracking"), 60)
        if tracking and tracking not in group.tracking:
            group.tracking.append(tracking)
        group.payment = group.payment or _text(cell(values, "payment"), 60)
    return list(groups.values())


def _status(group: Group) -> Optional[str]:
    """The order's status from the file, or None if the file says nothing."""
    if group.cancelled:
        return "Cancelled"
    if group.status:
        return order_rules.tidy_words(group.status)
    if group.fulfillment is not None:                  # Shopify: fulfilled / unfulfilled / partial / restocked
        low = group.fulfillment.lower()
        if "refund" in group.payment.lower() and low != "fulfilled":
            return "Refunded"
        return {"fulfilled": "Shipped", "": "Processing", "unfulfilled": "Processing", "partial": "Partly shipped",
                "restocked": "Returned"}.get(low, order_rules.tidy_words(group.fulfillment))
    return None


def _joined(parts: List[str], limit: int) -> Optional[str]:
    text = ", ".join(parts)
    if not text:
        return None
    return text if len(text) <= limit else text[:limit - 1].rstrip(", ") + "…"


def _values(group: Group) -> dict:
    return {"status": _status(group), "amount": group.amounts[0] if group.amounts else None,
            "items": _joined(group.items, 500), "courier": order_rules.tidy_words(group.courier, 60) or None,
            "tracking_number": _joined(group.tracking, 120),
            "payment_status": order_rules.payment_words(group.payment) or None, "created_at": group.date}


FIELD_NAMES = {"status": "status", "amount": "amount", "items": "items", "courier": "courier",
               "tracking_number": "tracking", "payment_status": "payment", "created_at": "date"}


def make_plan(s, business_id: str, table: Table, columns: Dict[str, str], day_first: bool) -> Plan:
    business = s.get(Business, business_id)
    country = COUNTRY_CODES.get(business.currency if business else "")
    plan = Plan(rows=len(table.rows))
    tally = {"bad_emails": 0, "bad_phones": 0, "bad_dates": 0}
    groups = _groups(table, columns, day_first, country, plan, tally)

    known = [_Known(i, e or "", p, r or "customer", nm or "") for i, e, p, r, nm in
             s.query(Customer.id, Customer.email, Customer.phone, Customer.role, Customer.name)
             .filter(Customer.business_id == business_id)]
    by_email = {k.email.strip().lower(): k for k in known}
    by_phone = {}
    for k in known:
        if k.phone and k.role == "customer" and not k.email.endswith("@deleted.invalid"):
            by_phone.setdefault(k.phone, k)
    by_id = {k.id: k for k in known}
    existing = {row.number: row for row in
                s.query(Order.id, Order.number, Order.customer_id, Order.status, Order.amount, Order.items,
                        Order.courier, Order.tracking_number, Order.payment_status, Order.created_at)
                .filter(Order.business_id == business_id)}
    chat_cancelled = set()
    for (payload,) in s.query(PendingAction.payload).filter(PendingAction.business_id == business_id,
                                                           PendingAction.kind == "cancel_order",
                                                           PendingAction.status == "completed"):
        try:
            chat_cancelled.add(json.loads(payload or "{}").get("order_id"))
        except ValueError:
            continue
    new_by_email: Dict[str, NewCustomer] = {}
    new_by_phone: Dict[str, NewCustomer] = {}
    kept_cancelled = differing_amounts = 0
    unknown_statuses: Dict[str, int] = {}

    def problem(g: Group, message: str):
        plan.problems.append({"row": g.row, "order": g.number, "message": message})

    def fill(k: _Known, key: str, value):
        plan.fill.setdefault(k.id, {})[key] = value

    def new_customer(g: Group, email: Optional[str]) -> NewCustomer:
        c = NewCustomer(key=f"new:{len(plan.new_customers) + 1}", name=g.name or "Customer", email=email,
                        phone=g.phone)
        plan.new_customers[c.key] = c
        if email:
            new_by_email[email] = c
        if g.phone:
            new_by_phone.setdefault(g.phone, c)
        return c

    for g in groups:
        if len(g.emails) > 1:
            problem(g, f"The rows of this order have different emails ({', '.join(g.emails[:3])}).")
            continue
        email = g.emails[0] if g.emails else None
        if email and email in by_email and by_email[email].role in STAFF_ROLES:
            problem(g, f"{email} belongs to someone on your team. Orders can't be added to team accounts.")
            continue
        values = _values(g)
        if len(set(g.amounts)) > 1:
            differing_amounts += 1
        if g.bad_amount and values["amount"] is None:
            problem(g, f"The total “{g.bad_amount}” isn't a number.")
            continue
        old = existing.get(g.number)
        show = {"name": g.name, "email": email, "phone": g.phone}

        if old is not None:
            owner = by_id.get(old.customer_id)
            if email and owner is not None and owner.email.strip().lower() != email:
                if owner.placeholder and email not in by_email and email not in new_by_email:
                    fill(owner, "email", email)             # imported with only a phone; now we know the email
                    owner.email, by_email[email] = email, owner
                else:
                    problem(g, "This order is saved for a different customer (another email), so it wasn't changed.")
                    continue
            if owner is not None and g.phone and not owner.phone and owner.role == "customer":
                fill(owner, "phone", g.phone)
                owner.phone = g.phone
            if owner is not None:
                show = {"name": owner.name, "email": None if owner.placeholder else owner.email,
                        "phone": owner.phone or g.phone}
            if (old.id in chat_cancelled and values["status"] is not None
                    and order_rules.stage(values["status"]) != "cancelled"):
                values["status"] = old.status
                kept_cancelled += 1
            changes = []
            for key, value in values.items():
                if value is None:
                    continue
                current = getattr(old, key)
                if key == "created_at" and current is not None:
                    current = current.replace(tzinfo=None)
                if value != current:
                    changes.append(FIELD_NAMES[key])
            merged = {k: v for k, v in values.items() if v is not None}
            plan.orders.append(Planned(g.row, g.number, "update" if changes else "same", old.id, old.customer_id,
                                       merged, changes, show))
            continue

        # a new order
        if values["amount"] is None:
            problem(g, "New order without a total." if "amount" in columns
                    else "New order, but no column is chosen for the order total.")
            continue
        customer: Optional[object] = None
        if email:
            customer = by_email.get(email) or new_by_email.get(email)
            if customer is None and g.phone:
                by_ph = by_phone.get(g.phone)
                if by_ph is not None and by_ph.placeholder:   # imported with only a phone; now we know the email
                    fill(by_ph, "email", email)
                    by_ph.email, by_email[email] = email, by_ph
                    customer = by_ph
        elif g.phone:
            customer = by_phone.get(g.phone) or new_by_phone.get(g.phone)
        else:
            problem(g, "New order without an email or phone number, so it can't be linked to a customer.")
            continue
        if customer is None:
            customer = new_customer(g, email)
        elif isinstance(customer, _Known) and g.phone and not customer.phone:
            fill(customer, "phone", g.phone)
            customer.phone = g.phone
        if values["status"] is None:
            values["status"] = PLACED
        key = customer.id if isinstance(customer, _Known) else customer.key
        if isinstance(customer, _Known):
            show = {"name": customer.name, "email": None if customer.placeholder else customer.email,
                    "phone": customer.phone or g.phone}
        plan.orders.append(Planned(g.row, g.number, "new", None, key, values, [], show))

    for o in plan.orders:
        status = o.values.get("status")
        if status and order_rules.stage(status) == "other" and status != PLACED:
            unknown_statuses[status] = unknown_statuses.get(status, 0) + 1

    # notes for the owner, most important first
    if not any(r in columns for r in ("status", "fulfillment", "cancelled_at")):
        plan.notes.append("No status column, so the assistant can't say where orders are. New orders are saved "
                          f"as “{PLACED}”. Add a status column if you can.")
    phone_only = [c for c in plan.new_customers.values() if not c.email]
    if phone_only:
        plan.notes.append(f"{len(phone_only):,} new customer{' has' if len(phone_only) == 1 else 's have'} a phone "
                          "number but no email. Their orders are saved and your team sees them, but these "
                          "customers can't sign in to check them in the chat, because signing in needs an email.")
    if unknown_statuses:
        listed = ", ".join(f"“{k}” ({v:,})" for k, v in sorted(unknown_statuses.items(), key=lambda kv: -kv[1])[:6])
        plan.notes.append(f"The assistant shows these statuses as written, but doesn't know what they mean, so "
                          f"customers can't cancel those orders in the chat: {listed}.")
    if kept_cancelled:
        plan.notes.append(f"{kept_cancelled:,} order{' was' if kept_cancelled == 1 else 's were'} cancelled by the "
                          "customer in the chat and stay cancelled, whatever the file says. Cancel them in your "
                          "shop system too.")
    if differing_amounts:
        plan.notes.append(f"{differing_amounts:,} order{' has' if differing_amounts == 1 else 's have'} different "
                          "totals on different rows; the first one was used. If those are item prices, choose a "
                          "column with the order total.")
    if tally["bad_dates"]:
        plan.notes.append(f"{tally['bad_dates']:,} order date{' was' if tally['bad_dates'] == 1 else 's were'} "
                          "unreadable and left empty.")
    if tally["bad_emails"]:
        plan.notes.append(f"{tally['bad_emails']:,} row{' has' if tally['bad_emails'] == 1 else 's have'} an email "
                          "that isn't a valid address; it was ignored.")
    if tally["bad_phones"]:
        plan.notes.append(f"{tally['bad_phones']:,} phone number{' was' if tally['bad_phones'] == 1 else 's were'} "
                          "unreadable and ignored. (Excel sometimes turns long numbers into 9.23E+11: format the "
                          "column as text.)")
    return plan


# ---------- preview and import ----------

def _options(table: Table, business_id: str, columns: Optional[Dict[str, str]],
             order: Optional[str]) -> Tuple[Dict[str, str], str, bool]:
    columns = clean_columns(table, columns)
    with session_scope() as s:
        business = s.get(Business, business_id)
        currency = business.currency if business else "USD"
    guessed, needed = date_order([v[table.headers.index(columns["date"])] for _, v in table.rows]
                                 if "date" in columns else [], currency)
    if order not in ("day_first", "month_first"):
        order = guessed
    return columns, order, needed


def _money(x) -> Optional[float]:
    return None if x is None else round(float(x), 2)


def _report(plan: Plan) -> dict:
    return {
        "rows": plan.rows,
        "orders": len(plan.orders),
        "new_orders": plan.count("new"),
        "updated_orders": plan.count("update"),
        "unchanged_orders": plan.count("same"),
        "new_customers": len(plan.new_customers),
        "skipped": len(plan.problems),
        "problems": plan.problems[:MAX_PROBLEMS],
        "notes": plan.notes,
    }


def preview(business_id: str, filename: str, data: bytes, columns: Optional[Dict[str, str]] = None,
            order: Optional[str] = None) -> dict:
    """What importing the file would do, without saving anything."""
    table = read_table(filename, data)
    columns, order, needed = _options(table, business_id, columns, order)
    out = {"file_name": (filename or "").strip()[:200], "kind": table.kind, "sheet": table.sheet,
           "headers": table.headers, "columns": columns, "roles": roles_out(), "date_order": order,
           "date_order_needed": needed}
    if "number" not in columns:
        out.update({"rows": len(table.rows), "orders": 0, "new_orders": 0, "updated_orders": 0, "unchanged_orders": 0,
                    "new_customers": 0, "skipped": 0, "problems": [], "sample": [], "can_import": False,
                    "notes": ["Choose the column with the order number."]})
        return out
    with session_scope() as s:
        plan = make_plan(s, business_id, table, columns, order == "day_first")
    out.update(_report(plan))
    out["sample"] = [{"row": o.row, "number": o.number, "change": o.kind, "changes": o.changes,
                      "name": o.show.get("name"), "email": o.show.get("email"), "phone": o.show.get("phone"),
                      "status": o.values.get("status"), "stage": order_rules.stage(o.values.get("status")),
                      "amount": _money(o.values.get("amount")),
                      "date": o.values["created_at"].strftime("%Y-%m-%d") if o.values.get("created_at") else None,
                      "items": o.values.get("items"), "courier": o.values.get("courier"),
                      "tracking_number": o.values.get("tracking_number"), "payment": o.values.get("payment_status")}
                     for o in sorted(plan.orders, key=lambda o: ({"new": 0, "update": 1, "same": 2}[o.kind], o.row))
                     [:SAMPLE_SIZE]]
    out["can_import"] = bool(plan.count("new") or plan.count("update"))
    return out


_locks: Dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def _lock(business_id: str) -> threading.Lock:
    with _locks_guard:
        return _locks.setdefault(business_id, threading.Lock())


def _next_numbers(s, count: int) -> List[str]:
    numbers = [int(cid[4:]) for (cid,) in s.query(Customer.id).filter(Customer.id.like("CUS-%")) if cid[4:].isdigit()]
    start = max(numbers, default=1000) + 1
    return [f"CUS-{start + i}" for i in range(count)]


def _apply(business_id: str, owner_name: str, filename: str, table: Table, columns: Dict[str, str],
           day_first: bool) -> dict:
    now = utcnow_naive()
    with session_scope() as s:
        plan = make_plan(s, business_id, table, columns, day_first)
        record = OrderImport(business_id=business_id, file_name=(filename or "orders").strip()[:200],
                             created_at=now, created_by=(owner_name or "")[:100] or None, rows=plan.rows,
                             orders_added=plan.count("new"), orders_updated=plan.count("update"),
                             orders_unchanged=plan.count("same"), customers_added=len(plan.new_customers),
                             skipped=len(plan.problems))
        s.add(record)
        s.flush()
        for c, cid in zip(plan.new_customers.values(), _next_numbers(s, len(plan.new_customers))):
            c.id = cid
            s.add(Customer(id=cid, business_id=business_id, name=c.name[:100], phone=c.phone, plan="Customer",
                           email=c.email or f"{cid.lower()}@{NO_EMAIL_DOMAIN}", role="customer",
                           password_hash=None, created_at=now))
        for cid, changes in plan.fill.items():
            c = s.get(Customer, cid)
            if c is None or c.business_id != business_id or (c.role or "customer") != "customer":
                continue
            if changes.get("phone") and not c.phone:
                c.phone = changes["phone"]
            if changes.get("email") and c.email.endswith("@" + NO_EMAIL_DOMAIN):
                c.email = changes["email"]
        s.flush()
        for o in plan.orders:
            if o.kind != "new":
                continue
            customer_id = plan.new_customers[o.customer].id if o.customer.startswith("new:") else o.customer
            s.add(Order(id=f"ORD-{secrets.token_hex(6).upper()}", business_id=business_id, number=o.number,
                        customer_id=customer_id, amount=o.values["amount"], status=o.values["status"],
                        # null(): an empty value would get the column's default, "now", and a wrong date
                        created_at=o.values.get("created_at") or null(), items=o.values.get("items"),
                        courier=o.values.get("courier"), tracking_number=o.values.get("tracking_number"),
                        payment_status=o.values.get("payment_status"), updated_at=now, import_id=record.id))
        updates = {o.existing_id: o for o in plan.orders if o.kind == "update"}
        ids = list(updates)
        for start in range(0, len(ids), 500):
            for order in s.query(Order).filter(Order.id.in_(ids[start:start + 500])):
                for key, value in updates[order.id].values.items():
                    setattr(order, key, value)
                order.updated_at, order.import_id = now, record.id
        s.flush()
        result = _report(plan)
        result["import_id"] = record.id
    logger.info("Business %s imported %s: %d new, %d updated, %d unchanged orders, %d new customers, %d skipped",
                business_id, filename, result["new_orders"], result["updated_orders"], result["unchanged_orders"],
                result["new_customers"], result["skipped"])
    return result


def run_import(business_id: str, owner_name: str, filename: str, data: bytes,
               columns: Optional[Dict[str, str]] = None, order: Optional[str] = None) -> dict:
    """Import the file: all of it or nothing. Raises OrderFileError, or ImportBusy while another import runs."""
    table = read_table(filename, data)
    columns, order, _ = _options(table, business_id, columns, order)
    if "number" not in columns:
        raise OrderFileError("Choose the column with the order number.")
    lock = _lock(business_id)
    if not lock.acquire(blocking=False):
        raise ImportBusy("Another import for your business is still running. Wait for it to finish.")
    try:
        for attempt in range(2):     # a customer signing up at the same moment can take the same customer ID
            try:
                return _apply(business_id, owner_name, filename, table, columns, order == "day_first")
            except IntegrityError:
                if attempt:
                    raise ImportBusy("The orders changed while importing. Try the import again.")
                logger.warning("Order import for %s hit a conflict; trying once more", business_id)
    finally:
        lock.release()
