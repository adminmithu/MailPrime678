"""One-time setup: GET /api/setup?key=CRON_SECRET
Points the Telegram webhook at this deployment (with the secret token) and creates DB tables."""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import logging
from http.server import BaseHTTPRequestHandler

from api._common import cron_key_ok, run, send

logger = logging.getLogger("setup")


async def _setup(base_url: str):
    import bot
    import database
    app = await bot.build_application()
    try:
        url = f"{base_url}/api/telegram"
        ok = await app.bot.set_webhook(
            url=url,
            secret_token=os.getenv("WEBHOOK_SECRET", ""),
            allowed_updates=["message", "callback_query"],
            drop_pending_updates=False,
            max_connections=20,
        )
        await bot.set_bot_commands(app)
        info = await app.bot.get_webhook_info()
        users = await database.fetchval("SELECT COUNT(*) FROM users")
        return {
            "ok": bool(ok),
            "webhook_url": info.url,
            "pending_updates": info.pending_update_count,
            "last_error": info.last_error_message,
            "bot": app.bot.bot.username,
            "users_in_database": users,
        }
    finally:
        await app.shutdown()
        await database.close_pool()


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if not cron_key_ok(self):
            send(self, 401, {"ok": False, "error": "bad key"})
            return
        if not os.getenv("WEBHOOK_SECRET"):
            send(self, 500, {"ok": False, "error": "WEBHOOK_SECRET is not set in Vercel env"})
            return
        host = self.headers.get("x-forwarded-host") or self.headers.get("host") or ""
        base = os.getenv("PUBLIC_URL") or (f"https://{host}" if host else "")
        if not base:
            send(self, 500, {"ok": False, "error": "cannot detect deployment URL, set PUBLIC_URL"})
            return
        try:
            send(self, 200, run(_setup(base.rstrip("/"))))
        except Exception as e:
            logger.error(f"setup failed: {e}", exc_info=True)
            send(self, 500, {"ok": False, "error": f"{type(e).__name__}: {e}"[:300]})

    def log_message(self, format, *args):
        pass
