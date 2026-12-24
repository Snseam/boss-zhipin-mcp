import asyncio
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import install
from boss_zhipin_mcp import diagnostics
from boss_zhipin_mcp.runtime import Runtime
from boss_zhipin_mcp.storage.backend import (
    DatabaseChanged,
    FileStore,
    WriteRejected,
    WriteUnconfirmed,
)
from boss_zhipin_mcp.storage.candidates import CandidateDB
from boss_zhipin_mcp.storage.checkpoint import validate_progress
from boss_zhipin_mcp.storage.factory import configured_store
from boss_zhipin_mcp.storage.migrate import migrate
from boss_zhipin_mcp.storage.postgres import PostgresStore
from boss_zhipin_mcp.storage.sync import CursorExpired

URL = "postgresql://fixture:private@db.invalid:6543/fixture"
STORE = "a" * 32


class DriverError(Exception):
    pass


class Connection:
    def __init__(self):
        self.rows = {}
        self.calls = []
        self.corrupt = False

    def __enter__(self):
        self.previous = self.rows.copy()
        return self

    def __exit__(self, exc_type, *_args):
        if exc_type:
            self.rows = self.previous

    def execute(self, query, params=()):
        self.calls.append((query, params))
        if query.startswith("INSERT"):
            self.rows.setdefault(params[0], None)
        if query.startswith("SELECT"):
            (key,) = params
            return SimpleNamespace(
                fetchone=lambda: (self.rows[key],) if key in self.rows else None
            )
        if query.startswith("UPDATE"):
            data, key = params
            self.rows[key] = b"bad" if self.corrupt else data
            return SimpleNamespace(rowcount=1)
        return None


@pytest.fixture
def driver(monkeypatch):
    conn = Connection()
    driver = SimpleNamespace(Error=DriverError, connect=Mock(return_value=conn))
    monkeypatch.setitem(sys.modules, "psycopg", driver)
    return driver


def config(name):
    return {
        "BOSS_STORAGE_BACKEND": name,
        "BOSS_STORE_ID": STORE,
        "BOSS_DATABASE_URL": URL,
    }


@pytest.fixture(params=["file", "postgres", "supabase"])
def store(request, tmp_path, driver):
    backend = configured_store(tmp_path, env=config(request.param))
    if isinstance(backend, PostgresStore):
        backend.initialize()
    return backend


def test_shared_contract_read_write_cursor_and_delete(store):
    db = CandidateDB(store)
    first = db.cursor()
    assert store.read() is None
    assert db.bulk_add([{"expectId": "a"}, {"expectId": "b"}, {"expectId": "b"}]) == (
        2,
        1,
    )
    db.record_view("a", "fixture")
    db.shortlist({"b": 50})
    reloaded = CandidateDB(store)
    changes, cursor, more = reloaded.changes_since(first, 5)
    assert not more and cursor == db.cursor()
    assert [(kind, row["status"]) for kind, row in changes] == [
        ("added", "viewed"),
        ("added", "shortlisted"),
    ]
    conditions = dict(expect_ids=["a"], status=None, before_date=None)
    preview = reloaded.cleanup(**conditions, confirmation_token=None)
    assert preview["matched"] == 1 and reloaded.total == 2
    reloaded.cleanup(**conditions, confirmation_token=preview["confirmation_token"])
    with pytest.raises(CursorExpired):
        CandidateDB(store).changes_since(cursor, 5)
    assert CandidateDB(store).total == 1


def test_conflict_cannot_resurrect_a_record_or_overwrite_a_newer_revision(store):
    one = CandidateDB(store)
    one.bulk_add([{"expectId": "a"}])
    two = CandidateDB(store)
    assert two.total == 1
    one.update("a", score=50)
    with pytest.raises(DatabaseChanged):
        two.update("a", score=77)
    assert two.get("a")["score"] == 50
    assert CandidateDB(store).get("a")["score"] == 50


def test_postgres_requires_explicit_provision_and_verifies_commit(tmp_path, driver):
    store = configured_store(tmp_path, env=config("supabase"))
    conn = driver.connect.return_value
    with pytest.raises(OSError):
        store.read()
    assert conn.rows == {} and not any(q.startswith("CREATE") for q, _ in conn.calls)
    store.initialize()
    db = CandidateDB(store)
    db.bulk_add([{"expectId": "id", "name": "private"}])
    store.initialize()
    assert CandidateDB(store).total == 1
    assert any("FOR UPDATE" in q for q, _ in conn.calls)
    assert all("private@" not in q and STORE not in q for q, _ in conn.calls)
    options = driver.connect.call_args.kwargs
    assert options["sslmode"] == "verify-full" and options["prepare_threshold"] is None
    conn.corrupt = True
    with pytest.raises(DatabaseChanged):
        db.update("id", notes="uncommitted")
    assert "notes" not in db.get("id")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "parameter",
    [
        "dbname=other",
        "host=other.invalid",
        "hostaddr=192.0.2.1",
        "port=1234",
        "user=other",
        "service=other",
        "sslmode=require&dbname=other",
        "%68ost=other.invalid",
    ],
)
def test_plan_rejects_target_override_parameters(parameter):
    with pytest.raises(ValueError) as exc:
        PostgresStore(f"{URL}?{parameter}", STORE)
    assert "private" not in str(exc.value)


