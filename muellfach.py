import re
import html
import time
import logging
from datetime import datetime
import httpx
from config import MUELLFACH_API_V1_URL

logger = logging.getLogger("MuellfachAPI")

# Live diagnostics for Admin Panel
LAST_API_STATUS = {
    "sync": "Not run yet",
    "list": "Not run yet",
}


def format_received_date(val) -> str:
    """Safely converts unix timestamp or string to human-readable date"""
    if not val:
        return ""
    if isinstance(val, (int, float)):
        try:
            return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return str(val)
    return str(val)

def _normalize_mail_summary(item: dict) -> dict:
    """Normalizes mail item from list response so bot handlers work seamlessly"""
    if not isinstance(item, dict):
        return {}
    mid = item.get("id")
    subject = item.get("subject") or "(No Subject)"
    preview = item.get("preview") or ""

    from_val = item.get("from")
    if isinstance(from_val, dict):
        sender_name = from_val.get("name") or from_val.get("email") or "Unknown"
        sender_email = from_val.get("email") or ""
    elif isinstance(from_val, str):
        sender_name = from_val
        sender_email = from_val
    else:
        sender_name = item.get("sender_name") or item.get("sender_email") or "Unknown"
        sender_email = item.get("sender_email") or ""

    rec_at = item.get("received_at")
    date_str = format_received_date(rec_at) or item.get("received_iso") or ""

    return {
        "id": mid,
        "subject": subject,
        "sender_name": sender_name,
        "sender_email": sender_email,
        "received_at": date_str,
        "preview": preview,
        "attachments": item.get("attachments", 0),
        "raw": item,
    }

def _normalize_mail_detail(item: dict) -> dict:
    """Normalizes single mail detail response for full view and OTP extraction"""
    if not isinstance(item, dict):
        return {}
    mid = item.get("id")
    subject = item.get("subject") or "(No Subject)"

    from_val = item.get("from")
    if isinstance(from_val, dict):
        sender_name = from_val.get("name") or from_val.get("email") or "Unknown"
        sender_email = from_val.get("email") or ""
    elif isinstance(from_val, str):
        sender_name = from_val
        sender_email = from_val
    else:
        sender_name = item.get("sender_name") or item.get("sender_email") or "Unknown"
        sender_email = item.get("sender_email") or ""

    rec_at = item.get("received_at")
    date_str = format_received_date(rec_at) or item.get("received_iso") or ""

    body_html = item.get("html") or item.get("body_html", "")
    body_text = item.get("text") or item.get("body_text") or strip_html_tags(body_html) or item.get("text_html", "")

    return {
        "id": mid,
        "subject": subject,
        "sender_name": sender_name,
        "sender_email": sender_email,
        "received_at": date_str,
        "body_text": body_text,
        "body_html": body_html,
        "to": item.get("to", ""),
        "raw": item,
    }

# ────────────────────────────────────────────────────────────────
# Official Müllfach API v1 client — stays INSIDE the published limits
# (https://www.muellfach.de/api-doku):
#   60 requests/hour, 300/day, 10 different inboxes/day,
#   30 checks per inbox per hour (total). New mail is fetched by Müllfach
#   about once per minute, so checking an inbox more often than ~30s is useless.
#
# VERCEL VERSION: every serverless instance shares ONE budget stored in Postgres.
# A request is only sent after an atomic check+record inside a DB transaction
# (advisory lock), so all instances together never go over the limits, no matter
# how many instances or outbound IPs Vercel uses.
# ────────────────────────────────────────────────────────────────

import json as _json
import database as _db

API_HEADERS = {
    "User-Agent": "MailPrimeBot/2.0 (Telegram temp-mail bot)",
    "Accept": "application/json",
}

HOURLY_LIMIT = 60
DAILY_LIMIT = 300
INBOXES_PER_DAY = 10
PER_INBOX_HOURLY = 30

RESERVE_FOR_MANUAL = 8         # keep a few requests for button presses (Refresh / Read)
PER_INBOX_SOFT_CAP = 24        # auto checks stay below the 30/hour per-inbox limit
INBOX_CACHE_SEC = 25.0         # same inbox is never asked twice within 25s
HOT_WINDOW_SEC = 10 * 60       # auto-check an inbox for 10 min after the user used it
AUTO_INTERVAL_SEC = 30.0       # auto-check each waiting inbox every 30s

_BUDGET_LOCK_KEY = 7710002


def _now() -> float:
    return time.time()


async def _state_get(con, k: str):
    row = await con.fetchrow("SELECT num, txt FROM mf_state WHERE k = $1", k)
    return (row[0], row[1]) if row else (None, None)


async def _state_set(con, k: str, num=None, txt=None):
    await con.execute(
        "INSERT INTO mf_state (k, num, txt) VALUES ($1, $2, $3) "
        "ON CONFLICT (k) DO UPDATE SET num = EXCLUDED.num, txt = EXCLUDED.txt",
        k, num, txt,
    )


