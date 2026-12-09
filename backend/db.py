"""Database layer.

* Local dev  -> SQLite file (used when DATABASE_URL is unset).
* Production -> PostgreSQL through psycopg 3 (Supabase Supavisor Session Pooler).

Everything that can fail because of configuration (missing / malformed
DATABASE_URL, unreachable database) is raised lazily as ``DatabaseConfigError``
or a SQLAlchemy error at *request time*, never at import time, so a bad
environment variable can never crash the whole serverless function on cold
start. ``backend.main`` turns those errors into clean JSON responses.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import Column, DateTime, Integer, String, Text, create_engine, text
from sqlalchemy.engine import Engine, make_url
from sqlalchemy.exc import ArgumentError, DBAPIError, NoSuchModuleError, OperationalError, ProgrammingError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import declarative_base, sessionmaker
from sqlalchemy.pool import NullPool

log = logging.getLogger("stt.db")

ROOT = Path(__file__).resolve().parent.parent
IS_VERCEL = bool(os.getenv("VERCEL"))

# Arbitrary constant used as the Postgres advisory-lock key for schema creation.
_SCHEMA_LOCK_KEY = 874_233_001


class DatabaseConfigError(RuntimeError):
    """DATABASE_URL is missing / malformed / unusable. Message is safe to show."""


def _clean_env(name: str) -> str:
    """Read an env var, trimming whitespace and accidental wrapping quotes."""
    value = os.getenv(name, "") or ""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
        value = value[1:-1].strip()
    return value


def resolve_database_url() -> str:
    """Return a normalised SQLAlchemy URL string or raise DatabaseConfigError."""
    raw = _clean_env("DATABASE_URL")

    if not raw:
        if IS_VERCEL:
            raise DatabaseConfigError(
                "DATABASE_URL is not set. Add your Supabase Session Pooler connection string "
                "(postgresql://USER:PASSWORD@aws-0-REGION.pooler.supabase.com:5432/postgres) "
                "under Vercel > Project > Settings > Environment Variables, then redeploy. "
                "SQLite is not usable on Vercel because its filesystem is read-only/ephemeral."
            )
        # Local fallback: SQLite file next to the project root (independent of the cwd).
        return f"sqlite:///{(ROOT / 'transcriptions.db').as_posix()}"

    # A common copy/paste accident: markdown-style "[url](url)" or placeholder text.
    if "](" in raw or raw.startswith("[") or "..." in raw.split("@")[-1][:8]:
        raise DatabaseConfigError(
            "DATABASE_URL looks malformed (it contains markdown or placeholder characters). "
            "Use the plain string: postgresql://USER:PASSWORD@HOST:5432/postgres"
        )

    # Normalise scheme variants so psycopg 3 is ALWAYS used, regardless of the
    # SQLAlchemy default driver (psycopg2 in 2.0, psycopg 3 in 2.1+).
    for prefix in ("postgres://", "postgresql://", "postgresql+psycopg2://"):
        if raw.startswith(prefix):
            raw = "postgresql+psycopg://" + raw[len(prefix):]
            break

    try:
        make_url(raw)
    except ArgumentError as exc:
        raise DatabaseConfigError(
            "DATABASE_URL could not be parsed. If the password contains special characters "
            "(@ : / # ? %), URL-encode them (e.g. @ -> %40). Details: " + str(exc).splitlines()[0]
        ) from exc
    return raw


def _is_sqlite(url: str) -> bool:
    return url.startswith("sqlite")


_engine: Optional[Engine] = None
_engine_lock = threading.Lock()


def get_engine() -> Engine:
    """Create the engine on first use (lazy) and reuse it afterwards."""
    global _engine
    if _engine is not None:
        return _engine
    with _engine_lock:
        if _engine is not None:
            return _engine
        url = resolve_database_url()
        try:
            if _is_sqlite(url):
                _engine = create_engine(url, connect_args={"check_same_thread": False}, pool_pre_ping=True)
            else:
                connect_args: dict = {
                    # Required for psycopg 3 behind a Supavisor pooler: never use
                    # server-side prepared statements.
                    "prepare_threshold": None,
                    "connect_timeout": 10,
                }
                host = (make_url(url).host or "").lower()
                if "supabase" in host and "sslmode" not in url:
                    connect_args["sslmode"] = "require"

                kwargs: dict = {"connect_args": connect_args, "pool_pre_ping": True}
                use_null_pool = os.getenv("DB_NULL_POOL", "1" if IS_VERCEL else "0") == "1"
                if use_null_pool:
                    # Each serverless instance would otherwise hold its own idle
                    # connections open and exhaust the pooler's client limit.
                    kwargs["poolclass"] = NullPool
                else:
                    kwargs.update(pool_size=3, max_overflow=2, pool_recycle=300)
                _engine = create_engine(url, **kwargs)
        except (ModuleNotFoundError, NoSuchModuleError) as exc:
            raise DatabaseConfigError(
                "A database driver is missing. Make sure requirements.txt contains "
                "'psycopg[binary]' (psycopg 3). Details: " + str(exc)
            ) from exc
        except ArgumentError as exc:
            raise DatabaseConfigError("Invalid DATABASE_URL: " + str(exc).splitlines()[0]) from exc
    return _engine


SessionLocal = sessionmaker(autocommit=False, autoflush=False)
Base = declarative_base()


class Transcription(Base):
    __tablename__ = "transcriptions"

    id = Column(Integer, primary_key=True, index=True)
    title = Column(String(200), nullable=False)
    content = Column(Text, nullable=False)
    language_detected = Column(String(64), nullable=False, default="Auto")
    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
    )
    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )


# ---------------------------------------------------------------------------
# Schema creation: idempotent + safe when several cold starts run it at once.
# ---------------------------------------------------------------------------
_RACE_MARKERS = (
    "already exists",
    "duplicate key",
    "uniqueviolation",
    "pg_type_typname_nsp_index",
    "pg_class_relname_nsp_index",
    "duplicatetable",
    "duplicateobject",
)

_initialized = False
_init_lock = threading.Lock()


def _looks_like_create_race(exc: BaseException) -> bool:
    msg = f"{type(exc).__name__} {exc} {getattr(exc, 'orig', '')}".lower()
    return any(marker in msg for marker in _RACE_MARKERS)


def _tables_exist(engine: Engine) -> bool:
    from sqlalchemy import inspect

    names = set(inspect(engine).get_table_names())
    return all(t.name in names for t in Base.metadata.sorted_tables)


def init_db(retries: int = 4) -> None:
    """Create tables if missing. Safe to call any number of times, from any
    number of simultaneous workers.

    1. On PostgreSQL we take a transaction-scoped advisory lock so concurrent
       cold starts serialise instead of racing on pg_type / pg_class.
    2. If a race still slips through (e.g. a pooler that ignores the lock), the
       "already exists" / UniqueViolation error is swallowed after verifying the
       tables really exist, otherwise we retry with a short back-off.
    """
    global _initialized
    if _initialized:
        return
    with _init_lock:
        if _initialized:
            return
        engine = get_engine()
        is_pg = engine.dialect.name == "postgresql"
        last_exc: Optional[BaseException] = None

        for attempt in range(1, retries + 1):
            try:
                with engine.begin() as conn:
                    if is_pg:
                        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _SCHEMA_LOCK_KEY})
                    Base.metadata.create_all(bind=conn, checkfirst=True)
                _initialized = True
                return
            except (IntegrityError, ProgrammingError, OperationalError, DBAPIError) as exc:
                last_exc = exc
                if _looks_like_create_race(exc):
                    # Another worker created the objects first. Fine if they're there.
                    try:
                        if _tables_exist(engine):
                            log.info("init_db: schema created concurrently by another worker")
                            _initialized = True
                            return
                    except Exception:  # noqa: BLE001
                        pass
                    time.sleep(0.2 * attempt)
                    continue
                if attempt < retries and isinstance(exc, OperationalError):
                    time.sleep(0.5 * attempt)  # transient connection trouble
                    continue
                raise
        # Out of retries: last chance, maybe the tables are there anyway.
        try:
            if _tables_exist(engine):
                _initialized = True
                return
        except Exception:  # noqa: BLE001
            pass
        if last_exc is not None:
            raise last_exc


def get_db():
    """FastAPI dependency: lazily init the schema, then yield a session."""
    init_db()
    db = SessionLocal(bind=get_engine())
    try:
        yield db
    finally:
        db.close()


def ping() -> None:
    """Cheap connectivity check used by /api/health?db=1."""
    with get_engine().connect() as conn:
        conn.execute(text("SELECT 1"))
