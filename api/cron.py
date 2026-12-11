"""Auto inbox checker: GET /api/cron?key=CRON_SECRET  (call every 1 minute from cron-job.org).
Checks inboxes users are waiting on, waits ~30s, checks again, returns (< 60s)."""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

import logging
import time
from http.server import BaseHTTPRequestHandler

from api._common import cron_key_ok, run, send

logger = logging.getLogger("cron")


class handler(BaseHTTPRequestHandler):
    def _do(self):
        if not cron_key_ok(self):
            send(self, 401, {"ok": False, "error": "bad key"})
            return
        t0 = time.time()
        try:
            import bot
            rounds = run(bot.cron_entry(rounds=2, gap=30.0))
            send(self, 200, {"ok": True, "rounds": rounds, "seconds": round(time.time() - t0, 1)})
        except Exception as e:
            logger.error(f"cron failed: {e}", exc_info=True)
            send(self, 500, {"ok": False, "error": type(e).__name__})

    do_GET = _do
    do_POST = _do

    def log_message(self, format, *args):
        pass
