import asyncio
import errno
import json
import socket
import ssl
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from boss_zhipin_mcp.storage import checkpoint, connector
from boss_zhipin_mcp.storage.backend import FileStore, WriteUnconfirmed, check_revision
from boss_zhipin_mcp.storage.candidates import CandidateDB
from boss_zhipin_mcp.tools.candidates import CandidateTools
from boss_zhipin_mcp.tools.local_reads import register_local_reads

STORE_ID = "a" * 32
DIGEST = "b" * 64
FIXTURE = (
    b'{"version":2,"candidates":{"a":{"expectId":"a","status":"new","skills":["x"]}}}'
)


class MemoryStore:
    identity = b"test"
    payload = FIXTURE

    def read(self):
        return self.payload

    def write(self, data, expected):
        check_revision(self.payload, expected)
        self.payload = data


async def planned_delete(db):
    delete = CandidateTools(SimpleNamespace(db=db)).boss_clear_dedup
    preview = await delete(status="new")
    return delete(status="new", confirmation_token=preview["confirmation_token"])


def test_delete_after_lost_ack_is_not_reported_as_zero():
    store = MemoryStore()
    db = CandidateDB(store)

    def lose_ack(data, expected):
        store.payload = data
        raise OSError("sensitive driver diagnostic")

    store.write = lose_ack

    async def exercise():
        delete = await planned_delete(db)
        result = await delete
        assert result["status"] == "unknown"
        assert result["error_code"] == "WRITE_UNCONFIRMED"
        assert result["operation_id"] and "cleared" not in result
        assert not result["retryable"] and result["requires_user_action"]
        assert "sensitive" not in str(result)
        assert json.loads(store.payload)["candidates"] == {}

    asyncio.run(exercise())


def test_cancelling_queued_delete_never_dispatches():
    store = MemoryStore()
    db = CandidateDB(store)
    release = Event()
    entered = Event()

    def blocking_read():
        entered.set()
        assert release.wait(3)

    async def exercise():
        delete = await planned_delete(db)
        occupied = asyncio.create_task(db.run(blocking_read))
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task = asyncio.create_task(delete)
            await asyncio.sleep(0)
            assert not task.done()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
            await occupied
        await db.run(db.refresh)

    asyncio.run(exercise())
    assert store.payload == FIXTURE


def test_cancel_during_revision_check_stops_before_write():
    store = MemoryStore()
    db = CandidateDB(store)
    entered = Event()
    release = Event()

    def blocking_read():
        entered.set()
        assert release.wait(3)
        return store.payload

    async def exercise():
        delete = await planned_delete(db)
        store.read = blocking_read
        task = asyncio.create_task(delete)
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        await db.run(db.refresh)
        assert db.total == 1

    asyncio.run(exercise())
    assert store.payload == FIXTURE


@pytest.mark.parametrize("detail", ["full", "compact"])
def test_query_is_detached_before_other_writes(detail):
    store = MemoryStore()
    db = CandidateDB(store)
    query, _ = register_local_reads(FastMCP("fixture"), lambda: db)

    def failed_write(data, expected):
        raise OSError("fixture")

    async def exercise():
        rows = await query(detail=detail)
        if detail == "full":
            rows[0]["skills"].append("other")
            assert db.get("a")["skills"] == ["x"]
        store.write = failed_write
        with pytest.raises(WriteUnconfirmed):
            await db.run(db.update, "a", status="rejected")
        assert rows[0]["status"] == "new"
        assert store.payload == FIXTURE

    asyncio.run(exercise())


def test_query_classifies_removed_database_separately_from_bad_filter():
    store = MemoryStore()
    db = CandidateDB(store)
    query, _ = register_local_reads(FastMCP("fixture"), lambda: db)

    async def exercise():
        with pytest.raises(ToolError, match="INVALID_ARGUMENT"):
            await query(date_from="not a date")
        store.payload = None
        with pytest.raises(ToolError, match="DATA_CONFLICT"):
            await query(expect_id="a")

    asyncio.run(exercise())


