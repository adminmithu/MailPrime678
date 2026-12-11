"""Health page: GET /  or /api  → shows the bot is alive and the DB answers."""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from http.server import BaseHTTPRequestHandler

from api._common import run, send


async def _check():
    import database
    try:
        users = await database.fetchval("SELECT COUNT(*) FROM users")
        hot = await database.fetchval("SELECT COUNT(*) FROM mf_hot WHERE hot_until > now()")
        return {"database": "ok", "users": users, "waiting_inboxes": hot}
    except Exception as e:
        return {"database": f"error: {type(e).__name__}"}
    finally:
        await database.close_pool()


from config import DATABASE_URL  # noqa: E402

def _route(path: str):
    """Vercel sends every path to this file, so dispatch to the right handler."""
    p = path.split("?", 1)[0].rstrip("/")
    if p.endswith("/telegram") or p.endswith("/telegram.py"):
        from api import telegram as m
    elif p.endswith("/cron") or p.endswith("/cron.py"):
        from api import cron as m
    elif p.endswith("/setup") or p.endswith("/setup.py"):
        from api import setup as m
    else:
        return None
    return m.handler


class handler(BaseHTTPRequestHandler):
    def do_POST(self):
        h = _route(self.path)
        if h is not None and hasattr(h, "do_POST"):
            return h.do_POST(self)
        send(self, 405, {"ok": False, "error": "method not allowed"})

    def do_GET(self):
        h = _route(self.path)
        if h is not None and hasattr(h, "do_GET"):
            return h.do_GET(self)
        info = {
            "ok": True,
            "service": "MailPrime bot on Vercel",
            "env": {k: bool(os.getenv(k)) for k in ("BOT_TOKEN", "ADMIN_ID", "WEBHOOK_SECRET", "CRON_SECRET")},
            "postgres_url_set": bool(DATABASE_URL),
        }
        info.update(run(_check()))
        send(self, 200, info)

    def log_message(self, format, *args):
        pass
