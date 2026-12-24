"""Send one test email with your current .env settings, and explain what's wrong if it fails.

    python -m scripts.send_test_email you@gmail.com

Run it after changing EMAIL_BACKEND or the SMTP / Resend / Brevo settings, before relying on password
resets, email confirmations and invites.
"""
import argparse
import sys

from app.config import get_settings
from app.email.service import Email, deliver, explain

SETUP_HELP = """
Emails aren't being sent: EMAIL_BACKEND is "console", so they only appear at http://127.0.0.1:8000/dev/outbox.

To really send them, pick one and put it in .env, then run this command again:

  Gmail (quickest for testing; up to about 500 a day):
    EMAIL_BACKEND=smtp
    SMTP_HOST=smtp.gmail.com
    SMTP_PORT=587
    SMTP_USERNAME=you@gmail.com
    SMTP_PASSWORD=<16-character App Password from myaccount.google.com/apppasswords>
    EMAIL_FROM=Support <you@gmail.com>

  Resend or Brevo (for a live site; they send over HTTPS, which cloud hosts don't block):
    EMAIL_BACKEND=resend            or   EMAIL_BACKEND=brevo
    RESEND_API_KEY=re_...           or   BREVO_API_KEY=xkeysib-...
    EMAIL_FROM=Support <no-reply@yourdomain.com>    (an address on a domain you verified with them)
"""


def main() -> int:
    parser = argparse.ArgumentParser(description="Send one test email.")
    parser.add_argument("to", help="where to send it (your own address)")
    args = parser.parse_args()
    settings = get_settings()

    if settings.email_backend == "console":
        print(SETUP_HELP)
        return 1
    print(f"Sending a test email with EMAIL_BACKEND={settings.email_backend} from {settings.smtp_from} "
          f"to {args.to} ...")
    try:
        deliver(Email(to=args.to, subject="Test email from your support system", kind="test",
                      text="It works. Password resets, email confirmations and team invites will be sent "
                           "the same way.\n"))
    except Exception as exc:
        print(f"\nFAILED: {explain(exc)}")
        return 1
    print("\nSent. Check the inbox, and the spam folder, of", args.to)
    print("If it landed in spam: send from an address on your own domain and set up SPF and DKIM with your "
          "email provider.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
