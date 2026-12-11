"""Telegram webhook: POST /api/telegram  (GET shows a tiny health text)."""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import json
import logging
from http.server import BaseHTTPRequestHandler

from api._common import run, secret_ok, send  # noqa: E402  (sets sys.path)

logger = logging.getLogger("webhook")


class handler(BaseHTTPRequestHandler):
    def do_GET(self):
        send(self, 200, {"ok": True, "service": "MailPrime Telegram webhook"})

    def do_POST(self):
        if not secret_ok(self.headers.get("X-Telegram-Bot-Api-Secret-Token"), os.getenv("WEBHOOK_SECRET", "")):
            send(self, 401, {"ok": False, "error": "bad secret"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            send(self, 400, {"ok": False, "error": "bad json"})
            return
        try:
            import bot
            run(bot.process_update_json(data))
        except Exception as e:
            # Always answer 200, otherwise Telegram re-sends the same update again and again
            logger.error(f"update failed: {e}", exc_info=True)
        send(self, 200, {"ok": True})

    def log_message(self, format, *args):
        pass
