"""Postgres (Neon / Vercel Postgres) storage for MailPrime on Vercel.

Same function names as the old aiosqlite version, so bot.py barely changes.
Works in a serverless function: one small asyncpg pool per event loop,
tables are created automatically on first use.
"""
import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

import asyncpg

from config import DATABASE_URL, RETENTION_DAYS

logger = logging.getLogger("Database")

_POOLS: dict[int, asyncpg.Pool] = {}
_POOL_LOCKS: dict[int, asyncio.Lock] = {}
_SCHEMA_DONE = False   # per warm instance; tables only need creating once


def _clean_dsn(url: str) -> str:
    """asyncpg only understands some query params; keep sslmode, drop the rest
    (Neon adds channel_binding, Prisma-style URLs add pgbouncer=...)."""
    if not url:
        raise RuntimeError("POSTGRES_URL / DATABASE_URL is not set (Vercel → Storage → Neon → Connect)")
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]
    parts = urlsplit(url)
    q = [(k, v) for k, v in parse_qsl(parts.query) if k == "sslmode"]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(q), ""))


def _ts(v) -> str | None:
    """Timestamps are handed to bot.py as 'YYYY-MM-DD HH:MM:SS' (UTC) like SQLite did."""
    if v is None:
        return None
    if isinstance(v, datetime):
        if v.tzinfo:
            v = v.astimezone(timezone.utc)
        return v.strftime("%Y-%m-%d %H:%M:%S")
    return str(v)


