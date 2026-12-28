"""Delete chats older than CHAT_RETENTION_DAYS now (the app also does this on start and once a day).

    python -m scripts.cleanup              # use CHAT_RETENTION_DAYS from .env (default 180; 0 = keep chats)
    python -m scripts.cleanup --days 90    # a different number, this once

It also deletes guardrail and email records older than that, and email links that expired over 30 days ago.
"""
import argparse
import sys

from app import privacy
from app.config import get_settings
from app.database.connection import init_db
from app.memory import open_checkpointer


def main() -> int:
    parser = argparse.ArgumentParser(description="Delete old chats and records now.")
    parser.add_argument("--days", type=int, default=None, help="keep chats this many days (0 = keep them)")
    args = parser.parse_args()
    days = get_settings().chat_retention_days if args.days is None else max(0, args.days)
    init_db()
    with open_checkpointer() as checkpointer:
        privacy.backfill(checkpointer)
        counts = privacy.cleanup(checkpointer, days)
    print(f"Chats are kept {days} days after their last message." if days else "Chats are kept forever (0 days).")
    for name, count in counts.items():
        print(f"  deleted {count:>5}  {name.replace('_', ' ')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
