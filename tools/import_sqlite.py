"""Copy users + saved mails from the old Render bot's SQLite file into Postgres.

How to use (on your PC, once):
  1. In the OLD Render bot: Admin Panel → 💾 Database Backup → save the .db file
  2. pip install asyncpg
  3. python tools/import_sqlite.py mailfuetch_backup.db "POSTGRES_URL_from_Vercel"
     (or set POSTGRES_URL in the environment and leave the 2nd argument out)

Safe to run more than once: existing rows are kept, nothing is deleted.
"""
import asyncio
import os
import sqlite3
import sys
from datetime import date, datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))


def _dt(v):
    if v in (None, ""):
        return None
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, tz=timezone.utc)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(str(v)[:26], fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return None


def _d(v):
    x = _dt(v)
    return x.date() if x else date.today()


def _rows(con, table):
    try:
        cur = con.execute(f"SELECT * FROM {table}")
    except sqlite3.OperationalError:
        return []
    cols = [c[0] for c in cur.description]
    return [dict(zip(cols, r)) for r in cur.fetchall()]


async def main(db_file: str, pg_url: str):
    if pg_url:
        os.environ["POSTGRES_URL"] = pg_url
    import importlib
    import config
    importlib.reload(config)
    import database
    database.DATABASE_URL = os.environ.get("POSTGRES_URL") or os.environ.get("DATABASE_URL") or ""
    await database.init_db()
    pool = await database.get_pool()

    src = sqlite3.connect(db_file)
    users = _rows(src, "users")
    saved = _rows(src, "saved_emails")
    seen = _rows(src, "seen_messages")
    logs = _rows(src, "user_messages_log")
    print(f"SQLite: {len(users)} users, {len(saved)} saved mails, {len(seen)} seen, {len(logs)} log rows")

    async with pool.acquire() as con:
        async with con.transaction():
            for u in users:
                await con.execute(
                    """
                    INSERT INTO users (user_id, active_email, auto_forward, created_at, first_name, username, total_mails_created)
                    VALUES ($1, $2, $3, COALESCE($4, now()), $5, $6, $7)
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    int(u["user_id"]), u.get("active_email"), int(u.get("auto_forward") if u.get("auto_forward") is not None else 1),
                    _dt(u.get("created_at")), u.get("first_name"), u.get("username"), int(u.get("total_mails_created") or 0),
                )
            for s in saved:
                await con.execute(
                    """
                    INSERT INTO saved_emails (user_id, email, username, created_at)
                    VALUES ($1, $2, $3, COALESCE($4, now()))
                    ON CONFLICT (user_id, email) DO NOTHING
                    """,
                    int(s["user_id"]), s.get("email"), s.get("username"), _dt(s.get("created_at")),
                )
            for m in seen:
                await con.execute(
                    """
                    INSERT INTO seen_messages (email, message_id, otp, seen_at)
                    VALUES ($1, $2, $3, COALESCE($4, now()))
                    ON CONFLICT (email, message_id) DO NOTHING
                    """,
                    m.get("email"), int(m["message_id"]), m.get("otp"), _dt(m.get("seen_at")),
                )
            already = await con.fetchval("SELECT COUNT(*) FROM user_messages_log")
            if already == 0:
                for lg in logs:
                    await con.execute(
                        """
                        INSERT INTO user_messages_log (user_id, email, message_id, has_otp, received_date, created_at)
                        VALUES ($1, $2, $3, $4, $5, COALESCE($6, now()))
                        """,
                        int(lg["user_id"]), lg.get("email"), int(lg.get("message_id") or 0),
                        int(lg.get("has_otp") or 0), _d(lg.get("received_date")), _dt(lg.get("created_at")),
                    )
            else:
                print("user_messages_log already has rows in Postgres, skipped (prevents double counting)")

    n_users = await database.fetchval("SELECT COUNT(*) FROM users")
    n_saved = await database.fetchval("SELECT COUNT(*) FROM saved_emails")
    print(f"Postgres now: {n_users} users, {n_saved} saved mails ✅")
    await database.close_pool()


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)
    asyncio.run(main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else ""))