async def set_api_status(key: str, text: str):
    LAST_API_STATUS[key] = text
    try:
        pool = await _db.get_pool()
        async with pool.acquire() as con:
            await _state_set(con, f"status:{key}", None, text)
    except Exception:
        pass


async def load_api_status() -> dict:
    """Admin panel: latest status written by ANY instance."""
    try:
        rows = await _db.fetch("SELECT k, txt FROM mf_state WHERE k LIKE 'status:%'")
        for r in rows:
            LAST_API_STATUS[r[0].split(":", 1)[1]] = r[1] or ""
    except Exception:
        pass
    return LAST_API_STATUS


async def _counts(con, email: str | None) -> dict:
    row = await con.fetchrow(
        """
        SELECT
          COUNT(*) FILTER (WHERE ts >= now() - interval '1 hour')                          AS hour_used,
          COUNT(*) FILTER (WHERE ts >= now() - interval '1 day')                           AS day_used,
          COUNT(DISTINCT email) FILTER (WHERE ts >= now() - interval '1 day' AND email IS NOT NULL) AS inboxes_used,
          COUNT(*) FILTER (WHERE ts >= now() - interval '1 hour' AND email = $1)           AS inbox_hour,
          BOOL_OR(email = $1 AND ts >= now() - interval '1 day')                           AS inbox_known
        FROM mf_requests
        WHERE ts >= now() - interval '1 day'
        """,
        (email or "").lower() or None,
    )
    pause_until, _ = await _state_get(con, "pause_until")
    srv_rem, _ = await _state_get(con, "server_remaining")
    srv_reset, _ = await _state_get(con, "server_reset")
    now = _now()
    hour_rem = HOURLY_LIMIT - int(row["hour_used"] or 0)
    if srv_rem is not None and srv_reset and now < srv_reset:
        hour_rem = min(hour_rem, int(srv_rem))
    return {
        "hour_used": int(row["hour_used"] or 0),
        "day_used": int(row["day_used"] or 0),
        "hour_rem": hour_rem,
        "day_rem": DAILY_LIMIT - int(row["day_used"] or 0),
        "inboxes_left": INBOXES_PER_DAY - int(row["inboxes_used"] or 0),
        "inbox_hour": int(row["inbox_hour"] or 0),
        "inbox_known": bool(row["inbox_known"]),
        "pause_rem": max(0.0, (pause_until or 0) - now),
        "srv_reset": srv_reset or 0,
    }


async def _wait_seconds(con) -> float:
    c = await _counts(con, None)
    if c["pause_rem"] > 0:
        return c["pause_rem"]
    if c["hour_rem"] <= 0:
        if c["srv_reset"] > _now():
            return c["srv_reset"] - _now() + 1
        oldest = await con.fetchval(
            "SELECT EXTRACT(EPOCH FROM MIN(ts)) FROM mf_requests WHERE ts >= now() - interval '1 hour'")
        return max(1.0, 3600 - (_now() - float(oldest or _now())))
    if c["day_rem"] <= 0:
        oldest = await con.fetchval(
            "SELECT EXTRACT(EPOCH FROM MIN(ts)) FROM mf_requests WHERE ts >= now() - interval '1 day'")
        return max(60.0, 86400 - (_now() - float(oldest or _now())))
    return 0.0


async def _try_spend(email: str | None, manual: bool) -> tuple[bool, str]:
    """Atomic: check every limit and record the request in ONE transaction."""
    email = (email or "").lower() or None
    pool = await _db.get_pool()
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock($1)", _BUDGET_LOCK_KEY)
            if await _wait_seconds(con) > 0:
                return False, "limit"
            c = await _counts(con, email)
            reserve = 0 if manual else RESERVE_FOR_MANUAL
            if c["hour_rem"] <= reserve:
                return False, "hour_budget"
            if c["day_rem"] <= reserve:
                return False, "day_budget"
            if email:
                if not c["inbox_known"] and c["inboxes_left"] <= 0:
                    return False, "inbox_quota"
                cap = PER_INBOX_HOURLY - 2 if manual else PER_INBOX_SOFT_CAP
                if c["inbox_hour"] >= cap:
                    return False, "inbox_budget"
            await con.execute("INSERT INTO mf_requests (email) VALUES ($1)", email)
            # keep the table small
            await con.execute("DELETE FROM mf_requests WHERE ts < now() - interval '2 days'")
    return True, ""


