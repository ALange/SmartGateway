from sqlalchemy import text

from app.db import engine


def test_sqlite_runs_in_wal_mode_with_busy_timeout():
    with engine.connect() as c:
        assert c.execute(text("PRAGMA journal_mode")).scalar() == "wal"
        assert c.execute(text("PRAGMA synchronous")).scalar() == 1  # NORMAL
        assert c.execute(text("PRAGMA busy_timeout")).scalar() >= 15000
