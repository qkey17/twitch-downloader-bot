"""Private Telegram identities and command scopes tracked across process restarts."""

from contextlib import closing
import re

from .db_core import _connect

PROFILE_SCHEMA = """CREATE TABLE IF NOT EXISTS telegram_profiles (
    user_id INTEGER PRIMARY KEY CHECK (user_id > 0),
    username TEXT,
    observed_at INTEGER NOT NULL CHECK (observed_at > 0)
)"""
PROFILE_INDEX = """CREATE INDEX IF NOT EXISTS idx_telegram_profiles_username
    ON telegram_profiles(username COLLATE NOCASE)"""
SCOPE_SCHEMA = """CREATE TABLE IF NOT EXISTS telegram_menu_scopes (
    user_id INTEGER PRIMARY KEY CHECK (user_id > 0),
    dirty INTEGER NOT NULL CHECK (dirty IN (0, 1))
)"""
USERNAME = re.compile(r"[A-Za-z0-9_]{1,32}", re.ASCII)


def create_schema(con):
    con.execute(PROFILE_SCHEMA)
    con.execute(PROFILE_INDEX)
    con.execute(SCOPE_SCHEMA)


def username(value):
    return value if isinstance(value, str) and USERNAME.fullmatch(value) else None


def observe(user_id, value, observed_at):
    with closing(_connect(timeout=0.25)) as con, con:
        con.execute("""
            INSERT INTO telegram_profiles (user_id, username, observed_at) VALUES (?, ?, ?)
            ON CONFLICT (user_id) DO UPDATE SET username=excluded.username, observed_at=excluded.observed_at
            WHERE excluded.observed_at >= observed_at
        """, (user_id, username(value), observed_at))


def profile(user_id):
    with closing(_connect(timeout=0.25)) as con:
        return con.execute("SELECT * FROM telegram_profiles WHERE user_id=?", (user_id,)).fetchone()


def candidates(value, limit):
    with closing(_connect(timeout=0.25)) as con:
        return [row[0] for row in con.execute(
            "SELECT user_id FROM telegram_profiles WHERE username=? COLLATE NOCASE ORDER BY user_id LIMIT ?",
            (value, limit))]


def mark_scopes(user_ids):
    with closing(_connect(timeout=0.25)) as con, con:
        con.executemany("""
            INSERT INTO telegram_menu_scopes (user_id, dirty) VALUES (?, 1)
            ON CONFLICT (user_id) DO UPDATE SET dirty=1
        """, ((uid,) for uid in user_ids))


def invalidate_scopes():
    with closing(_connect(timeout=0.25)) as con, con:
        con.execute("UPDATE telegram_menu_scopes SET dirty=1 WHERE dirty=0")


def dirty_scopes(after, limit):
    with closing(_connect(timeout=0.25)) as con:
        return [row[0] for row in con.execute("""
            SELECT user_id FROM telegram_menu_scopes WHERE user_id > ? AND dirty=1
            ORDER BY user_id LIMIT ?
        """, (after, limit))]


def applied_scope(user_id, managed):
    with closing(_connect(timeout=0.25)) as con, con:
        if managed:
            con.execute("UPDATE telegram_menu_scopes SET dirty=0 WHERE user_id=?", (user_id,))
        else:
            con.execute("DELETE FROM telegram_menu_scopes WHERE user_id=?", (user_id,))