async def _after_response(resp: httpx.Response):
    pool = await _db.get_pool()
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("SELECT pg_advisory_xact_lock($1)", _BUDGET_LOCK_KEY)
            try:
                rem = resp.headers.get("X-RateLimit-Remaining")
                reset = resp.headers.get("X-RateLimit-Reset")
                if rem is not None and reset is not None:
                    await _state_set(con, "server_remaining", float(int(rem)))
                    await _state_set(con, "server_reset", float(reset))
            except Exception:
                pass
            if resp.status_code == 429:
                try:
                    retry_after = float(resp.headers.get("Retry-After", "60") or 60)
                except Exception:
                    retry_after = 60.0
                await _state_set(con, "pause_until", _now() + max(5.0, retry_after))
                await _state_set(con, "server_remaining", 0.0)
                if not resp.headers.get("X-RateLimit-Reset"):
                    await _state_set(con, "server_reset", _now() + max(5.0, retry_after))
                return retry_after
    return None


# ── hot inboxes (the ones a user is waiting on) ────────────────────────────────

async def mark_hot(email: str, seconds: float = HOT_WINDOW_SEC):
    """Call when a user creates / opens / switches to an inbox: auto-checked for 10 min."""
    if not email:
        return
    await _db.execute(
        """
        INSERT INTO mf_hot (email, hot_until, next_auto)
        VALUES ($1, now() + make_interval(secs => $2), now())
        ON CONFLICT (email) DO UPDATE
           SET hot_until = GREATEST(mf_hot.hot_until, EXCLUDED.hot_until)
        """,
        email.lower(), float(seconds),
    )


async def is_hot(email: str) -> bool:
    v = await _db.fetchval("SELECT hot_until > now() FROM mf_hot WHERE email = $1", (email or "").lower())
    return bool(v)


async def hot_remaining_sec(email: str) -> int:
    v = await _db.fetchval(
        "SELECT EXTRACT(EPOCH FROM (hot_until - now())) FROM mf_hot WHERE email = $1", (email or "").lower())
    return max(0, int(v or 0))


async def due_for_auto_check(email: str) -> bool:
    v = await _db.fetchval(
        "SELECT hot_until > now() AND next_auto <= now() FROM mf_hot WHERE email = $1", (email or "").lower())
    return bool(v)


async def claim_auto_check(email: str, delay: float = AUTO_INTERVAL_SEC) -> bool:
    """Atomically take the next auto check for an inbox (two overlapping cron
    invocations can never both check the same inbox in the same 30s slot)."""
    v = await _db.fetchval(
        """
        UPDATE mf_hot SET next_auto = now() + make_interval(secs => $2)
        WHERE email = $1 AND hot_until > now() AND next_auto <= now()
        RETURNING email
        """,
        (email or "").lower(), float(delay),
    )
    return v is not None


async def schedule_next_auto(email: str, delay: float = AUTO_INTERVAL_SEC):
    await _db.execute(
        "UPDATE mf_hot SET next_auto = now() + make_interval(secs => $2) WHERE email = $1",
        (email or "").lower(), float(delay),
    )


async def hot_emails() -> list[str]:
    rows = await _db.fetch("SELECT email FROM mf_hot WHERE hot_until > now()")
    await _db.execute("DELETE FROM mf_hot WHERE hot_until < now() - interval '1 day'")
    return [r[0] for r in rows]


async def get_notified(email: str) -> str | None:
    return await _db.fetchval("SELECT notified FROM mf_hot WHERE email = $1", (email or "").lower())


async def set_notified(email: str, key: str | None):
    await _db.execute("UPDATE mf_hot SET notified = $2 WHERE email = $1", (email or "").lower(), key)


async def get_limit_reason(email: str) -> str | None:
    return await _db.fetchval("SELECT last_reason FROM mf_hot WHERE email = $1", (email or "").lower())


async def _set_limit_reason(email: str | None, reason: str | None):
    if not email:
        return
    try:
        await _db.execute("UPDATE mf_hot SET last_reason = $2 WHERE email = $1", email.lower(), reason)
    except Exception:
        pass


async def inbox_wait_seconds(email: str) -> float:
    """Seconds until this inbox's oldest request of the last hour ages out."""
    oldest = await _db.fetchval(
        "SELECT EXTRACT(EPOCH FROM MIN(ts)) FROM mf_requests "
        "WHERE email = $1 AND ts >= now() - interval '1 hour'", (email or "").lower())
    if not oldest:
        return 60.0
    return max(30.0, float(oldest) + 3600 - _now())


# ── budget info ────────────────────────────────────────────────────────────────

async def is_rate_limited() -> float:
    """Seconds until any request is allowed again (0.0 = allowed now)."""
    pool = await _db.get_pool()
    async with pool.acquire() as con:
        return await _wait_seconds(con)


async def seconds_until_auto_ok() -> float:
    """Rough wait until the auto-checker may spend a request again."""
    pool = await _db.get_pool()
    async with pool.acquire() as con:
        w = await _wait_seconds(con)
        if w > 0:
            return w
        c = await _counts(con, None)
        need = RESERVE_FOR_MANUAL + 1 - c["hour_rem"]
        if need <= 0:
            return 0.0
        rows = await con.fetch(
            "SELECT EXTRACT(EPOCH FROM ts) FROM mf_requests WHERE ts >= now() - interval '1 hour' ORDER BY ts LIMIT $1",
            need,
        )
        if len(rows) >= need:
            return max(1.0, 3600 - (_now() - float(rows[need - 1][0])))
        return 60.0


