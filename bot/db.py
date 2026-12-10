"""Unified async persistence layer supporting both local SQLite and Supabase Postgres."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlparse, urlunparse

import aiosqlite

logger = logging.getLogger(__name__)


SQLITE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    first_name TEXT,
    intro_sent INTEGER NOT NULL DEFAULT 0,
    mode TEXT NOT NULL DEFAULT 'balanced',
    is_blocked INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS chats (
    chat_id INTEGER PRIMARY KEY,
    chat_type TEXT NOT NULL,
    title TEXT,
    is_paused INTEGER NOT NULL DEFAULT 0,
    summary TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS turns (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    user_id INTEGER,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_turns_chat_id ON turns(chat_id, id);

CREATE TABLE IF NOT EXISTS model_minute_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    model TEXT NOT NULL,
    ts REAL NOT NULL,
    tokens INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_model_minute ON model_minute_usage(model, ts);

CREATE TABLE IF NOT EXISTS model_daily_usage (
    model TEXT NOT NULL,
    pt_date TEXT NOT NULL,
    requests INTEGER NOT NULL DEFAULT 0,
    tokens INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (model, pt_date)
);

CREATE TABLE IF NOT EXISTS user_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    pt_date TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_user_usage_ts ON user_usage(user_id, ts);
CREATE INDEX IF NOT EXISTS idx_user_usage_date ON user_usage(user_id, pt_date);

CREATE TABLE IF NOT EXISTS prompt_cache (
    cache_key TEXT PRIMARY KEY,
    model TEXT NOT NULL,
    response_text TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS pending_media (
    token TEXT PRIMARY KEY,
    chat_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    file_id TEXT NOT NULL,
    media_kind TEXT NOT NULL,
    file_name TEXT,
    mime_type TEXT,
    file_size INTEGER,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS processed_updates (
    update_id INTEGER PRIMARY KEY,
    created_at REAL NOT NULL
);
"""

