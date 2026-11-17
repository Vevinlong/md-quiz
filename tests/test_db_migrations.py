from concurrent.futures import ThreadPoolExecutor

import pytest

from backend.md_quiz.storage import db


@pytest.mark.parametrize("value", [2, "2", {"value": 2}])
def test_schema_version_accepts_legacy_formats(value):
    with db.conn_scope() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO runtime_kv(key, value) VALUES (%s, %s)",
                (db._SCHEMA_VERSION_KEY, db._json_param(value)),
            )
    assert db._get_schema_version() == 2
    db._run_migrations()
    assert db.get_runtime_kv(db._SCHEMA_VERSION_KEY) == {"value": max(v for v, _, _ in db._MIGRATIONS)}


@pytest.mark.parametrize("value", [True, -1, "bad", {}, None, 2.5])
def test_schema_version_rejects_invalid_values(value):
    with db.conn_scope() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO runtime_kv(key, value) VALUES (%s, %s)",
                (db._SCHEMA_VERSION_KEY, db._json_param(value)),
            )
    try:
        with pytest.raises(ValueError, match="Invalid database schema version"):
            db._run_migrations()
    finally:
        with db.conn_scope() as conn:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM runtime_kv WHERE key=%s", (db._SCHEMA_VERSION_KEY,))


def test_migration_version_and_changes_rollback_together():
    original = list(db._MIGRATIONS)

    def failure(conn):
        with conn.cursor() as cur:
            cur.execute("INSERT INTO runtime_kv(key, value) VALUES ('migration-test', '{}')")
        raise RuntimeError("migration-test-failure")

    db._MIGRATIONS.append((999, "test failure", failure))
    try:
        with pytest.raises(RuntimeError, match="migration-test-failure"):
            db._run_migrations()
        assert db._get_schema_version() == 0
        assert db.get_runtime_kv("migration-test") is None
    finally:
        db._MIGRATIONS[:] = original
    db._run_migrations()
    assert db._get_schema_version() == max(v for v, _, _ in original)


def test_concurrent_and_repeated_migrations():
    with ThreadPoolExecutor(max_workers=3) as executor:
        list(executor.map(lambda _: db._run_migrations(), range(3)))
    db._run_migrations()
    assert db._get_schema_version() == max(v for v, _, _ in db._MIGRATIONS)