async def limit_details() -> dict:
    """Admin '📈 Müllfach Limit Today' view."""
    pool = await _db.get_pool()
    async with pool.acquire() as con:
        c = await _counts(con, None)
        pause_until, _ = await _state_get(con, "pause_until")
        wait = await _wait_seconds(con)
    hot = await _db.fetchval("SELECT COUNT(*) FROM mf_hot WHERE hot_until > now()")
    return {
        "hour_used": min(HOURLY_LIMIT, c["hour_used"]),
        "hour_left": max(0, c["hour_rem"]),
        "day_used": min(DAILY_LIMIT, c["day_used"]),
        "day_left": max(0, c["day_rem"]),
        "inboxes_used": INBOXES_PER_DAY - c["inboxes_left"],
        "inboxes_left": max(0, c["inboxes_left"]),
        "paused": c["pause_rem"] > 0,
        "pause_until": pause_until if c["pause_rem"] > 0 else None,
        "wait_seconds": wait,
        "hot": int(hot or 0),
    }


async def budget_summary() -> str:
    pool = await _db.get_pool()
    async with pool.acquire() as con:
        c = await _counts(con, None)
    hot = await _db.fetchval("SELECT COUNT(*) FROM mf_hot WHERE hot_until > now()")
    return (
        f"hour {max(0, c['hour_rem'])}/{HOURLY_LIMIT}, "
        f"day {max(0, c['day_rem'])}/{DAILY_LIMIT}, "
        f"inboxes {max(0, c['inboxes_left'])}/{INBOXES_PER_DAY}, "
        f"waiting inboxes {int(hot or 0)}"
    )


# ── the single gate for every Müllfach request ─────────────────────────────────

async def _api_get(client: httpx.AsyncClient, path: str, params: dict | None,
                   email: str | None, manual: bool, status_key: str):
    ok, reason = await _try_spend(email, manual)
    if not ok:
        await set_api_status(status_key, f"Skipped ({reason}) · {await budget_summary()}")
        await _set_limit_reason(email, reason)
        return None
    try:
        resp = await client.get(f"{MUELLFACH_API_V1_URL}{path}", params=params,
                                headers=API_HEADERS, timeout=8.0)
    except Exception as e:
        await set_api_status(status_key, f"Error: {type(e).__name__}")
        logger.warning(f"Müllfach API {path} error: {e}")
        return None
    ra = await _after_response(resp)
    if resp.status_code == 429:
        await set_api_status(status_key, f"HTTP 429 – pausing {int(ra or 60)}s (Müllfach limit)")
        logger.warning(f"Müllfach API 429 on {path}, pausing {ra}s as requested")
        await _set_limit_reason(email, "limit")
        return None
    try:
        data = resp.json()
    except Exception:
        await set_api_status(status_key, f"HTTP {resp.status_code} (bad JSON)")
        return None
    if resp.status_code != 200 or not data.get("ok"):
        await set_api_status(status_key, f"HTTP {resp.status_code}: {data.get('error') or data.get('message')}")
        return None
    await _set_limit_reason(email, None)
    return data


async def sync_mailbox_with_status(client: httpx.AsyncClient) -> tuple[bool, str]:
    """Kept for compatibility. The official API has no sync call: Müllfach fetches
    new mail by itself about once per minute, so this does nothing and costs nothing."""
    await set_api_status("sync", "Auto (Müllfach fetches mail ~1×/min)")
    return True, "auto"


async def sync_mailbox(client: httpx.AsyncClient):
    ok, _ = await sync_mailbox_with_status(client)
    return ok


async def _cache_get(email: str):
    row = await _db.fetchrow(
        "SELECT EXTRACT(EPOCH FROM (now() - fetched_at)), mails FROM mf_cache WHERE email = $1", email)
    if not row:
        return None, None
    try:
        mails = _json.loads(row[1]) if isinstance(row[1], str) else (row[1] or [])
    except Exception:
        mails = []
    return float(row[0]), mails


async def _cache_put(email: str, mails: list):
    await _db.execute(
        "INSERT INTO mf_cache (email, fetched_at, mails) VALUES ($1, now(), $2::jsonb) "
        "ON CONFLICT (email) DO UPDATE SET fetched_at = now(), mails = EXCLUDED.mails",
        email, _json.dumps(mails, ensure_ascii=False, default=str),
    )