@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("backend", ["file", "connector"])
def test_initial_cursor_shared_with_paired_checkpoint(
    tmp_path, monkeypatch, legacy, backend
):
    (tmp_path / ".boss-storage-id").write_text(STORE_ID)
    store = FileStore(tmp_path / "candidates_db.json")
    if legacy:
        store.path.write_bytes(FIXTURE)
    cloud = connector.ConnectorStore(STORE_ID, DIGEST)
    cloud.read = store.read
    cloud.write = store.write
    db = CandidateDB(cloud)
    cursor = db.cursor()
    monkeypatch.setenv("BOSS_STORAGE_BACKEND", backend)
    monkeypatch.setenv("BOSS_STORE_ID", STORE_ID)
    path = (
        tmp_path / ".boss-checkpoints" / checkpoint._checkpoint_name(tmp_path, "codex")
    )
    checkpoint.save_cursor(path, cursor, None)
    assert checkpoint.read_cursor(path) == cursor == CandidateDB(store).cursor()
    assert store.read() == (FIXTURE if legacy else None)
    db.bulk_add([{"expectId": "b"}])
    assert CandidateDB(store).changes_since(cursor, 1)[0][0][1]["expectId"] == "b"
    checkpoint.save_cursor(path, db.cursor(), cursor)


def test_delivered_write_timeout_has_request_id_and_is_not_replayed(monkeypatch):
    store = connector.ConnectorStore(STORE_ID, DIGEST)
    poll = {"store": STORE_ID}
    store.exchange(poll)
    sent = []

    def timeout(**kwargs):
        sent.append(store.exchange(poll))
        raise TimeoutError

    future = Mock(result=timeout)
    future.done.return_value = False
    monkeypatch.setattr(connector, "Future", lambda: future)
    with pytest.raises(WriteUnconfirmed) as error:
        store.write(FIXTURE, None)
    assert error.value.operation_id == sent[0]["id"]
    assert store.exchange(poll) == {}


def test_transient_network_failures_back_off_without_replaying(tmp_path, monkeypatch):
    job = {"id": "one"}
    errors = [
        socket.gaierror(socket.EAI_AGAIN, "fixture"),
        OSError(errno.ENETUNREACH, "fixture"),
    ]
    poll = Mock(
        side_effect=[
            job,
            *errors,
            *errors,
            *errors,
            *errors,
            {},
            TimeoutError(),
            ValueError("stop"),
        ]
    )
    pause = Mock()
    apply = Mock(return_value={"id": "one", "status": "ok"})
    monkeypatch.setattr(connector, "poll", poll)
    monkeypatch.setattr(connector, "check_pair", Mock())
    monkeypatch.setattr(connector, "apply_job", apply)
    monkeypatch.setattr(connector, "time", SimpleNamespace(sleep=pause))
    with pytest.raises(ValueError, match="stop"):
        connector._poll_loop(tmp_path, STORE_ID, None, None, None)
    assert [c.args[0] for c in pause.call_args_list] == [
        1,
        2,
        4,
        8,
        16,
        30,
        30,
        30,
        1,
        1,
    ]
    assert [c.args[2].get("id") for c in poll.call_args_list].count("one") == 1
    apply.assert_called_once()


@pytest.mark.parametrize(
    "error",
    [
        ssl.SSLCertVerificationError(),
        PermissionError(),
        socket.gaierror(socket.EAI_NONAME, "fixture"),
    ],
)
def test_permanent_failures_are_not_retried(tmp_path, monkeypatch, error):
    poll = Mock(side_effect=error)
    monkeypatch.setattr(connector, "poll", poll)
    with pytest.raises(type(error)):
        connector._poll_loop(tmp_path, STORE_ID, None, None, None)
    poll.assert_called_once()
