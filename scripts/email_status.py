"""Why didn't an email arrive? Shows the email setup, every account that uses an address, where its
"Forgot password?" link is, and the last emails the app tried to send there.

    python -m scripts.email_status you@gmail.com

It reads the database directly, so it works whether or not the server is running.
"""
import argparse
import sys
from datetime import timedelta, timezone

from sqlalchemy import func

from app.auth import links
from app.auth.accounts import RESETS_PER_HOUR
from app.config import get_settings
from app.database.connection import init_db, session_scope
from app.database.models import STAFF_ROLES, Business, Customer, EmailLog
from app.email.service import check

STATUS_WORDS = {"sent": "sent", "failed": "FAILED", "logged": "not sent (console)"}


def local(dt) -> str:
    """Database times are UTC; show them in this computer's time."""
    return dt.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M") if dt else "?"


def main() -> int:
    parser = argparse.ArgumentParser(description="Why didn't an email arrive?")
    parser.add_argument("email", help="the address that should have received it")
    args = parser.parse_args()
    address = args.email.strip().lower()
    settings = get_settings()
    base = (settings.public_base_url or "http://127.0.0.1:8000").rstrip("/")
    init_db()

    ok, message = check()
    print(f"Email setup: {'ok' if ok else 'PROBLEM'} - {message}")
    if settings.email_backend == "console":
        print("  Nothing is really sent with EMAIL_BACKEND=console. See: python -m scripts.send_test_email you@gmail.com")
    print()

    with session_scope() as s:
        accounts = (s.query(Customer).filter(func.lower(Customer.email) == address)
                    .order_by(Customer.created_at).all())
        if not accounts:
            print(f"No account uses {address}.")
            print("  \"Forgot password?\" only emails existing accounts, and on purpose it shows the same message")
            print("  either way. Check the spelling, or create the account first.")
        else:
            print(f"Accounts using {address}:")
        for a in accounts:
            business = s.get(Business, a.business_id)
            name = business.name if business else a.business_id
            slug = business.slug if business else "?"
            if a.role in STAFF_ROLES:
                kind = "Owner" if a.role == "owner" else "Support agent"
                where = f"{base}/setup" if a.role == "owner" else f"{base}/staff"
                print(f"  - {kind} of {name} (team account)")
                print(f"      Forgot password: the \"Forgot password?\" link on {where}")
            else:
                print(f"  - Customer of {name}")
                print(f"      Forgot password: the \"Forgot password?\" link on the chat page {base}/b/{slug}")
            print(f"      Not on another business's chat page: {base}/ shows the default business, which may not be {name}.")
            if a.disabled_at is not None:
                print("      Removed from the team: no emails are sent to it.")
            if a.role == "owner" and business is not None and business.verified_at is None:
                print("      Email not confirmed yet: the help page is closed. "
                      "Use \"Send the link again\" in the setup panel.")
            resets = links.made_recently(s, a.id, "reset_password", timedelta(hours=1))
            if resets >= RESETS_PER_HOUR:
                print(f"      {resets} reset emails in the last hour: more requests are ignored until the hour is up.")

        logs = (s.query(EmailLog).filter(func.lower(EmailLog.to_address) == address)
                .order_by(EmailLog.created_at.desc(), EmailLog.id.desc()).limit(10).all())
        print()
        if not logs:
            print(f"The app hasn't tried to send any email to {address}.")
            if accounts:
                print("  So the request didn't match the account (wrong page or business): use the link shown above.")
        else:
            print(f"Last emails to {address} (newest first):")
            for e in logs:
                print(f"  {local(e.created_at)}  {STATUS_WORDS.get(e.status, e.status):<20} {e.subject}")
                if e.error:
                    print(f"      {e.error}")
            newest = logs[0]
            if newest.status == "logged" and settings.email_backend != "console":
                print("\n  The newest one was only logged, not sent: the server was still running with the old")
                print("  settings. Stop it (Ctrl+C), start it again, and ask for the email again.")
            elif newest.status == "sent":
                print("\n  \"sent\" means your email provider accepted it. If it isn't in the inbox, look in")
                print("  Spam and Promotions, and search the mailbox for the subject.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