async def get_mailbox_messages(client: httpx.AsyncClient, email: str, since: int = 0,
                               manual: bool = True):
    """Lists mails of an inbox (newest first). A 25s cache per inbox (in the DB, shared
    by all instances) so button spam or the auto-checker never asks Müllfach too often."""
    key = (email or "").lower()
    age, cached = await _cache_get(key)
    if cached is not None and age is not None and age < INBOX_CACHE_SEC:
        return [m for m in cached if (m.get("id") or 0) > since]

    data = await _api_get(client, f"/inbox/{email}", {"limit": 25}, email, manual, "list")
    if data is None:
        if cached is not None:
            return [m for m in cached if (m.get("id") or 0) > since]
        return []
    raw_mails = data.get("mails", []) or []
    mails = [_normalize_mail_summary(m) for m in raw_mails if isinstance(m, dict)]
    for m in mails:
        m.pop("raw", None)          # keep the cache small and JSON-safe
    await _cache_put(key, mails)
    await set_api_status("list", f"OK ({len(mails)} mails)")
    return [m for m in mails if (m.get("id") or 0) > since]


async def get_single_mail(client: httpx.AsyncClient, email: str, mail_id: int, manual: bool = True):
    """Full mail. Müllfach already returns detected codes/links in mail['actions']."""
    data = await _api_get(client, f"/inbox/{email}/{mail_id}", None, email, manual, "mail")
    if not data or not data.get("mail"):
        return None
    d = _normalize_mail_detail(data["mail"])
    actions = data["mail"].get("actions") or {}
    codes = actions.get("codes") or []
    d["api_code"] = str(codes[0]) if codes else None
    links = actions.get("links") or []
    d["api_links"] = [l.get("url") for l in links if isinstance(l, dict) and l.get("url")]
    return d


def strip_html_tags(html_content: str) -> str:
    """Removes script, style and HTML tags, preserves links, and unescapes entities"""
    if not html_content:
        return ""
    # remove scripts and styles
    clean = re.sub(r'<(script|style)[^>]*>[\s\S]*?</\1>', '', html_content, flags=re.IGNORECASE)
    # preserve links
    def _link_sub(m):
        href = m.group(1).strip()
        label = re.sub(r'<[^>]+>', '', m.group(2)).strip()
        if not label or label.lower() in ('click here', 'link', 'here', 'verify', 'confirm'):
            return f" {href} "
        if href in label:
            return f" {label} "
        return f" {label} ({href}) "
    clean = re.sub(r'<a\s+[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>([\s\S]*?)</a>', _link_sub, clean, flags=re.IGNORECASE)
    # replace block elements with newlines
    clean = re.sub(r'<(?:br|p|div|tr|li|h[1-6])[\s/]*>', '\n', clean, flags=re.IGNORECASE)
    # strip remaining tags
    clean = re.sub(r'<[^>]+>', ' ', clean)
    # decode HTML entities
    text = html.unescape(clean)
    # normalize whitespace
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    return '\n'.join(lines)

STOPWORDS = {
    'lautet', 'please', 'thanks', 'verify', 'verifying', 'action', 'support',
    'security', 'account', 'expire', 'expires', 'minutes', 'seconds', 'button',
    'client', 'device', 'request', 'browser', 'system', 'service', 'online',
    'portal', 'update', 'status', 'sender', 'domain', 'mailer', 'notice'
}

def clean_val(val: str) -> str:
    """Removes whitespace and hyphens from code string"""
    if not val:
        return ""
    return re.sub(r'[\s\-]+', '', val).strip()

def is_valid_otp(val: str) -> bool:
    """Validates extracted code: filters out years, lengths, and non-code words"""
    if not val:
        return False
    if val.isdigit():
        if len(val) == 4 and int(val) in range(1950, 2035):
            return False
        if len(val) < 4 or len(val) > 8:
            return False
    elif len(val) < 4 or len(val) > 10:
        return False
    if val.lower() in STOPWORDS:
        return False
    return True

