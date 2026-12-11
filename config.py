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

# Neon / Vercel Postgres sets POSTGRES_URL (pooled) and DATABASE_URL automatically
DATABASE_URL = (
    os.getenv("POSTGRES_URL")
    or os.getenv("DATABASE_URL")
    or os.getenv("POSTGRES_URL_NON_POOLING")
    or ""
)

# Domain & Platform Configuration
DOMAIN = os.getenv("DOMAIN", "muellfach.de")
MUELLFACH_BASE_URL = os.getenv("MUELLFACH_BASE_URL", f"https://www.{DOMAIN}")
MUELLFACH_API_V1_URL = f"{MUELLFACH_BASE_URL}/api/v1"

# Email Retention Days
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "10"))
