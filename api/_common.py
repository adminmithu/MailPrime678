"""Shared helpers for the Vercel serverless functions."""
import asyncio
import hmac
import json
import logging
import os
import sys
from urllib.parse import urlsplit, parse_qs

# Project root (bot.py, database.py, ...) is one level up
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

logging.basicConfig(format="%(asctime)s - %(name)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)


def run(coro):
    """Fresh event loop per invocation (Vercel may freeze/reuse the process)."""
    return asyncio.run(coro)


def query(handler) -> dict:
    return {k: v[0] for k, v in parse_qs(urlsplit(handler.path).query).items()}


def secret_ok(given: str | None, expected: str | None) -> bool:
    if not expected or not given:
        return False
    return hmac.compare_digest(given.encode(), expected.encode())


def cron_key_ok(handler) -> bool:
    expected = os.getenv("CRON_SECRET", "")
    given = query(handler).get("key")
    auth = handler.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        given = given or auth[7:].strip()
    return secret_ok(given, expected)


def send(handler, code: int, body, ctype: str = "application/json; charset=utf-8"):
    if not isinstance(body, (bytes, str)):
        body = json.dumps(body, ensure_ascii=False, indent=1, default=str)
    if isinstance(body, str):
        body = body.encode("utf-8")
    handler.send_response(code)
    handler.send_header("Content-Type", ctype)
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