def extract_otp_code(text: str, html_content: str = "") -> str | None:
    """
    Universal OTP/Code extractor supporting all global services and languages
    (Instagram, WhatsApp, Google, Facebook, Microsoft, Telegram, TikTok, Netflix,
     Binance, Steam, Discord, Apple, Amazon, OpenAI, Banks, etc.).
    """
    if not text and not html_content:
        return None

    combined_raw = f"{text or ''} {html_content or ''}"
    clean = re.sub(r'https?://\S+', ' ', combined_raw)
    clean = re.sub(r'<[^>]+>', ' ', clean)
    clean = re.sub(r'[\r\n\t]+', ' ', clean)

    # 1. Provider-prefixed codes: G-123456, FB-12345, V-123456, etc.
    m = re.search(r'\b([A-Z]{1,4}-[0-9]{4,8})\b', clean)
    if m:
        return m.group(1)

    # 2. Instagram: any 6-digit number in an Instagram email
    if 'instagram' in clean.lower():
        ig_any = re.search(r'\b([0-9]{3}\s?[0-9]{3})\b', clean)
        if ig_any and is_valid_otp(clean_val(ig_any.group(1))):
            return clean_val(ig_any.group(1))

    # 3. WhatsApp: 123-456 or 123 456
    if 'whatsapp' in clean.lower():
        wa = re.search(r'\b([0-9]{3}[-\s][0-9]{3})\b', clean)
        if wa and is_valid_otp(clean_val(wa.group(1))):
            return clean_val(wa.group(1))

    # 4. Steam Guard code: 5 uppercase letters/digits
    if 'steam' in clean.lower():
        stm = re.search(r'\b([A-Z0-9]{5})\b', clean)
        if stm and not stm.group(1).isdigit() and stm.group(1).lower() not in STOPWORDS:
            return stm.group(1)

    # 5. Telegram code: 5 digits
    if 'telegram' in clean.lower():
        tg = re.search(r'\b([0-9]{5})\b', clean)
        if tg and is_valid_otp(clean_val(tg.group(1))):
            return clean_val(tg.group(1))

    # 6. HTML visual highlights (Large fonts, header tags, code tags)
    if html_content:
        hl = re.search(
            r'(?:font-size:\s*(?:[2-9]\d|[1-9]\d{2})px|letter-spacing)[^>]*>[\s\n\r]*([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})[\s\n\r]*<',
            html_content,
            re.IGNORECASE,
        )
        if hl and is_valid_otp(clean_val(hl.group(1))):
            return clean_val(hl.group(1))
        hl_tag = re.search(
            r'<(?:h[1-3]|code|big|strong)\b[^>]*>[\s\n\r]*([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})[\s\n\r]*</(?:h[1-3]|code|big|strong)>',
            html_content,
            re.IGNORECASE,
        )
        if hl_tag and is_valid_otp(clean_val(hl_tag.group(1))):
            return clean_val(hl_tag.group(1))

    # 7. Multilingual Keyword Proximity Patterns
    # Covers: English, German, Bengali, Russian, Spanish, French, Italian, Turkish, Hindi, etc.
    kw_core = (
        r'(?:verification|security|confirm(?:ation)?|one[- ]time|bestätigung|sicherheit|'
        r'prüf|verif|código|clave|kod|auth(?:entication)?|login|sign[- ]in|aktiv|access|'
        r'validation|einmalkennwort|passcode|passwort|password|'
        r'код|подтвержд|проверочн|пароль|'
        r'কোড|ওটিপি|পিন|'
        r'\bcode\b|\botp\b|\bpin\b)'
    )

    # 7A. Number before keyword: '123456 is your verification code', '849201 ist Ihr Amazon Einmalkennwort'
    m_before = re.search(
        r'\b([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\b[\s\w\W]{0,35}?'
        r'(?:is|ist|es|to|for|dein|ihr|your|le|la|ва|это|হলো|হল|হয়)?[\s:=-]*'
        + kw_core,
        clean,
        re.IGNORECASE,
    )
    if m_before and is_valid_otp(clean_val(m_before.group(1))):
        return clean_val(m_before.group(1))

    # 7B. Keyword before number: 'code: 123456', 'verification code 123456', 'код: 123456'
    m_after = re.search(
        kw_core
        + r'[\s\w\W]{0,35}?'
        r'[:\s=—–#-]+\s*'
        r'([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3}|(?=[A-Z0-9]*[0-9])(?=[A-Z0-9]*[A-Z])[A-Z0-9]{5,8})\b',
        clean,
        re.IGNORECASE,
    )
    if m_after and is_valid_otp(clean_val(m_after.group(1))):
        return clean_val(m_after.group(1))

    # 8. Action phrases: 'enter 123456', 'use 123456', 'with 123456', 'geben sie 123456'
    m_action = re.search(
        r'\b(?:use|enter|input|geben\s+sie|utilisez|ingrese|with|mit|avec|c)\s+[:\s]*'
        r'([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\b',
        clean,
        re.IGNORECASE,
    )
    if m_action and is_valid_otp(clean_val(m_action.group(1))):
        return clean_val(m_action.group(1))

    # 9. Short subject line checks (pure digits or code in subject)
    if len(clean) < 120:
        if re.match(r'^\s*([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\s*$', clean):
            return clean_val(clean)
        has_subj_kw = bool(re.search(kw_core, clean, re.IGNORECASE))
        if has_subj_kw:
            subj_m = re.search(r'\b([0-9]{4,8}|[0-9]{3}[-\s][0-9]{3})\b', clean)
            if subj_m and is_valid_otp(clean_val(subj_m.group(1))):
                return clean_val(subj_m.group(1))

    # 10. Fallback: If email has ANY verification intent, pick the most prominent 4-8 digit number
    has_verify_intent = bool(re.search(
        r'(?:verify|verification|confirm|security|code|otp|pin|bestätig|sicherheit|einmalkennwort|код|কোড)',
        clean,
        re.IGNORECASE,
    ))
    if has_verify_intent:
        for p in [r'\b([0-9]{6}|[0-9]{3}[-\s][0-9]{3})\b', r'\b([0-9]{5})\b', r'\b([0-9]{4})\b', r'\b([0-9]{7,8})\b']:
            fb = re.search(p, clean)
            if fb and is_valid_otp(clean_val(fb.group(1))):
                return clean_val(fb.group(1))

    return None

