"""Create a business and its owner account (the same as signing up at /setup).

    python -m scripts.create_business "Neel Threads" "Usman Tariq" usman@neelthreads.com
    python -m scripts.create_business "Neel Threads" "Usman Tariq" usman@neelthreads.com --slug neel --currency PKR --generate

The owner then signs in at /setup to describe the business, add help documents and invite the team.
Customers chat at /b/<slug>.
"""
import argparse
import getpass
import secrets

from app.auth.passwords import MIN_PASSWORD_LENGTH
from app.auth.service import EmailTaken
from app.business.service import CURRENCIES, SlugTaken, create_business
from app.database.connection import init_db


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a business and its owner account.")
    parser.add_argument("business_name")
    parser.add_argument("owner_name")
    parser.add_argument("owner_email")
    parser.add_argument("--slug", help="link name for /b/<slug> (default: made from the business name)")
    parser.add_argument("--currency", default="USD", choices=CURRENCIES)
    parser.add_argument("--about", default="", help="one or two sentences on what the business sells")
    parser.add_argument("--generate", action="store_true", help="generate a random owner password and print it")
    args = parser.parse_args()

    init_db()
    if args.generate:
        password = secrets.token_urlsafe(12)
    else:
        password = getpass.getpass(f"Owner password (min {MIN_PASSWORD_LENGTH} characters): ")
        if getpass.getpass("Repeat it: ") != password:
            print("The two passwords don't match. Nothing was created.")
            return 1
    try:
        business, owner_id = create_business(args.business_name, args.owner_name, args.owner_email, password,
                                             slug=args.slug, about=args.about, currency=args.currency,
                                             verified=True)   # made by an administrator: open straight away
    except EmailTaken:
        print(f"{args.owner_email} already has a team account.")
        return 1
    except (SlugTaken, ValueError) as exc:
        print(exc)
        return 1
    print(f"Created {business.name} ({business.id}). Owner {owner_id}: {args.owner_email.strip().lower()}")
    print(f"Setup panel: /setup    Customer chat: /b/{business.slug}")
    if args.generate:
        print(f"Password: {password}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
