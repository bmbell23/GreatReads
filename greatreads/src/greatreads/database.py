"""Database configuration and session management."""

from sqlalchemy import create_engine
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker, Session
from contextlib import contextmanager
from typing import Generator

from .config import settings

# Create database engine
engine = create_engine(
    settings.database_url,
    connect_args={"check_same_thread": False} if "sqlite" in settings.database_url else {},
    echo=settings.debug
)

# Create session factory
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

# Create base class for models
Base = declarative_base()


def get_db() -> Generator[Session, None, None]:
    """Get database session for FastAPI dependency injection."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def get_db_session() -> Generator[Session, None, None]:
    """Get database session for direct use."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def create_tables():
    """Create all database tables + apply lightweight additive column migrations."""
    Base.metadata.create_all(bind=engine)
    _ensure_columns()


def _ensure_columns():
    """Idempotently add columns that model classes gained after the table was first
    created (SQLite create_all won't ALTER existing tables). Safe to run every startup;
    keeps an existing/restored DB in sync with the models. Additive only — no data loss."""
    from sqlalchemy import inspect, text
    wanted = {
        "books": {
            "description": "TEXT",       # synopsis (#149)
            "public_rating": "REAL",     # community rating, separate from user ratings (#149)
            "audio_duration_seconds": "INTEGER",   # audiobook length from ABS (#213)
            "word_count_source": "VARCHAR",        # ebook / audio / typed (#558)
        },
    }
    insp = inspect(engine)
    existing_tables = set(insp.get_table_names())
    with engine.begin() as conn:
        for table, cols in wanted.items():
            if table not in existing_tables:
                continue
            have = {c["name"] for c in insp.get_columns(table)}
            for name, coltype in cols.items():
                if name not in have:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {coltype}"))
                    if (table, name) == ("books", "word_count_source"):
                        _keep_known_good_word_counts(conn)


def _keep_known_good_word_counts(conn):
    """Once, when the column is added (#558): two books whose linked ebook isn't the same
    text, so its count must not replace theirs. Calibre's "Little Women" file is Part One
    only, and "Magician: Apprentice" is linked to the combined "Magician"."""
    from sqlalchemy import text
    for book_id, title in ((2038, "Little Women"), (733, "Magician: Apprentice")):
        conn.execute(text("UPDATE books SET word_count_source = 'typed' "
                          "WHERE id = :i AND title = :t"), {"i": book_id, "t": title})


def drop_tables():
    """Drop all database tables."""
    Base.metadata.drop_all(bind=engine)