KNOWN_SERVICES = [
    ("AdsPower", "⚡", ["adspower"]),
    ("Instagram", "📸", ["instagram"]),
    ("WhatsApp", "💬", ["whatsapp"]),
    ("Google", "🇬", ["google", "gmail", "youtube"]),
    # Meta account mails (also sent from facebookmail.com) are used for Instagram too
    ("Meta / Instagram", "📸", [r"\bmeta\b", "account.meta.com", "metamail.com", r"\bmeta account", "accountscenter"]),
    ("Facebook", "👥", [r"\bfacebook\b", "facebookmail"]),
    ("Telegram", "✈️", ["telegram"]),
    ("TikTok", "🎵", ["tiktok", "byteplus"]),
    ("X (Twitter)", "✖️", ["twitter", r"\bx\b"]),
    ("Binance", "🪙", ["binance"]),
    ("Bybit", "🪙", ["bybit"]),
    ("Steam", "🎮", ["steam", "valvesoftware"]),
    ("Discord", "🎮", ["discord"]),
    ("Microsoft", "🪟", ["microsoft", "outlook", "azure"]),
    ("Netflix", "🎬", ["netflix"]),
    ("Amazon", "📦", ["amazon", "aws"]),
    ("Apple", "🍎", ["apple", "icloud"]),
    ("OpenAI", "🤖", ["openai", "chatgpt"]),
    ("Uber", "🚗", ["uber"]),
    ("PayPal", "💳", ["paypal"]),
    ("GitHub", "🐙", ["github"]),
    ("LinkedIn", "💼", ["linkedin"]),
    ("Spotify", "🎧", ["spotify"]),
    ("Roblox", "🧱", ["roblox"]),
    ("Snapchat", "👻", ["snapchat"]),
    ("Pinterest", "📌", ["pinterest"]),
    ("Reddit", "🤖", ["reddit"]),
]

GENERIC_NAMES = {
    "unknown", "noreply", "no-reply", "notification", "notifications",
    "support", "service", "team", "info", "mailer", "system", "admin", "mail"
}

_META_HINT_RE = re.compile(r"\binstagram\b|\bmeta\b(?!\s+platforms)|accounts\s*cent(?:er|re)|account\.meta\.com", re.I)
_FB_ONLY_RE = re.compile(r"\bfacebook\b", re.I)


def detect_service_info(sender: str, subject: str, body: str = "", sender_email: str = "") -> tuple[str, str]:
    """
    Brand label for a mail. Meta account mails come from facebookmail.com too, but
    are mostly used for Instagram/Meta accounts, so they are shown as
    "Meta / Instagram". "Facebook" only when the mail clearly talks about Facebook
    and nothing about Meta/Instagram.
    """
    name, icon = _detect_service_raw(sender, subject, body)
    if name == "Instagram":
        return name, icon
    sender_all = f"{sender or ''} {sender_email or ''}".lower()
    from_meta_family = (
        name in ("Facebook", "Meta / Instagram")
        or "facebookmail" in sender_all
        or re.search(r"\bmeta\b|metamail|\bfacebook\b", sender_all)
    )
    if not from_meta_family:
        return name, icon
    text = f"{subject or ''} {body or ''}"
    if re.search(r"\bmeta\b", sender_all) or _META_HINT_RE.search(text):
        return "Meta / Instagram", "📸"
    if _FB_ONLY_RE.search(f"{sender or ''} {text}"):
        return "Facebook", "👥"
    return "Meta / Instagram", "📸"


