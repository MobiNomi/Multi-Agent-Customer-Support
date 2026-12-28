"""When a customer asks by email: download their data, or delete their account.

    python -m scripts.customer_data export fatima@example.com --business neel-threads > fatima.json
    python -m scripts.customer_data delete fatima@example.com --business neel-threads

Customers can do both themselves (Account, in the chat page's top bar). Deleting removes their chats,
tickets, waiting requests and personal details; past orders and payments stay, without name or email.
"""
import argparse
import json
import sys

from app import privacy
from app.auth.service import _find_by_email
from app.business.service import BusinessNotFound, resolve
from app.database.connection import init_db, session_scope
from app.graph.workflow import build_support_graph
from app.memory import open_checkpointer


def main() -> int:
    parser = argparse.ArgumentParser(description="Export or delete one customer's data.")
    parser.add_argument("action", choices=("export", "delete"))
    parser.add_argument("email")
    parser.add_argument("--business", help="the business's link name, e.g. neel-threads (default: the default one)")
    parser.add_argument("--yes", action="store_true", help="delete without asking to confirm")
    args = parser.parse_args()
    init_db()
    try:
        business = resolve(args.business)
    except BusinessNotFound:
        print(f"No business called {args.business!r}.", file=sys.stderr)
        return 1
    with session_scope() as s:
        customer = _find_by_email(s, args.email, business_id=business.id)
        customer_id = customer.id if customer is not None and (customer.role or "customer") == "customer" else None
    if customer_id is None:
        print(f"{business.name} has no customer with the email {args.email}.", file=sys.stderr)
        return 1
    with open_checkpointer() as checkpointer:
        privacy.backfill(checkpointer)
        if args.action == "export":
            graph = build_support_graph(checkpointer=checkpointer)
            print(json.dumps(privacy.export_customer(customer_id, graph), indent=2, ensure_ascii=False))
            return 0
        if not args.yes:
            answer = input(f"Delete {args.email}'s account at {business.name}? This can't be undone. Type DELETE: ")
            if answer.strip() != "DELETE":
                print("Nothing deleted.")
                return 1
        counts = privacy.delete_customer(customer_id, checkpointer)
    print(f"Deleted {args.email}'s account at {business.name}: {counts['chats']} chat(s), {counts['tickets']} "
          f"ticket(s), {counts['requests']} open request(s). Kept {counts['orders_kept']} order(s) and "
          f"{counts['payments_kept']} payment(s) without their name or email.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
