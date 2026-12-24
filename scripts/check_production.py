"""Check whether your settings are ready for real customers, and what to change if not.

    python -m scripts.check_production

Reads the same settings as the app (.env and environment variables). With APP_ENV=production the app
refuses to start until every "must" item passes.
"""
import sys

from app.config import get_settings
from app.production import checks


def main() -> int:
    settings = get_settings()
    results = checks(settings)
    print(f"APP_ENV={settings.app_env}\n")
    for c in results:
        mark = "ok  " if c.ok else ("MUST" if c.required else "tip ")
        print(f"[{mark}] {c.label}")
        if not c.ok:
            print(f"       {c.fix}")
    must = [c for c in results if c.required and not c.ok]
    print()
    if must:
        print(f"Not ready: {len(must)} thing(s) to fix before going live.")
        return 1
    print("Ready for production settings-wise. Also: run the tests, send a test email "
          "(python -m scripts.send_test_email you@example.com), and set up database backups.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