def _detect_service_raw(sender: str, subject: str, body: str = "") -> tuple[str, str]:
    """
    Accurately detects service brand name and icon.
    Prioritizes sender and subject so footer links (like 'Follow us on Facebook')
    never misidentify the brand.
    """
    sender_clean = str(sender or "").strip()
    subject_clean = str(subject or "").strip()

    # 1. Strip URLs and footer social invite phrases from body
    body_clean = re.sub(r'https?://\S+', ' ', str(body or ''))
    body_clean = re.sub(r'(?:follow|contact|find|join)\s+us\s+(?:on|via|at)[^.\n\r]+', ' ', body_clean, flags=re.IGNORECASE)

    # 2. Primary check: sender + subject
    pri_text = f"{sender_clean} {subject_clean}".lower()
    for name, icon, patterns in KNOWN_SERVICES:
        for p in patterns:
            pattern = p if p.startswith(r"\b") else re.escape(p)
            if re.search(pattern, pri_text, re.IGNORECASE):
                return name, icon

    # 3. Secondary check: clean body
    for name, icon, patterns in KNOWN_SERVICES:
        for p in patterns:
            pattern = p if p.startswith(r"\b") else r"\b" + re.escape(p) + r"\b"
            if re.search(pattern, body_clean, re.IGNORECASE):
                return name, icon

    # 4. Smart Brand Extractor from sender or email domain
    if sender_clean and sender_clean.lower() not in GENERIC_NAMES and not sender_clean.isdigit():
        if "@" in sender_clean:
            domain_part = sender_clean.split("@")[-1].split(".")[0]
            if domain_part.lower() not in GENERIC_NAMES and len(domain_part) >= 3:
                return domain_part.title(), "🔑"
        else:
            s_name = re.sub(r'[^a-zA-Z0-9\s]', '', sender_clean).strip()
            if s_name and s_name.lower() not in GENERIC_NAMES and len(s_name) <= 25:
                return s_name.title(), "🔑"

    # 5. Smart Brand from Subject: e.g. "AdsPower Sign Up..."
    first_word = subject_clean.split()[0] if subject_clean else ""
    first_word_clean = re.sub(r'[^a-zA-Z0-9]', '', first_word).strip()
    if first_word_clean and first_word_clean.lower() not in GENERIC_NAMES and len(first_word_clean) >= 3:
        if first_word_clean.lower() not in {"your", "the", "new", "welcome", "please", "confirm", "verify", "security"}:
            return first_word_clean.title(), "🔑"

    return "", "🔑"


LINK_BLACKLIST_RE = re.compile(
    r'(?:unsubscribe|opt[-_]?out|privacy|terms|policy|cookie|help\.|support\.|/help|/support|/faq|'
    r'facebook\.com|fb\.com|twitter\.com|x\.com|instagram\.com|linkedin\.com|youtube\.com|'
    r'tiktok\.com|t\.me/|telegram\.me|discord\.gg|play\.google\.com|apps\.apple\.com|'
    r'/download\b|\.(?:png|jpe?g|gif|svg|webp|ico|css|js)(?:\?|$))',
    re.IGNORECASE,
)

VERIFY_LABEL_RE = re.compile(
    r'(?:verify|confirm|activate|activation|validate|accept\s+invite|complete\s+(?:sign|reg)|'
    r'reset\s+password|sign\s*in|log\s*in|magic\s+link|click\s+here|continue|get\s+started|'
    r'bestätigen|verifizieren|aktivieren|ভেরিফাই|কনফার্ম)',
    re.IGNORECASE,
)

VERIFY_URL_RE = re.compile(
    r'(?:verify|confirm|activate|activation|validate|token=|oobcode=|magic|one[-_]?time|'
    r'email[-_]?verif|confirm[-_]?email|verify[-_]?email|auth/callback|action=verify|'
    r'signup/confirm|account/confirm|reset[-_]?password)',
    re.IGNORECASE,
)


def _clean_candidate_url(raw_url: str) -> str:
    url = html.unescape(raw_url or "").strip()
    url = url.rstrip(".,;)]}'\"")
    if not url.startswith(("http://", "https://")) or " " in url or len(url) > 2000:
        return ""
    return url


def extract_verification_link(text: str, html_content: str = "") -> str | None:
    """
    Extracts the primary verification / confirmation / magic-login link from an email,
    ignoring unsubscribe, social media, image, and help/footer links.
    """
    if not text and not html_content:
        return None

    best_url = None
    best_score = 0

    # 1. Inspect HTML <a> tags first (buttons and links have clear labels)
    if html_content:
        for m in re.finditer(
            r'<a\s+[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>([\s\S]*?)</a>',
            html_content,
            re.IGNORECASE,
        ):
            url = _clean_candidate_url(m.group(1))
            if not url or LINK_BLACKLIST_RE.search(url):
                continue
            label = html.unescape(re.sub(r'<[^>]+>', ' ', m.group(2))).strip()
            if LINK_BLACKLIST_RE.search(label):
                continue

            score = 0
            if VERIFY_LABEL_RE.search(label):
                score += 5
            if VERIFY_URL_RE.search(url):
                score += 4
            if "?" in url and len(url) > 35:
                score += 1

            if score >= 4 and score > best_score:
                best_score = score
                best_url = url

    if best_url and best_score >= 5:
        return best_url

    # 2. Scan plain text & HTML URLs for explicit verification URL patterns
    combined = f"{text or ''}\n{html_content or ''}"
    for m in re.finditer(r'https?://[^\s"\'<>()]+', combined):
        url = _clean_candidate_url(m.group(0))
        if not url or LINK_BLACKLIST_RE.search(url):
            continue
        if VERIFY_URL_RE.search(url):
            score = 4 + (1 if "?" in url and len(url) > 35 else 0)
            if score > best_score:
                best_score = score
                best_url = url

    return best_url
