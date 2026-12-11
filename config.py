import os

try:
    from dotenv import load_dotenv
    load_dotenv()
except Exception:
    pass

# ── Secrets: set ONLY in Vercel → Project → Settings → Environment Variables ──
BOT_TOKEN = os.getenv("BOT_TOKEN", "")
ADMIN_ID = int(os.getenv("ADMIN_ID", "8929349073"))
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")   # Telegram sends it back in a header
CRON_SECRET = os.getenv("CRON_SECRET", "")         # protects /api/cron and /api/setup

# Neon / Vercel Postgres sets POSTGRES_URL / DATABASE_URL automatically.
# A Vercel "Connection Name" prefix (e.g. STORAGE_DATABASE_URL) is also accepted.
def _find_db_url():
    for k in ("POSTGRES_URL", "DATABASE_URL", "POSTGRES_URL_NON_POOLING"):
        if os.getenv(k):
            return os.getenv(k)
    for suffix in ("_POSTGRES_URL", "_DATABASE_URL", "_POSTGRES_URL_NON_POOLING"):
        for k, v in sorted(os.environ.items()):
            if k.endswith(suffix) and v and v.startswith(("postgres://", "postgresql://")):
                return v
    return ""

DATABASE_URL = _find_db_url()

# Domain & Platform Configuration
DOMAIN = os.getenv("DOMAIN", "muellfach.de")
MUELLFACH_BASE_URL = os.getenv("MUELLFACH_BASE_URL", f"https://www.{DOMAIN}")
MUELLFACH_API_V1_URL = f"{MUELLFACH_BASE_URL}/api/v1"

# Email Retention Days
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "10"))
