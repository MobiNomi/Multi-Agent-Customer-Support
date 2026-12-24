"""Check every external connection: `python -m scripts.check_connections`."""
import sys

from app.config import get_settings
from app.database.connection import check_db, get_engine, init_db, session_scope
from app.database.models import STAFF_ROLES, Business, Customer, KnowledgeDoc
from app.llm import check_llm
from app.memory import count_conversations, open_checkpointer


def main() -> int:
    settings = get_settings()
    ok = True

    url = get_engine().url.render_as_string(hide_password=True)
    if check_db():
        init_db()
        with session_scope() as s:
            customers = s.query(Customer).filter(Customer.role == "customer").count()
            staff = s.query(Customer).filter(Customer.role.in_(STAFF_ROLES)).count()
            businesses = [(b.name, b.slug, s.query(KnowledgeDoc).filter(KnowledgeDoc.business_id == b.id).count())
                          for b in s.query(Business).order_by(Business.created_at)]
        print(f"[ok]   database  {url}  ({len(businesses)} businesses, {customers} customers, {staff} team accounts)")
        if customers == 0:
            print("       empty: run `python -m app.database.seed` or start the API with SEED_DEMO_DATA=true")
        with session_scope() as s:
            can_sign_in = s.query(Customer).filter(Customer.password_hash.isnot(None),
                                                   Customer.role == "customer").count()
        secret = "AUTH_SECRET set" if settings.auth_secret else "AUTH_SECRET missing: everyone is signed out on restart"
        tag = "[ok]  " if settings.auth_secret else "[warn]"
        print(f"{tag} sign-in   {can_sign_in} of {customers} customers have a password; {secret}")
        if staff:
            print(f"[ok]   staff     {staff} team account{'s' if staff != 1 else ''} for the console at /staff")
        else:
            print("[warn] staff     no team accounts: create a business at /setup, or run "
                  "`python -m scripts.create_business`")
        for name, slug, docs in businesses:
            tag = "[ok]  " if docs else "[warn]"
            extra = "" if docs else "  no documents yet: add some at /setup"
            print(f"{tag} business  {name}  /b/{slug}  ({docs} documents){extra}")
    else:
        ok = False
        print(f"[FAIL] database  {url}  unreachable")

    try:
        with open_checkpointer() as saver:
            n = count_conversations(saver)
        where = {"sqlite": settings.memory_db_path, "postgres": "Postgres"}.get(settings.memory_backend,
                                                                               "RAM (lost on restart)")
        print(f"[ok]   memory    {settings.memory_backend}  {where}  ({n} saved conversations)")
    except Exception as exc:
        ok = False
        print(f"[FAIL] memory    {settings.memory_backend}  {type(exc).__name__}: {exc}")

    try:
        reply = check_llm()
        print(f"[ok]   groq      model={settings.llm_model}  reply={reply!r}")
    except Exception as exc:
        ok = False
        print(f"[FAIL] groq      model={settings.llm_model}  {type(exc).__name__}: {exc}")
    if settings.llm_fallback_model:
        print(f"[ok]   backup    model={settings.llm_fallback_model} (used when the main model is busy)")
    else:
        print("[warn] backup    no LLM_FALLBACK_MODEL: when the main model is busy, customers wait")

    from app.email.service import check as check_email
    sending, detail = check_email()
    if sending:
        print(f"[ok]   email     {detail}")
    elif settings.email_backend == "console":
        print(f"[warn] email     {detail}. Set it up: python -m scripts.send_test_email you@example.com")
    else:
        ok = False
        print(f"[FAIL] email     {detail}")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
