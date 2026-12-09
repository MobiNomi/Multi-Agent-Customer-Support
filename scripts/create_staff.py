"""Create a team account for the support console at /staff.

    python -m scripts.create_staff hina@acmecloud.com "Hina Raza"                   # asks for the password (hidden)
    python -m scripts.create_staff hina@acmecloud.com "Hina Raza" --generate        # random password, printed once
    python -m scripts.create_staff usman@shop.com "Usman" --business neel-threads --role owner

Without --business the account joins the default business. Support agents (role "staff") approve refunds and
answer tickets; owners can also change the business setup at /setup. Owners can add people from the setup
panel too, so this script is mainly for the first account or for emergencies.
"""
import argparse
import getpass
import secrets

from app.auth.passwords import MIN_PASSWORD_LENGTH
from app.auth.service import EmailTaken, create_staff
from app.business.service import default_business, get_by_slug
from app.database.connection import init_db

ROLE_WORDS = {"staff": "support agent", "owner": "owner"}


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a team account for the support console.")
    parser.add_argument("email")
    parser.add_argument("name")
    parser.add_argument("--generate", action="store_true", help="generate a random password and print it")
    parser.add_argument("--business", help="the business's link name, e.g. neel-threads (default: the default business)")
    parser.add_argument("--role", choices=("staff", "owner"), default="staff")
    args = parser.parse_args()

    init_db()
    business = get_by_slug(args.business) if args.business else default_business()
    if business is None:
        print("No such business. Create one first: python -m scripts.create_business" if args.business is None
              else f"No business with the link name {args.business!r}.")
        return 1
    if args.generate:
        password = secrets.token_urlsafe(12)
    else:
        password = getpass.getpass(f"Password for {args.email} (min {MIN_PASSWORD_LENGTH} characters): ")
        if getpass.getpass("Repeat it: ") != password:
            print("The two passwords don't match. Nothing was created.")
            return 1
    try:
        staff_id = create_staff(args.name, args.email, password, business_id=business.id, role=args.role)
    except EmailTaken:
        print(f"An account with {args.email} already exists.")
        return 1
    except ValueError as exc:
        print(exc)
        return 1
    print(f"{ROLE_WORDS[args.role].capitalize()} account {staff_id} created at {business.name} for {args.name} "
          f"<{args.email.strip().lower()}> as {ROLE_WORDS[args.role]}. Sign in at /staff.")
    if args.generate:
        print(f"Password: {password}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