def test_plan_and_driver_use_the_same_target(driver):
    store = PostgresStore(URL + "?sslmode=require", STORE)
    store.initialize()
    options = driver.connect.call_args.kwargs
    assert not driver.connect.call_args.args
    assert options["host"] == "db.invalid" and options["port"] == 6543
    assert options["user"] == options["dbname"] == "fixture"
    assert options["sslmode"] == "verify-full"
    assert b"private" not in store.identity
    assert (
        store.identity
        == PostgresStore(URL.replace("private", "rotated"), STORE).identity
    )
    assert store.identity != PostgresStore(URL + "-other", STORE).identity


@pytest.mark.parametrize("key", ["PGHOSTADDR", "PGSERVICE"])
def test_libpq_environment_cannot_route_an_existing_plan(driver, monkeypatch, key):
    store = PostgresStore(URL, STORE)
    monkeypatch.setenv(key, "other")
    with pytest.raises(WriteRejected):
        store.read()
    driver.connect.assert_not_called()


def test_postgres_unknown_only_after_commit_started(driver, monkeypatch):
    store = PostgresStore(URL, STORE)
    store.initialize()
    conn = driver.connect.return_value

    def lose_commit_ack(self, *args):
        raise DriverError("sensitive")

    monkeypatch.setattr(Connection, "__exit__", lose_commit_ack)
    with pytest.raises(WriteUnconfirmed) as exc:
        store.write(b"fixture", None)
    assert conn.rows[STORE] == b"fixture"
    assert "sensitive" not in str(exc.value)
    driver.connect.side_effect = DriverError("fixture")
    with pytest.raises(WriteRejected):
        store.write(b"not submitted", None)


def test_missing_driver_does_not_open_or_create_local_data(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "psycopg", None)
    for key, value in config("supabase").items():
        monkeypatch.setenv(key, value)
    assert diagnostics._database(tmp_path)["status"] == "error"
    with pytest.raises(OSError, match="驱动"):
        Runtime(tmp_path).db.refresh()
    assert not list(tmp_path.iterdir())


def test_driver_failure_redacted_and_never_falls_back(tmp_path, monkeypatch, driver):
    for key, value in config("postgres").items():
        monkeypatch.setenv(key, value)
    driver.connect.side_effect = DriverError(URL)
    db = Runtime(tmp_path).db
    with pytest.raises(OSError) as error:
        asyncio.run(db.run(db.refresh))
    assert "private" not in str(error.value)
    assert "private" not in install.configuration("codex", sys.executable, False)
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("name", ["postgres", "supabase"])
def test_runtime_and_checkpoint_use_selected_store(tmp_path, monkeypatch, driver, name):
    for key, value in config(name).items():
        monkeypatch.setenv(key, value)
    (tmp_path / "candidates_db.json").write_text("not JSON")
    runtime = Runtime(tmp_path)
    runtime.db.store.initialize()
    runtime.db.bulk_add([{"expectId": "a"}])
    validate_progress(tmp_path, runtime.db.cursor(), None)
    assert diagnostics._database(tmp_path)["backend"] == name
    assert (tmp_path / "candidates_db.json").read_text() == "not JSON"


@pytest.mark.parametrize("name", ["postgres", "supabase", "connector", "", "unknown"])
def test_configuration_cannot_silently_use_files(tmp_path, monkeypatch, name):
    monkeypatch.setenv("BOSS_STORAGE_BACKEND", name)
    monkeypatch.delenv("BOSS_STORE_ID", raising=False)
    with pytest.raises(ValueError):
        Runtime(tmp_path)
    assert diagnostics._database(tmp_path)["status"] == "error"
    assert not list(tmp_path.iterdir())


def test_migration_only_copies_verified_candidate_records(store, tmp_path):
    source = FileStore(tmp_path / "original.json")
    db = CandidateDB(source)
    db.bulk_add([{"expectId": "a", "name": "未公开"}])
    db.update("a", notes="confidential")
    data = source.read()
    report = migrate(source, store)
    assert (
        report["count"] == 1
        and "confidential" not in str(report)
        and store.read() is None
    )
    result = migrate(source, store, apply=report["plan"])
    assert result["status"] == "verified" and source.read() == data
    assert CandidateDB(store).get("a") == db.get("a")
    with pytest.raises(CursorExpired):
        CandidateDB(store).validate_cursor(db.cursor())
    with pytest.raises(ValueError, match="已有"):
        migrate(source, store, apply=report["plan"])


def test_migration_rejects_retarget_and_failed_readback(tmp_path, monkeypatch):
    source = FileStore(tmp_path / "source.json")
    target = FileStore(tmp_path / "target.json")
    CandidateDB(source).bulk_add([{"expectId": "a"}])
    original = source.read()
    plan = migrate(source, target)["plan"]
    with pytest.raises(DatabaseChanged):
        migrate(source, FileStore(tmp_path / "other.json"), apply=plan)
    monkeypatch.setattr(
        target, "write", lambda *_: target.path.write_bytes(b'{"candidates":{}}')
    )
    with pytest.raises(OSError, match="校验失败"):
        migrate(source, target, apply=plan)
    assert source.read() == original


def test_migration_rejects_stale_plan_and_duplicate_identifiers(tmp_path):
    source = FileStore(tmp_path / "source.json")
    target = FileStore(tmp_path / "target.json")
    db = CandidateDB(source)
    db.bulk_add([{"expectId": "a"}])
    plan = migrate(source, target)["plan"]
    db.update("a", score=1)
    with pytest.raises(DatabaseChanged):
        migrate(source, target, apply=plan)
    source.path.write_text('{"candidates":{"a":{"expectId":"a"},"a":{"expectId":"a"}}}')
    with pytest.raises(OSError):
        migrate(source, target)
    assert target.read() is None
