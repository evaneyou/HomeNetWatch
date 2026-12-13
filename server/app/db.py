from collections.abc import Generator

from sqlalchemy import create_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.config import get_settings


class Base(DeclarativeBase):
    pass


def session_limits(cfg=None) -> str:
    """libpq `options` that cap how long one statement, lock wait or idle transaction can hold a connection."""
    cfg = cfg or get_settings()
    limits = {
        "statement_timeout": cfg.db_statement_timeout_ms,
        "lock_timeout": cfg.db_lock_timeout_ms,
        "idle_in_transaction_session_timeout": cfg.db_idle_in_transaction_timeout_ms,
    }
    return " ".join(f"-c {name}={max(int(value), 0)}" for name, value in limits.items())


settings = get_settings()
engine = create_engine(
    settings.database_url,
    pool_pre_ping=True,
    connect_args={"options": session_limits(settings)},
)
SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)


def get_db() -> Generator[Session, None, None]:
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