POSTGRES_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS users (
        user_id BIGINT PRIMARY KEY,
        username TEXT,
        first_name TEXT,
        intro_sent INTEGER NOT NULL DEFAULT 0,
        mode TEXT NOT NULL DEFAULT 'balanced',
        is_blocked INTEGER NOT NULL DEFAULT 0,
        created_at DOUBLE PRECISION NOT NULL,
        updated_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chats (
        chat_id BIGINT PRIMARY KEY,
        chat_type TEXT NOT NULL,
        title TEXT,
        is_paused INTEGER NOT NULL DEFAULT 0,
        summary TEXT NOT NULL DEFAULT '',
        updated_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS turns (
        id BIGSERIAL PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        user_id BIGINT,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_turns_chat_id ON turns(chat_id, id)",
    """
    CREATE TABLE IF NOT EXISTS model_minute_usage (
        id BIGSERIAL PRIMARY KEY,
        model TEXT NOT NULL,
        ts DOUBLE PRECISION NOT NULL,
        tokens INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_model_minute ON model_minute_usage(model, ts)",
    """
    CREATE TABLE IF NOT EXISTS model_daily_usage (
        model TEXT NOT NULL,
        pt_date TEXT NOT NULL,
        requests INTEGER NOT NULL DEFAULT 0,
        tokens INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (model, pt_date)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS user_usage (
        id BIGSERIAL PRIMARY KEY,
        user_id BIGINT NOT NULL,
        ts DOUBLE PRECISION NOT NULL,
        pt_date TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_user_usage_ts ON user_usage(user_id, ts)",
    "CREATE INDEX IF NOT EXISTS idx_user_usage_date ON user_usage(user_id, pt_date)",
    """
    CREATE TABLE IF NOT EXISTS prompt_cache (
        cache_key TEXT PRIMARY KEY,
        model TEXT NOT NULL,
        response_text TEXT NOT NULL,
        created_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_media (
        token TEXT PRIMARY KEY,
        chat_id BIGINT NOT NULL,
        user_id BIGINT NOT NULL,
        file_id TEXT NOT NULL,
        media_kind TEXT NOT NULL,
        file_name TEXT,
        mime_type TEXT,
        file_size BIGINT,
        created_at DOUBLE PRECISION NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS processed_updates (
        update_id BIGINT PRIMARY KEY,
        created_at DOUBLE PRECISION NOT NULL
    )
    """,
)

_RLS_TABLES = (
    "users",
    "chats",
    "turns",
    "model_minute_usage",
    "model_daily_usage",
    "user_usage",
    "prompt_cache",
    "pending_media",
    "processed_updates",
)


_POOLER_STRIP_PARAMS = frozenset({"pgbouncer", "connection_limit", "pool_timeout"})
_VALID_PG_SSLMODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})
_HEX_ESCAPE_RE = re.compile(r"%[0-9A-Fa-f]{2}|[\s\S]")
_USERINFO_SAFE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~!$&'()*+,;="
)
_HOSTPORT_TAIL_RE = re.compile(
    r"^(?P<host>\[[^\]]+\]|[^/@?#:]+)(?P<port>:\d+)?(?P<tail>$|[/?#].*)$"
)


def _strip_outer_quotes(value: str) -> str:
    s = value.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ('"', "'"):
        s = s[1:-1].strip()
    return s


def _encode_userinfo_part(part: str) -> str:
    out: list[str] = []
    for match in _HEX_ESCAPE_RE.finditer(part):
        tok = match.group(0)
        if len(tok) == 3 or tok in _USERINFO_SAFE:
            out.append(tok)
        else:
            out.append(quote(tok, safe=""))
    return "".join(out)


def _unwrap_non_ip_brackets(host: str, port: str) -> tuple[str, str]:
    if not (host.startswith("[") and host.endswith("]")):
        return host, port
    inner = host[1:-1].strip()
    try:
        ipaddress.IPv6Address(inner)
        return f"[{inner}]", port
    except ValueError:
        pass
    if re.match(r"^v[0-9A-Fa-f]+\..+$", inner):
        return host, port
    if ":" in inner and not port:
        h_part, _, p_part = inner.rpartition(":")
        if h_part and p_part.isdigit():
            return h_part, f":{p_part}"
    return inner, port


def _normalize_pg_url(raw_url: str) -> str:
    """Normalize Postgres DSNs: strip outer quotes, unwrap non-IP host brackets, encode userinfo."""
    cleaned = _strip_outer_quotes(raw_url)
    if "://" not in cleaned:
        return cleaned
    scheme, rest = cleaned.split("://", 1)
    scheme_lower = scheme.lower()
    if scheme_lower not in {"postgres", "postgresql"}:
        return cleaned

    best_split: tuple[str, str, str, str] | None = None
    at_indices = [i for i, ch in enumerate(rest) if ch == "@"]
    if at_indices:
        for idx in at_indices:
            m = _HOSTPORT_TAIL_RE.match(rest[idx + 1 :])
            if not m:
                continue
            candidate = (
                rest[:idx],
                m.group("host"),
                m.group("port") or "",
                m.group("tail") or "",
            )
            if candidate[3].startswith("/"):
                best_split = candidate
                break
            if best_split is None:
                best_split = candidate
    else:
        m = _HOSTPORT_TAIL_RE.match(rest)
        if m:
            best_split = ("", m.group("host"), m.group("port") or "", m.group("tail") or "")

    if best_split is None:
        return f"{scheme_lower}://{rest}"

    userinfo, host, port, tail = best_split
    host, port = _unwrap_non_ip_brackets(host, port)
    if userinfo:
        user, sep, password = userinfo.partition(":")
        safe_user = _encode_userinfo_part(user)
        safe_userinfo = f"{safe_user}:{_encode_userinfo_part(password)}" if sep else safe_user
        authority = f"{safe_userinfo}@{host}{port}"
    else:
        authority = f"{host}{port}"
    return f"{scheme_lower}://{authority}{tail}"


class Database:
    """Async database wrapper supporting SQLite (aiosqlite) and Supabase Postgres (asyncpg)."""

    def __init__(self, db_path: str | Path = "data/bot.db", database_url: str = "") -> None:
        self.db_path = Path(db_path)
        self.database_url = _strip_outer_quotes(database_url)
        self.is_postgres = self.database_url.lower().startswith(("postgres://", "postgresql://"))
        self._conn: aiosqlite.Connection | None = None
        self._pool: Any = None

    @staticmethod
    def _prepare_pg_dsn_and_ssl(raw_url: str) -> tuple[str, str]:
        """Normalize DSN, strip unsupported pooler params (e.g. pgbouncer), and enforce SSL."""
        normalized = _normalize_pg_url(raw_url)
        parsed = urlparse(normalized)
        query_items = parse_qsl(parsed.query, keep_blank_values=True)
        ssl_mode: str | None = None
        filtered: list[tuple[str, str]] = []
        for k, v in query_items:
            kl = k.lower()
            if kl in _POOLER_STRIP_PARAMS:
                continue
            if kl == "sslmode":
                ssl_mode = v.lower()
                continue
            filtered.append((k, v))
        clean_dsn = urlunparse(parsed._replace(query=urlencode(filtered)))
        ssl_arg = ssl_mode if ssl_mode in _VALID_PG_SSLMODES else "require"
        return clean_dsn, ssl_arg

    async def _connect_pg_pool(self, dsn: str, ssl_arg: str) -> Any:
        import asyncpg

        # statement_cache_size=0 is required for Supabase Transaction Pooler (Supavisor/PgBouncer)
        pool = await asyncpg.create_pool(
            dsn=dsn,
            ssl=ssl_arg,
            min_size=1,
            max_size=6,
            timeout=8.0,
            command_timeout=15,
            max_inactive_connection_lifetime=60.0,
            statement_cache_size=0,
        )
        try:
            async with pool.acquire() as conn:
                all_exist = await conn.fetchval(
                    "SELECT COALESCE(bool_and(to_regclass('public.' || t) IS NOT NULL), false) "
                    "FROM unnest($1::text[]) AS t",
                    list(_RLS_TABLES),
                )
                if not all_exist:
                    for stmt in POSTGRES_SCHEMA_STATEMENTS:
                        await conn.execute(stmt)
                    for tbl in _RLS_TABLES:
                        try:
                            await conn.execute(f"ALTER TABLE {tbl} ENABLE ROW LEVEL SECURITY")
                        except Exception:
                            pass
            return pool
        except Exception:
            await pool.close()
            raise

    @staticmethod
    def _strip_bracketed_password_in_dsn(dsn: str) -> str | None:
        """If DSN password is wrapped in literal [...], return a DSN with outer brackets removed."""
        parsed = urlparse(dsn)
        if not parsed.password:
            return None
        from urllib.parse import unquote

        decoded_pw = unquote(parsed.password)
        if not (decoded_pw.startswith("[") and decoded_pw.endswith("]") and len(decoded_pw) > 2):
            return None
        unwrapped_pw = decoded_pw[1:-1]
        user_part = parsed.username or ""
        host_part = parsed.hostname or ""
        if ":" in host_part and not host_part.startswith("["):
            host_part = f"[{host_part}]"
        port_part = f":{parsed.port}" if parsed.port else ""
        safe_pw = _encode_userinfo_part(unwrapped_pw)
        new_netloc = f"{_encode_userinfo_part(user_part)}:{safe_pw}@{host_part}{port_part}"
        return urlunparse(parsed._replace(netloc=new_netloc))

    async def connect(self) -> None:
        if self.is_postgres:
            import asyncpg
            from urllib.parse import unquote

            dsn, ssl_arg = self._prepare_pg_dsn_and_ssl(self.database_url)
            parsed = urlparse(dsn)
            if parsed.password and unquote(parsed.password).strip().upper() in {
                "[YOUR-PASSWORD]",
                "YOUR-PASSWORD",
                "[PASSWORD]",
            }:
                raise RuntimeError(
                    "DATABASE_URL still has the [YOUR-PASSWORD] placeholder — replace it with your real Supabase database password."
                )
            try:
                self._pool = await self._connect_pg_pool(dsn, ssl_arg)
            except asyncpg.InvalidPasswordError as exc:
                unwrapped_dsn = self._strip_bracketed_password_in_dsn(dsn)
                if unwrapped_dsn is not None:
                    try:
                        self._pool = await self._connect_pg_pool(unwrapped_dsn, ssl_arg)
                        return
                    except asyncpg.InvalidPasswordError:
                        pass
                raise asyncpg.InvalidPasswordError(
                    f"{exc} — check that DATABASE_URL uses your actual Supabase database password "
                    "(without [ ] brackets, and URL-encoded if it has special characters)"
                ) from exc
            return

        if os.getenv("VERCEL"):
            raise RuntimeError(
                "DATABASE_URL (Supabase Postgres Transaction Pooler URI) is required on Vercel"
            )

        if self.db_path != Path(":memory:"):
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(str(self.db_path))
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA synchronous=NORMAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(SQLITE_SCHEMA_SQL)
        await self._conn.commit()

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    @property
    def conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("SQLite database is not connected")
        return self._conn

    @staticmethod
    def _to_pg(sql: str) -> str:
        """Convert '?' placeholders to '$1, $2, ...' for asyncpg."""
        out: list[str] = []
        idx = 0
        for ch in sql:
            if ch == "?":
                idx += 1
                out.append(f"${idx}")
            else:
                out.append(ch)
        return "".join(out)

    async def _execute(self, sql: str, params: tuple[Any, ...] = ()) -> None:
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                await conn.execute(self._to_pg(sql), *params)
        else:
            await self.conn.execute(sql, params)
            await self.conn.commit()

    async def _fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(self._to_pg(sql), *params)
                return dict(row) if row is not None else None
        cur = await self.conn.execute(sql, params)
        row = await cur.fetchone()
        return dict(row) if row is not None else None

    async def _fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                rows = await conn.fetch(self._to_pg(sql), *params)
                return [dict(r) for r in rows]
        cur = await self.conn.execute(sql, params)
        rows = await cur.fetchall()
        return [dict(r) for r in rows]

    async def ping(self) -> bool:
        row = await self._fetchone("SELECT 1 AS ok")
        return bool(row and row.get("ok") == 1)

    # ------------------------------------------------------------------
    # Webhook update deduplication
    # ------------------------------------------------------------------
    async def try_claim_update_id(self, update_id: int) -> bool:
        """Atomically claim a Telegram update_id; returns False if already processed."""
        now = time.time()
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    "INSERT INTO processed_updates (update_id, created_at) VALUES ($1, $2) "
                    "ON CONFLICT (update_id) DO NOTHING RETURNING update_id",
                    update_id,
                    now,
                )
                return row is not None

        cur = await self.conn.execute(
            "INSERT OR IGNORE INTO processed_updates (update_id, created_at) VALUES (?, ?)",
            (update_id, now),
        )
        claimed = cur.rowcount > 0
        await self.conn.commit()
        return claimed

    async def prune_processed_updates(self, older_than_sec: float = 86400.0) -> None:
        """Remove old deduplication rows (called during periodic health checks)."""
        cutoff = time.time() - older_than_sec
        await self._execute("DELETE FROM processed_updates WHERE created_at < ?", (cutoff,))

    # ------------------------------------------------------------------
    # Users & moderation
    # ------------------------------------------------------------------
    async def upsert_user(
        self,
        user_id: int,
        username: str | None = None,
        first_name: str | None = None,
        default_mode: str = "balanced",
    ) -> dict[str, Any]:
        now = time.time()
        sql = """
            INSERT INTO users (user_id, username, first_name, intro_sent, mode, is_blocked, created_at, updated_at)
            VALUES (?, ?, ?, 0, ?, 0, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                username = COALESCE(excluded.username, users.username),
                first_name = COALESCE(excluded.first_name, users.first_name),
                updated_at = excluded.updated_at
        """
        if self.is_postgres:
            row = await self._fetchone(
                sql + " RETURNING *",
                (user_id, username, first_name, default_mode, now, now),
            )
            return row  # type: ignore[return-value]
        cur = await self.conn.execute(
            sql + " RETURNING *",
            (user_id, username, first_name, default_mode, now, now),
        )
        row = await cur.fetchone()
        await self.conn.commit()
        return dict(row)  # type: ignore[arg-type,return-value]

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        return await self._fetchone("SELECT * FROM users WHERE user_id = ?", (user_id,))

    async def mark_intro_sent(self, user_id: int) -> None:
        await self._execute(
            "UPDATE users SET intro_sent = 1, updated_at = ? WHERE user_id = ?",
            (time.time(), user_id),
        )

    async def set_user_mode(self, user_id: int, mode: str) -> None:
        await self._execute(
            "UPDATE users SET mode = ?, updated_at = ? WHERE user_id = ?",
            (mode, time.time(), user_id),
        )

    async def set_user_blocked(self, user_id: int, blocked: bool) -> None:
        now = time.time()
        await self._execute(
            """
            INSERT INTO users (user_id, intro_sent, mode, is_blocked, created_at, updated_at)
            VALUES (?, 0, 'balanced', ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                is_blocked = excluded.is_blocked,
                updated_at = excluded.updated_at
            """,
            (user_id, 1 if blocked else 0, now, now),
        )

    async def is_user_blocked(self, user_id: int) -> bool:
        row = await self._fetchone("SELECT is_blocked FROM users WHERE user_id = ?", (user_id,))
        return bool(row["is_blocked"]) if row else False

    # ------------------------------------------------------------------
    # Chats & pause state
    # ------------------------------------------------------------------
    async def upsert_chat(
        self, chat_id: int, chat_type: str, title: str | None = None
    ) -> dict[str, Any]:
        now = time.time()
        sql = """
            INSERT INTO chats (chat_id, chat_type, title, is_paused, summary, updated_at)
            VALUES (?, ?, ?, 0, '', ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                chat_type = excluded.chat_type,
                title = COALESCE(excluded.title, chats.title),
                updated_at = excluded.updated_at
        """
        if self.is_postgres:
            row = await self._fetchone(sql + " RETURNING *", (chat_id, chat_type, title, now))
            return row  # type: ignore[return-value]
        cur = await self.conn.execute(sql + " RETURNING *", (chat_id, chat_type, title, now))
        row = await cur.fetchone()
        await self.conn.commit()
        return dict(row)  # type: ignore[arg-type,return-value]

    async def is_chat_paused(self, chat_id: int) -> bool:
        row = await self._fetchone("SELECT is_paused FROM chats WHERE chat_id = ?", (chat_id,))
        return bool(row["is_paused"]) if row else False

    async def toggle_chat_paused(self, chat_id: int, paused: bool | None = None) -> bool:
        now = time.time()
        if paused is None:
            paused = not await self.is_chat_paused(chat_id)
        await self._execute(
            """
            INSERT INTO chats (chat_id, chat_type, is_paused, summary, updated_at)
            VALUES (?, 'unknown', ?, '', ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                is_paused = excluded.is_paused,
                updated_at = excluded.updated_at
            """,
            (chat_id, 1 if paused else 0, now),
        )
        return paused

    # ------------------------------------------------------------------
    # Conversation memory
    # ------------------------------------------------------------------
    async def add_turn(
        self, chat_id: int, role: str, content: str, user_id: int | None = None
    ) -> None:
        await self._execute(
            "INSERT INTO turns (chat_id, user_id, role, content, created_at) VALUES (?, ?, ?, ?, ?)",
            (chat_id, user_id, role, content, time.time()),
        )

    async def add_turns_batch(
        self, chat_id: int, entries: list[tuple[str, str, int | None]]
    ) -> None:
        """Insert multiple (role, content, user_id) turns in a single DB round-trip."""
        if not entries:
            return
        now = time.time()
        if len(entries) == 1:
            role, content, user_id = entries[0]
            await self.add_turn(chat_id, role, content, user_id=user_id)
            return
        placeholders = ", ".join("(?, ?, ?, ?, ?)" for _ in entries)
        params: list[Any] = []
        for idx, (role, content, user_id) in enumerate(entries):
            params.extend((chat_id, user_id, role, content, now + idx * 1e-6))
        await self._execute(
            f"INSERT INTO turns (chat_id, user_id, role, content, created_at) VALUES {placeholders}",
            tuple(params),
        )

    async def count_turns(self, chat_id: int) -> int:
        row = await self._fetchone("SELECT COUNT(*) AS cnt FROM turns WHERE chat_id = ?", (chat_id,))
        return int(row["cnt"]) if row else 0

    async def get_recent_turns(self, chat_id: int, max_turns: int) -> list[dict[str, Any]]:
        turns = await self._fetchall(
            "SELECT id, role, content FROM turns WHERE chat_id = ? ORDER BY id DESC LIMIT ?",
            (chat_id, max_turns),
        )
        turns.reverse()
        return turns

    async def get_turns(self, chat_id: int) -> list[dict[str, Any]]:
        return await self._fetchall(
            "SELECT id, chat_id, user_id, role, content, created_at FROM turns WHERE chat_id = ? ORDER BY id ASC",
            (chat_id,),
        )

    async def get_chat_context_snapshot(
        self, chat_id: int, max_turns: int
    ) -> tuple[str, list[dict[str, Any]]]:
        """Fetch chat summary and recent N turns in minimal DB round-trips."""
        if self.is_postgres:
            row, turns = await asyncio.gather(
                self._fetchone("SELECT summary FROM chats WHERE chat_id = ?", (chat_id,)),
                self.get_recent_turns(chat_id, max_turns),
            )
        else:
            row = await self._fetchone("SELECT summary FROM chats WHERE chat_id = ?", (chat_id,))
            turns = await self.get_recent_turns(chat_id, max_turns)
        summary = str(row["summary"]) if row and row["summary"] else ""
        return summary, turns

    async def get_chat_summary(self, chat_id: int) -> str:
        row = await self._fetchone("SELECT summary FROM chats WHERE chat_id = ?", (chat_id,))
        return str(row["summary"]) if row and row["summary"] else ""

    async def set_chat_summary(self, chat_id: int, summary: str) -> None:
        await self._execute(
            """
            INSERT INTO chats (chat_id, chat_type, is_paused, summary, updated_at)
            VALUES (?, 'private', 0, ?, ?)
            ON CONFLICT(chat_id) DO UPDATE SET
                summary = excluded.summary,
                updated_at = excluded.updated_at
            """,
            (chat_id, summary, time.time()),
        )

    async def delete_turns_before_id(self, chat_id: int, min_keep_id: int) -> None:
        await self._execute(
            "DELETE FROM turns WHERE chat_id = ? AND id < ?",
            (chat_id, min_keep_id),
        )

    async def clear_chat_memory(self, chat_id: int) -> None:
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                await conn.execute("DELETE FROM turns WHERE chat_id = $1", chat_id)
                await conn.execute(
                    "UPDATE chats SET summary = '', updated_at = $1 WHERE chat_id = $2",
                    time.time(),
                    chat_id,
                )
            return
        await self.conn.execute("DELETE FROM turns WHERE chat_id = ?", (chat_id,))
        await self.conn.execute(
            "UPDATE chats SET summary = '', updated_at = ? WHERE chat_id = ?",
            (time.time(), chat_id),
        )
        await self.conn.commit()

    async def forget_user(self, user_id: int) -> None:
        """Delete user profile, private chat history, and anonymize group turns."""
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                await conn.execute("DELETE FROM turns WHERE chat_id = $1", user_id)
                await conn.execute("UPDATE turns SET user_id = NULL WHERE user_id = $1", user_id)
                await conn.execute("DELETE FROM chats WHERE chat_id = $1", user_id)
                await conn.execute("DELETE FROM pending_media WHERE user_id = $1", user_id)
                await conn.execute("DELETE FROM users WHERE user_id = $1", user_id)
            return
        await self.conn.execute("DELETE FROM turns WHERE chat_id = ?", (user_id,))
        await self.conn.execute("UPDATE turns SET user_id = NULL WHERE user_id = ?", (user_id,))
        await self.conn.execute("DELETE FROM chats WHERE chat_id = ?", (user_id,))
        await self.conn.execute("DELETE FROM pending_media WHERE user_id = ?", (user_id,))
        await self.conn.execute("DELETE FROM users WHERE user_id = ?", (user_id,))
        await self.conn.commit()

    # ------------------------------------------------------------------
    # Quota usage helpers (single-query snapshots for speed)
    # ------------------------------------------------------------------
    async def get_model_usage_snapshot(
        self, model_name: str, minute_cutoff: float, pt_date: str
    ) -> tuple[int, int, int]:
        """Return (used_rpm, used_tpm, used_rpd) in one SQL round-trip."""
        row = await self._fetchone(
            """
            SELECT
                (SELECT COUNT(*) FROM model_minute_usage WHERE model = ? AND ts >= ?) AS used_rpm,
                (SELECT COALESCE(SUM(tokens), 0) FROM model_minute_usage WHERE model = ? AND ts >= ?) AS used_tpm,
                (SELECT COALESCE((SELECT requests FROM model_daily_usage WHERE model = ? AND pt_date = ?), 0)) AS used_rpd
            """,
            (model_name, minute_cutoff, model_name, minute_cutoff, model_name, pt_date),
        )
        if not row:
            return 0, 0, 0
        return int(row["used_rpm"]), int(row["used_tpm"]), int(row["used_rpd"])

    async def get_models_usage_snapshot(
        self, minute_cutoff: float, pt_date: str
    ) -> dict[str, tuple[int, int, int]]:
        """Return {model: (used_rpm, used_tpm, used_rpd)} for all models in ONE SQL round-trip."""
        rows = await self._fetchall(
            """
            SELECT 'm' AS kind, model, COUNT(*) AS v1, COALESCE(SUM(tokens), 0) AS v2
            FROM model_minute_usage
            WHERE ts >= ?
            GROUP BY model
            UNION ALL
            SELECT 'd' AS kind, model, requests AS v1, 0 AS v2
            FROM model_daily_usage
            WHERE pt_date = ?
            """,
            (minute_cutoff, pt_date),
        )
        usage: dict[str, list[int]] = {}
        for r in rows:
            m = str(r["model"])
            entry = usage.setdefault(m, [0, 0, 0])
            if r["kind"] == "m":
                entry[0] = int(r["v1"])
                entry[1] = int(r["v2"])
            else:
                entry[2] = int(r["v1"])
        return {m: (v[0], v[1], v[2]) for m, v in usage.items()}

    async def record_model_usage_rows(
        self, model_name: str, ts: float, pt_date: str, tokens: int
    ) -> None:
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    WITH ins_min AS (
                        INSERT INTO model_minute_usage (model, ts, tokens) VALUES ($1, $2, $3)
                    ),
                    del_min AS (
                        DELETE FROM model_minute_usage WHERE ts < $4
                    )
                    INSERT INTO model_daily_usage (model, pt_date, requests, tokens)
                    VALUES ($1, $5, 1, $3)
                    ON CONFLICT(model, pt_date) DO UPDATE SET
                        requests = model_daily_usage.requests + 1,
                        tokens = model_daily_usage.tokens + excluded.tokens
                    """,
                    model_name,
                    ts,
                    tokens,
                    ts - 120.0,
                    pt_date,
                )
            return

        await self.conn.execute(
            "INSERT INTO model_minute_usage (model, ts, tokens) VALUES (?, ?, ?)",
            (model_name, ts, tokens),
        )
        await self.conn.execute(
            """
            INSERT INTO model_daily_usage (model, pt_date, requests, tokens)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(model, pt_date) DO UPDATE SET
                requests = model_daily_usage.requests + 1,
                tokens = model_daily_usage.tokens + excluded.tokens
            """,
            (model_name, pt_date, tokens),
        )
        await self.conn.execute(
            "DELETE FROM model_minute_usage WHERE ts < ?",
            (ts - 120.0,),
        )
        await self.conn.commit()

    async def get_user_usage_counts(
        self, user_id: int, hour_cutoff: float, pt_date: str
    ) -> tuple[int, int]:
        """Return (hourly_used, daily_used) in one SQL round-trip."""
        row = await self._fetchone(
            """
            SELECT
                (SELECT COUNT(*) FROM user_usage WHERE user_id = ? AND ts >= ?) AS hourly_used,
                (SELECT COUNT(*) FROM user_usage WHERE user_id = ? AND pt_date = ?) AS daily_used
            """,
            (user_id, hour_cutoff, user_id, pt_date),
        )
        if not row:
            return 0, 0
        return int(row["hourly_used"]), int(row["daily_used"])

    async def record_user_usage_row(self, user_id: int, ts: float, pt_date: str) -> None:
        if self.is_postgres:
            async with self._pool.acquire() as conn:
                await conn.execute(
                    """
                    WITH del_old AS (
                        DELETE FROM user_usage WHERE ts < $3
                    )
                    INSERT INTO user_usage (user_id, ts, pt_date) VALUES ($1, $2, $4)
                    """,
                    user_id,
                    ts,
                    ts - 172800.0,
                    pt_date,
                )
            return
        await self.conn.execute(
            "INSERT INTO user_usage (user_id, ts, pt_date) VALUES (?, ?, ?)",
            (user_id, ts, pt_date),
        )
        await self.conn.execute("DELETE FROM user_usage WHERE ts < ?", (ts - 172800.0,))
        await self.conn.commit()

    async def get_daily_usage_map(self, pt_date: str) -> dict[str, tuple[int, int]]:
        rows = await self._fetchall(
            "SELECT model, requests, tokens FROM model_daily_usage WHERE pt_date = ?",
            (pt_date,),
        )
        return {str(r["model"]): (int(r["requests"]), int(r["tokens"])) for r in rows}

    # ------------------------------------------------------------------
    # Prompt cache
    # ------------------------------------------------------------------
    async def get_cached_response(self, cache_key: str, ttl_sec: int) -> tuple[str, str] | None:
        if ttl_sec <= 0:
            return None
        cutoff = time.time() - ttl_sec
        row = await self._fetchone(
            "SELECT model, response_text, created_at FROM prompt_cache WHERE cache_key = ?",
            (cache_key,),
        )
        if not row:
            return None
        if float(row["created_at"]) < cutoff:
            await self._execute("DELETE FROM prompt_cache WHERE cache_key = ?", (cache_key,))
            return None
        return str(row["model"]), str(row["response_text"])

    async def set_cached_response(self, cache_key: str, model: str, response_text: str) -> None:
        await self._execute(
            """
            INSERT INTO prompt_cache (cache_key, model, response_text, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(cache_key) DO UPDATE SET
                model = excluded.model,
                response_text = excluded.response_text,
                created_at = excluded.created_at
            """,
            (cache_key, model, response_text, time.time()),
        )

    # ------------------------------------------------------------------
    # Pending captionless media
    # ------------------------------------------------------------------
    async def save_pending_media(
        self,
        token: str,
        chat_id: int,
        user_id: int,
        file_id: str,
        media_kind: str,
        file_name: str | None = None,
        mime_type: str | None = None,
        file_size: int | None = None,
    ) -> None:
        await self._execute(
            """
            INSERT INTO pending_media (token, chat_id, user_id, file_id, media_kind, file_name, mime_type, file_size, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (token, chat_id, user_id, file_id, media_kind, file_name, mime_type, file_size, time.time()),
        )

    async def get_pending_media(self, token: str, ttl_sec: int) -> dict[str, Any] | None:
        row = await self._fetchone("SELECT * FROM pending_media WHERE token = ?", (token,))
        if not row:
            return None
        if time.time() - float(row["created_at"]) > ttl_sec:
            await self._execute("DELETE FROM pending_media WHERE token = ?", (token,))
            return None
        return row

    async def delete_pending_media(self, token: str) -> None:
        await self._execute("DELETE FROM pending_media WHERE token = ?", (token,))

    # ------------------------------------------------------------------
    # Global stats (for /stats owner command)
    # ------------------------------------------------------------------
    async def get_global_stats(self, pt_date: str) -> dict[str, Any]:
        counts = await self._fetchone(
            """
            SELECT
                (SELECT COUNT(*) FROM users) AS total_users,
                (SELECT COUNT(*) FROM users WHERE is_blocked = 1) AS blocked_users,
                (SELECT COUNT(*) FROM chats) AS total_chats,
                (SELECT COUNT(*) FROM turns) AS total_turns
            """
        )
        daily_rows = await self._fetchall(
            "SELECT model, requests, tokens FROM model_daily_usage WHERE pt_date = ? ORDER BY requests DESC",
            (pt_date,),
        )
        return {
            "total_users": int(counts["total_users"]) if counts else 0,
            "blocked_users": int(counts["blocked_users"]) if counts else 0,
            "total_chats": int(counts["total_chats"]) if counts else 0,
            "total_turns": int(counts["total_turns"]) if counts else 0,
            "today_models": daily_rows,
        }