SCHEMA_SQL = [
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY,
        active_email TEXT,
        auto_forward INTEGER DEFAULT 1,
        created_at TIMESTAMPTZ DEFAULT now()
    )
    """,
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS username TEXT",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS total_mails_created INTEGER DEFAULT 0",
    "ALTER TABLE users ADD COLUMN IF NOT EXISTS is_banned INTEGER DEFAULT 0",
    """
    CREATE TABLE IF NOT EXISTS saved_emails (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT,
        email TEXT,
        username TEXT,
        created_at TIMESTAMPTZ DEFAULT now(),
        UNIQUE (user_id, email)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS seen_messages (
        email TEXT,
        message_id BIGINT,
        otp TEXT,
        seen_at TIMESTAMPTZ DEFAULT now(),
        PRIMARY KEY (email, message_id)
    )
    """,
    "ALTER TABLE seen_messages ADD COLUMN IF NOT EXISTS otp TEXT",
    """
    CREATE TABLE IF NOT EXISTS user_messages_log (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT,
        email TEXT,
        message_id BIGINT,
        has_otp INTEGER DEFAULT 0,
        received_date DATE DEFAULT CURRENT_DATE,
        created_at TIMESTAMPTZ DEFAULT now()
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_uml_user_date ON user_messages_log (user_id, received_date)",
    "CREATE INDEX IF NOT EXISTS idx_seen_msgid ON seen_messages (message_id)",
    # Conversation state (login / broadcast / direct message) survives between invocations
    """
    CREATE TABLE IF NOT EXISTS conv_state (
        conv_name TEXT,
        chat_id BIGINT,
        user_id BIGINT,
        state TEXT,
        updated_at TIMESTAMPTZ DEFAULT now(),
        PRIMARY KEY (conv_name, chat_id, user_id)
    )
    """,
    # Müllfach limit bookkeeping, shared by every serverless instance
    """
    CREATE TABLE IF NOT EXISTS mf_requests (
        id BIGSERIAL PRIMARY KEY,
        ts TIMESTAMPTZ NOT NULL DEFAULT now(),
        email TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mf_requests_ts ON mf_requests (ts)",
    "CREATE INDEX IF NOT EXISTS idx_mf_requests_email_ts ON mf_requests (email, ts)",
    """
    CREATE TABLE IF NOT EXISTS mf_state (
        k TEXT PRIMARY KEY,
        num DOUBLE PRECISION,
        txt TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mf_hot (
        email TEXT PRIMARY KEY,
        hot_until TIMESTAMPTZ NOT NULL,
        next_auto TIMESTAMPTZ NOT NULL DEFAULT now(),
        notified TEXT,
        last_reason TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mf_cache (
        email TEXT PRIMARY KEY,
        fetched_at TIMESTAMPTZ NOT NULL,
        mails JSONB
    )
    """,
]


async def get_pool() -> asyncpg.Pool:
    """One pool per running event loop (serverless instances may reuse or replace loops)."""
    loop = asyncio.get_running_loop()
    key = id(loop)
    pool = _POOLS.get(key)
    if pool is not None and not pool._closed:
        return pool
    lock = _POOL_LOCKS.setdefault(key, asyncio.Lock())
    async with lock:
        pool = _POOLS.get(key)
        if pool is not None and not pool._closed:
            return pool
        # drop pools that belong to dead loops
        for k in list(_POOLS):
            if k != key:
                _POOLS.pop(k, None)
        pool = await asyncpg.create_pool(
            _clean_dsn(DATABASE_URL),
            min_size=0,
            max_size=4,
            statement_cache_size=0,          # required behind Neon's pgbouncer
            server_settings={"timezone": "UTC"},
            command_timeout=20,
        )
        _POOLS[key] = pool
        global _SCHEMA_DONE
        if not _SCHEMA_DONE:
            async with pool.acquire() as con:
                async with con.transaction():
                    await con.execute("SELECT pg_advisory_xact_lock(7710001)")
                    for stmt in SCHEMA_SQL:
                        await con.execute(stmt)
            _SCHEMA_DONE = True
        return pool


async def close_pool():
    """Close this event loop's pool (end of every serverless invocation)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    pool = _POOLS.pop(id(loop), None)
    _POOL_LOCKS.pop(id(loop), None)
    if pool is not None:
        try:
            await asyncio.wait_for(pool.close(), timeout=5)
        except Exception:
            pool.terminate()


async def init_db():
    await get_pool()


async def fetch(sql: str, *args):
    pool = await get_pool()
    return await pool.fetch(sql, *args)


async def fetchrow(sql: str, *args):
    pool = await get_pool()
    return await pool.fetchrow(sql, *args)


async def fetchval(sql: str, *args):
    pool = await get_pool()
    return await pool.fetchval(sql, *args)


async def execute(sql: str, *args):
    pool = await get_pool()
    return await pool.execute(sql, *args)


# ────────────────────────────────────────────────────────────────
# Users & saved mails
# ────────────────────────────────────────────────────────────────

async def get_or_create_user(user_id: int, first_name: str = "", username: str = ""):
    row = await fetchrow(
        "SELECT user_id, active_email, auto_forward, first_name, username, total_mails_created FROM users WHERE user_id = $1",
        user_id,
    )
    if row:
        if first_name or username:
            await execute(
                "UPDATE users SET first_name = COALESCE(NULLIF($1, ''), first_name), "
                "username = COALESCE(NULLIF($2, ''), username) WHERE user_id = $3",
                first_name or "", username or "", user_id,
            )
        return {
            "user_id": row[0],
            "active_email": row[1],
            "auto_forward": row[2],
            "first_name": row[3],
            "username": row[4],
            "total_mails_created": row[5] or 0,
            "is_new": False,
        }
    inserted = await fetchval(
        "INSERT INTO users (user_id, first_name, username) VALUES ($1, $2, $3) "
        "ON CONFLICT (user_id) DO NOTHING RETURNING user_id",
        user_id, first_name or "", username or "",
    )
    return {
        "user_id": user_id,
        "active_email": None,
        "auto_forward": 1,
        "first_name": first_name,
        "username": username,
        "total_mails_created": 0,
        "is_new": inserted is not None,
    }


async def set_active_email(user_id: int, email: str | None):
    pool = await get_pool()
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("UPDATE users SET active_email = $1 WHERE user_id = $2", email, user_id)
            if email:
                await con.execute(
                    "UPDATE saved_emails SET created_at = now() WHERE user_id = $1 AND email = $2",
                    user_id, email,
                )


async def toggle_auto_forward(user_id: int) -> int:
    row = await fetchrow(
        "UPDATE users SET auto_forward = CASE WHEN COALESCE(auto_forward, 1) = 1 THEN 0 ELSE 1 END "
        "WHERE user_id = $1 RETURNING auto_forward",
        user_id,
    )
    return row[0] if row else 1


def _cutoff() -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)


async def is_username_taken(username: str) -> bool:
    """Checks if a username is already taken within the last RETENTION_DAYS days"""
    row = await fetchrow(
        "SELECT 1 FROM saved_emails WHERE lower(username) = lower($1) AND created_at >= $2",
        username, _cutoff(),
    )
    return row is not None


async def save_email(user_id: int, email: str, username: str):
    pool = await get_pool()
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute(
                """
                INSERT INTO saved_emails (user_id, email, username, created_at)
                VALUES ($1, $2, $3, now())
                ON CONFLICT (user_id, email) DO UPDATE SET created_at = now()
                """,
                user_id, email, username,
            )
            await con.execute(
                "UPDATE users SET active_email = $1, total_mails_created = COALESCE(total_mails_created, 0) + 1 "
                "WHERE user_id = $2",
                email, user_id,
            )


async def get_saved_emails(user_id: int):
    rows = await fetch(
        """
        SELECT id, email, username, created_at
        FROM saved_emails
        WHERE user_id = $1 AND created_at >= $2
        ORDER BY created_at DESC
        """,
        user_id, _cutoff(),
    )
    return [{"id": r[0], "email": r[1], "username": r[2], "created_at": _ts(r[3])} for r in rows]


async def get_saved_email_by_id(email_id: int, user_id: int):
    row = await fetchrow(
        "SELECT id, email, username FROM saved_emails WHERE id = $1 AND user_id = $2",
        email_id, user_id,
    )
    if row:
        return {"id": row[0], "email": row[1], "username": row[2]}
    return None


async def delete_saved_email(user_id: int, email: str):
    pool = await get_pool()
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("DELETE FROM saved_emails WHERE user_id = $1 AND email = $2", user_id, email)
            await con.execute(
                "UPDATE users SET active_email = NULL WHERE user_id = $1 AND active_email = $2",
                user_id, email,
            )


async def clear_all_saved_emails(user_id: int):
    pool = await get_pool()
    async with pool.acquire() as con:
        async with con.transaction():
            await con.execute("DELETE FROM saved_emails WHERE user_id = $1", user_id)
            await con.execute("UPDATE users SET active_email = NULL WHERE user_id = $1", user_id)


# ────────────────────────────────────────────────────────────────
# Seen messages / OTP log
# ────────────────────────────────────────────────────────────────

async def is_message_seen(email: str, message_id: int) -> bool:
    row = await fetchrow(
        "SELECT 1 FROM seen_messages WHERE email = $1 AND message_id = $2", email, int(message_id)
    )
    return row is not None


async def get_last_seen_id(email: str) -> int:
    v = await fetchval("SELECT COALESCE(MAX(message_id), 0) FROM seen_messages WHERE email = $1", email)
    return int(v or 0)


async def mark_message_seen(email: str, message_id: int, otp: str = None):
    try:
        await execute(
            """
            INSERT INTO seen_messages (email, message_id, otp) VALUES ($1, $2, $3)
            ON CONFLICT (email, message_id) DO UPDATE
               SET otp = COALESCE(EXCLUDED.otp, seen_messages.otp)
            """,
            email, int(message_id), otp,
        )
    except Exception as e:
        logger.error(f"Error marking message seen: {e}")


async def claim_message(email: str, message_id: int) -> bool:
    """Atomically marks a mail as 'being forwarded'. Returns False if another
    instance already took it (prevents double messages when two invocations overlap)."""
    v = await fetchval(
        "INSERT INTO seen_messages (email, message_id) VALUES ($1, $2) "
        "ON CONFLICT (email, message_id) DO NOTHING RETURNING message_id",
        email, int(message_id),
    )
    return v is not None


async def unclaim_message(email: str, message_id: int):
    await execute(
        "DELETE FROM seen_messages WHERE email = $1 AND message_id = $2 AND otp IS NULL",
        email, int(message_id),
    )


async def get_saved_otp(email: str, message_id: int) -> str | None:
    try:
        v = await fetchval(
            "SELECT otp FROM seen_messages WHERE email = $1 AND message_id = $2 LIMIT 1",
            email, int(message_id),
        )
        return v or None
    except Exception:
        return None


async def get_email_by_message_id(message_id: int) -> str | None:
    return await fetchval("SELECT email FROM seen_messages WHERE message_id = $1 LIMIT 1", int(message_id))


async def get_active_users_to_poll():
    """(user_id, active_email) for users with auto-forward on and a recent active mail"""
    rows = await fetch(
        """
        SELECT DISTINCT u.user_id, u.active_email
        FROM users u
        LEFT JOIN saved_emails s ON u.user_id = s.user_id AND u.active_email = s.email
        WHERE u.active_email IS NOT NULL
          AND u.active_email != ''
          AND u.auto_forward = 1
          AND COALESCE(u.is_banned, 0) = 0
          AND (s.created_at IS NULL OR s.created_at >= now() - interval '2 days')
        """
    )
    return [(r[0], r[1]) for r in rows]


async def log_user_message(user_id: int, email: str, message_id: int, has_otp: int = 0):
    await execute(
        "INSERT INTO user_messages_log (user_id, email, message_id, has_otp, received_date) "
        "VALUES ($1, $2, $3, $4, CURRENT_DATE)",
        user_id, email, int(message_id), int(has_otp),
    )


async def get_all_users_stats():
    rows = await fetch(
        """
        SELECT
            u.user_id,
            COALESCE(u.first_name, 'No Name') AS first_name,
            COALESCE(u.username, '') AS tg_username,
            COALESCE(u.active_email, 'None') AS active_email,
            COALESCE(u.total_mails_created, 0) AS total_mails,
            (SELECT COUNT(*) FROM user_messages_log m WHERE m.user_id = u.user_id AND m.received_date = CURRENT_DATE AND m.has_otp = 1) AS daily_codes,
            (SELECT COUNT(*) FROM user_messages_log m WHERE m.user_id = u.user_id AND m.received_date = CURRENT_DATE) AS daily_messages,
            (SELECT COUNT(*) FROM user_messages_log m WHERE m.user_id = u.user_id) AS total_messages
        FROM users u
        ORDER BY u.created_at DESC
        """
    )
    return [
        {
            "user_id": r[0], "first_name": r[1], "username": r[2], "active_email": r[3],
            "total_mails": r[4], "daily_codes": r[5], "daily_messages": r[6], "total_messages": r[7],
        }
        for r in rows
    ]


async def get_top_users(limit: int = 10):
    rows = await fetch(
        """
        SELECT
            u.user_id,
            COALESCE(u.first_name, 'No Name') AS first_name,
            COALESCE(u.username, '') AS tg_username,
            COALESCE(u.total_mails_created, 0) AS total_mails,
            (SELECT COUNT(*) FROM user_messages_log m WHERE m.user_id = u.user_id) AS total_messages,
            (SELECT COUNT(*) FROM user_messages_log m WHERE m.user_id = u.user_id AND m.has_otp = 1) AS total_codes
        FROM users u
        ORDER BY total_mails DESC, total_messages DESC
        LIMIT $1
        """,
        int(limit),
    )
    return [
        {"user_id": r[0], "first_name": r[1], "username": r[2], "total_mails": r[3],
         "total_messages": r[4], "total_codes": r[5]}
        for r in rows
    ]


async def get_all_user_ids():
    """Broadcast targets: banned users are skipped"""
    rows = await fetch("SELECT user_id FROM users WHERE COALESCE(is_banned, 0) = 0")
    return [r[0] for r in rows]


async def get_live_analytics():
    row = await fetchrow(
        """
        SELECT
          (SELECT COUNT(*) FROM users),
          (SELECT COALESCE(SUM(total_mails_created), 0) FROM users),
          (SELECT COUNT(DISTINCT user_id) FROM (
               SELECT user_id FROM user_messages_log WHERE received_date = CURRENT_DATE
               UNION
               SELECT user_id FROM saved_emails WHERE created_at::date = CURRENT_DATE
           ) t),
          (SELECT COUNT(*) FROM user_messages_log WHERE received_date = CURRENT_DATE AND has_otp = 1),
          (SELECT COUNT(*) FROM user_messages_log WHERE received_date = CURRENT_DATE),
          (SELECT COUNT(*) FROM users WHERE active_email IS NOT NULL AND active_email != '' AND auto_forward = 1)
        """
    )
    return {
        "total_users": row[0],
        "total_mails": row[1],
        "active_today": row[2],
        "today_otps": row[3],
        "today_messages": row[4],
        "listening_now": row[5],
    }


# ────────────────────────────────────────────────────────────────
# Conversation state (replaces in-memory ConversationHandler dicts)
# ────────────────────────────────────────────────────────────────

async def load_conv_states(chat_id: int, user_id: int) -> dict:
    rows = await fetch(
        "SELECT conv_name, state FROM conv_state WHERE chat_id = $1 AND user_id = $2 "
        "AND updated_at >= now() - interval '1 day'",
        int(chat_id), int(user_id),
    )
    out = {}
    for r in rows:
        try:
            out[r[0]] = json.loads(r[1])
        except Exception:
            pass
    return out


async def save_conv_state(conv_name: str, chat_id: int, user_id: int, state):
    if state is None:
        await execute(
            "DELETE FROM conv_state WHERE conv_name = $1 AND chat_id = $2 AND user_id = $3",
            conv_name, int(chat_id), int(user_id),
        )
    else:
        await execute(
            """
            INSERT INTO conv_state (conv_name, chat_id, user_id, state, updated_at)
            VALUES ($1, $2, $3, $4, now())
            ON CONFLICT (conv_name, chat_id, user_id) DO UPDATE SET state = EXCLUDED.state, updated_at = now()
            """,
            conv_name, int(chat_id), int(user_id), json.dumps(state),
        )


# ────────────────────────────────────────────────────────────────
# Backup (admin 💾 button): all tables → JSON
# ────────────────────────────────────────────────────────────────

BACKUP_TABLES = ["users", "saved_emails", "seen_messages", "user_messages_log"]


async def export_backup_json() -> tuple[bytes, dict]:
    data = {"format": "mailprime-backup-v1", "exported_at": _ts(datetime.now(timezone.utc)), "tables": {}}
    counts = {}
    for t in BACKUP_TABLES:
        rows = await fetch(f"SELECT * FROM {t}")
        items = []
        for r in rows:
            d = {}
            for k, v in dict(r).items():
                if isinstance(v, datetime):
                    v = _ts(v)
                elif hasattr(v, "isoformat"):
                    v = v.isoformat()
                d[k] = v
            items.append(d)
        data["tables"][t] = items
        counts[t] = len(items)
    return json.dumps(data, ensure_ascii=False, indent=1).encode("utf-8"), counts


# ────────────────────────────────────────────────────────────────
# Ban list & maintenance mode (admin panel)
# ────────────────────────────────────────────────────────────────

async def set_banned(user_id: int, banned: bool) -> bool:
    """Returns True if the user already existed in the bot."""
    existed = await fetchval("SELECT 1 FROM users WHERE user_id = $1", int(user_id))
    await execute(
        "INSERT INTO users (user_id, is_banned) VALUES ($1, $2) "
        "ON CONFLICT (user_id) DO UPDATE SET is_banned = EXCLUDED.is_banned",
        int(user_id), 1 if banned else 0,
    )
    return existed is not None


async def get_banned_count() -> int:
    return int(await fetchval("SELECT COUNT(*) FROM users WHERE COALESCE(is_banned, 0) = 1") or 0)


async def get_gate_flags(user_id: int) -> tuple[bool, bool]:
    """(is_banned, maintenance_on) in one query — runs on every update."""
    row = await fetchrow(
        "SELECT (SELECT COALESCE(is_banned, 0) FROM users WHERE user_id = $1), "
        "(SELECT num FROM mf_state WHERE k = 'maintenance')",
        int(user_id),
    )
    return bool(row[0] or 0), bool(row[1] or 0)


async def set_maintenance(on: bool):
    await execute(
        "INSERT INTO mf_state (k, num) VALUES ('maintenance', $1) "
        "ON CONFLICT (k) DO UPDATE SET num = EXCLUDED.num",
        1.0 if on else 0.0,
    )


async def get_maintenance() -> bool:
    return bool(await fetchval("SELECT num FROM mf_state WHERE k = 'maintenance'") or 0)
