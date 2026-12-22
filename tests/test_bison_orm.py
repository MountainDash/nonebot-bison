"""Exercise the ORM CLI entry point and plugin loader without sharing process-global registries."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from courier.presets.sqlite_store import schema


def _host(
    directory: Path,
    command: str,
    *,
    mode: str = "default",
    extra_env: dict[str, str] | None = None,
    failure: str | None = None,
) -> None:
    result = subprocess.run(
        [sys.executable, str(Path(__file__).with_name("orm_host.py")), command, mode],
        cwd=directory,
        env={key: os.environ[key] for key in ("PATH", "SYSTEMROOT") if key in os.environ}
        | {"HOME": str(directory)}
        | ({} if extra_env is None else extra_env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    output = result.stdout + result.stderr
    if failure is None:
        assert result.returncode == 0, output
    else:
        assert result.returncode != 0 and failure in output, output


def _tables(db: sqlite3.Connection) -> set[str]:
    return {name for (name,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_plugin_discovers_the_migration_and_both_table_sets_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "host.db"
    _host(tmp_path, "load")
    assert not path.exists()
    _host(tmp_path, "upgrade")
    _host(tmp_path, "check")
    _host(tmp_path, "start")
    _host(tmp_path, "upgrade")
    with closing(sqlite3.connect(path)) as db:
        assert _tables(db) == set(schema.metadata.tables) | {
            "alembic_version",
            "bison_sources",
            "bison_destinations",
            "bison_subscriptions",
            "bison_credentials",
        }
        assert db.execute("SELECT version_num FROM alembic_version").fetchall() == [("c18b1a000001",)]
        assert db.execute("SELECT * FROM courier_schema_version").fetchall() == [(1, schema.SCHEMA_VERSION)]
        assert (
            db.execute("SELECT id FROM bison_sources").fetchall()
            == db.execute("SELECT id FROM courier_parcels").fetchall()
        )
        assert db.execute("SELECT count(*) FROM bison_sources").fetchone() == (1,)
        with pytest.raises(sqlite3.IntegrityError, match="identity is immutable"):
            _ = db.execute("UPDATE bison_sources SET line = 'different'")


@pytest.mark.parametrize("table", ["bison_sources", "courier_parcels"])
def test_orm_check_detects_drift_in_either_table_set(tmp_path: Path, table: str) -> None:
    _host(tmp_path, "upgrade")
    with closing(sqlite3.connect(tmp_path / "host.db")) as db:
        _ = db.execute(f"ALTER TABLE {table} ADD COLUMN unexpected TEXT")
        db.commit()
        _host(tmp_path, "check", failure="unexpected")
        assert "unexpected" in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}


def test_missing_or_wrong_transport_version_stops_startup_without_repair(tmp_path: Path) -> None:
    _host(tmp_path, "upgrade", mode="bind")
    for version in (schema.SCHEMA_VERSION + 1, None):
        with closing(sqlite3.connect(tmp_path / "host.db")) as db:
            if version is None:
                _ = db.execute("DELETE FROM courier_schema_version")
            else:
                _ = db.execute("UPDATE courier_schema_version SET version = ?", (version,))
            db.commit()
            _host(tmp_path, "start", mode="bind", failure="courier schema version")
            assert db.execute("SELECT version FROM courier_schema_version").fetchall() == (
                [] if version is None else [(version,)]
            )


def test_migration_collision_rolls_back_without_adopting_or_dropping_existing_tables(tmp_path: Path) -> None:
    with closing(sqlite3.connect(tmp_path / "host.db")) as db:
        _ = db.execute("CREATE TABLE courier_lanes (legacy TEXT)")
        _ = db.execute("INSERT INTO courier_lanes VALUES ('keep')")
        db.commit()
        _host(tmp_path, "upgrade", failure="already exists")
        assert _tables(db) - {"alembic_version"} == {"courier_lanes"}
        assert db.execute("SELECT * FROM courier_lanes").fetchall() == [("keep",)]
        if "alembic_version" in _tables(db):
            assert db.execute("SELECT * FROM alembic_version").fetchall() == []


@pytest.mark.parametrize(
    ("mode", "message"),
    [
        ("other", "expects dialect 'sqlite', got 'postgresql'"),
        ("memory", "requires a file database"),
        ("multiple", "single default"),
        ("sync", "ALEMBIC_STARTUP_CHECK"),
        ("bad_impl", "Input tag 'postgresql' found using 'impl' does not match any of the expected tags: 'sqlite'"),
        ("bad_option", "Extra inputs are not permitted"),
    ],
)
def test_invalid_orm_configuration_is_rejected_before_database_use(tmp_path: Path, mode: str, message: str) -> None:
    _host(tmp_path, "load", mode=mode, failure=message)
    assert not (tmp_path / "host.db").exists()


def test_bison_storage_tagged_config_applies_dialect_options_via_env(tmp_path: Path) -> None:
    kwargs_dir = tmp_path / "kwargs"
    kwargs_dir.mkdir()
    _host(kwargs_dir, "upgrade", mode="custom_timeout")
    _host(kwargs_dir, "start", mode="custom_timeout")

    env_dir = tmp_path / "env"
    env_dir.mkdir()
    _host(env_dir, "upgrade", mode="env_timeout")
    _host(
        env_dir,
        "start",
        mode="env_timeout",
        extra_env={"BISON_STORAGE": '{"impl":"sqlite","busy_timeout_ms":1777}'},
    )
