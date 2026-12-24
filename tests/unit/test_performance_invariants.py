"""Invariant tests for performance-optimized storage, sync, scoring, auth, and startup."""

import asyncio
import hashlib
import http.client
import io
import json
import os
import ssl
import subprocess
import sys
from unittest.mock import AsyncMock, Mock
from urllib.parse import urlsplit

import pytest
from PIL import Image

from boss_zhipin_mcp.browser import console, resume
from boss_zhipin_mcp.browser.urls import is_boss_url
from boss_zhipin_mcp.remote.auth import ClientVerifier
from boss_zhipin_mcp.services.scoring import score_candidates
from boss_zhipin_mcp.storage import candidates, connector
from boss_zhipin_mcp.storage.candidates import CandidateDB, decode_snapshot
from boss_zhipin_mcp.storage.connector import ConnectorStore
from tests.support import ROOT


def test_incremental_serializer_matches_json_dumps_across_lifecycle(tmp_path):
    path = tmp_path / "candidates_db.json"
    db = CandidateDB(path)
    special_ids = ['a"b', "c\\d", "中文-1", "plain"]
    db.bulk_add([{"expectId": eid, "name": f"N-{eid}"} for eid in special_ids], "kw")
    db.update('a"b', notes="line1\nline2", score=88)
    db.shortlist({"plain": 95})
    preview = db.cleanup(
        expect_ids=["c\\d"], status=None, before_date=None, confirmation_token=None
    )
    db.cleanup(
        expect_ids=["c\\d"],
        status=None,
        before_date=None,
        confirmation_token=preview["confirmation_token"],
    )
    db.bulk_add([{"expectId": "c\\d", "name": "re-added"}], "kw2")

    raw = path.read_bytes()
    parsed = decode_snapshot(raw)
    canonical = json.dumps(
        parsed, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    assert raw == canonical
    assert db._read_stamp == db.store.stamp()


def _naive_changes_since(db, cursor, limit):
    position, start, boundary = db.validate_cursor(cursor)
    sync = db._sync()
    epoch = sync["epoch"]
    latest = sync["version"]
    end = latest if boundary is None else boundary
    if position == latest:
        return [], db.cursor(), False
    pending = []
    for eid, (created, updated) in sync["changes"].items():
        added = created > start
        key = created if added else updated
        if position < key <= end:
            pending.append((key, eid, "added" if added else "updated"))
    pending.sort()
    page = pending[:limit]
    rows = [(kind, db.get(eid)) for _, eid, kind in page]
    if len(pending) > limit:
        return rows, f"{epoch}:{page[-1][0]}:{start}:{end}", True
    return rows, f"{epoch}:{end}", end < latest


@pytest.mark.parametrize("limit", [1, 2, 5, 10])
def test_indexed_changes_since_matches_reference(tmp_path, limit):
    path = tmp_path / "sync.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "candidates": {
                    f"legacy-{i}": {"expectId": f"legacy-{i}", "status": "new"}
                    for i in range(4)
                },
            }
        ),
        encoding="utf-8",
    )
    db = CandidateDB(path)
    c0 = db.cursor()
    db.update("legacy-1", notes="v1")
    db.bulk_add([{"expectId": f"add-{i}"} for i in range(6)], "kw")
    c1 = db.cursor()
    db.update("add-2", notes="updated-after-add")
    db.update("legacy-3", notes="updated-legacy")
    db.bulk_add([{"expectId": "add-6"}], "kw")

    for start_cursor in (c0, c1):
        cur = start_cursor
        while True:
            expected = _naive_changes_since(db, cur, limit)
            actual = db.changes_since(cur, limit)
            assert actual == expected
            cur = actual[1]
            if not actual[2]:
                break


def test_status_index_and_stats_cache_preserve_order_and_isolation(tmp_path):
    db = CandidateDB(tmp_path / "order.json")
    db.bulk_add([{"expectId": eid} for eid in ("e1", "e2", "e3", "e4")], "kw")
    assert [r["expectId"] for r in db.query(status="new")] == ["e1", "e2", "e3", "e4"]

    db.update("e2", status="viewed")
    db.update("e2", status="new")
    assert [r["expectId"] for r in db.query(status="new")] == ["e1", "e2", "e3", "e4"]

    stats_a = db.stats()
    stats_a["by_status"]["new"] = 999
    assert db.stats()["by_status"]["new"] == 4


def test_scoring_tie_breaking_and_filter_precedence(tmp_path):
    db = CandidateDB(tmp_path / "score.json")
    db.bulk_add(
        [
            {"expectId": "a", "age": "28岁", "salary": "20K", "fullText": "Python"},
            {"expectId": "b", "age": "28岁", "salary": "20K", "fullText": "Python"},
            {"expectId": "c", "age": "28岁", "salary": "20K", "fullText": "Python"},
            {
                "expectId": "both",
                "age": "45岁",
                "salary": "60K",
                "jobStatus": "暂不考虑",
            },
        ],
        "kw",
    )
    profile = {
        "filter": {"max_age": 35, "max_salary_k": 35, "exclude_status": ["暂不考虑"]},
        "scoring": {"tech_keywords": ["Python"]},
    }
    top, total, filtered, passed = score_candidates(db, profile, 2)
    assert total == 4 and passed == 3
    assert filtered == {"age": 1, "salary": 0, "status": 0}
    assert [row["expectId"] for row in top] == ["a", "b"]


def test_client_verifier_detects_same_length_rotation(tmp_path):
    path = tmp_path / "clients.json"
    tok_a = "a" * 48
    tok_b = "b" * 48

    def write_grant(token):
        path.write_text(
            json.dumps(
                [
                    {
                        "client_id": "reader",
                        "sha256": hashlib.sha256(token.encode()).hexdigest(),
                        "scopes": ["read"],
                        "expires_at": 4000000000,
                    }
                ]
            )
        )

    write_grant(tok_a)
    verifier = ClientVerifier(path)
    assert asyncio.run(verifier.verify_token(tok_a)) is not None
    write_grant(tok_b)
    assert asyncio.run(verifier.verify_token(tok_a)) is None
    assert asyncio.run(verifier.verify_token(tok_b)) is not None


def test_connector_store_single_decode_handoff(monkeypatch):
    payload = b'{"version":2,"candidates":{"x":{"expectId":"x","status":"new"}}}'
    store = ConnectorStore("a" * 32, "b" * 64)
    store._request = lambda op, **kw: (
        "k",
        {"status": "ok", "data": connector.encode(payload)},
    )
    calls = 0
    real_decode = candidates.decode_snapshot

    def counting_decode(data):
        nonlocal calls
        calls += 1
        return real_decode(data)

    monkeypatch.setattr(candidates, "decode_snapshot", counting_decode)
    monkeypatch.setattr(connector, "decode_snapshot", counting_decode)
    db = CandidateDB(store)
    db.refresh()
    assert db.total == 1 and calls == 1


def test_server_import_defers_playwright_and_pillow():
    code = (
        f"import sys; sys.path.insert(0, {str(ROOT / 'src')!r}); "
        "from boss_zhipin_mcp.server import RecruiterServer; "
        "assert 'playwright' not in sys.modules; "
        "assert 'PIL' not in sys.modules; "
        "assert 'pyzbar' not in sys.modules"
    )
    subprocess.run([sys.executable, "-IB", "-c", code], check=True, timeout=30)


def test_render_qr_matches_reference_pixel_mapping():
    img = Image.new("L", (100, 100))
    px = img.load()
    for y in range(100):
        for x in range(100):
            px[x, y] = (x * 13 + y * 29) % 256
    buf = io.BytesIO()
    img.save(buf, "PNG")
    size = os.terminal_size((90, 47))
    actual = console.render_qr(buf.getvalue(), size)

    resized = img.resize((80, 80), Image.Resampling.BOX)
    rpx = resized.load()
    border = " " * 88
    expected_rows = [border, border]
    for y in range(0, 80, 2):
        line = "".join(
            " ▀▄█"[(rpx[x, y] < 128) + 2 * (rpx[x, y + 1] < 128)] for x in range(80)
        )
        expected_rows.append(f"    {line}    ")
    expected = "\033[30;107m" + "\n".join(expected_rows + [border, border]) + "\033[0m"
    assert actual == expected


def test_status_index_handles_int_expect_id_missing_and_unhashable_status(tmp_path):
    path = tmp_path / "edge.json"
    path.write_text(
        json.dumps(
            {
                "version": 2,
                "candidates": {
                    "1001": {"expectId": 1001, "status": "new"},
                    "no-status": {"expectId": "no-status"},
                    "bad-status": {"expectId": "bad-status", "status": ["list"]},
                },
            }
        ),
        encoding="utf-8",
    )
    db = CandidateDB(path)
    assert db.query(status="unknown") == []
    assert [r["expectId"] for r in db.query(status="new")] == [1001]

    preview = db.cleanup(
        expect_ids=None, status="unknown", before_date=None, confirmation_token=None
    )
    assert preview["matched"] == 0

    preview = db.cleanup(
        expect_ids=None, status="new", before_date=None, confirmation_token=None
    )
    assert preview["matched"] == 1
    result = db.cleanup(
        expect_ids=None,
        status="new",
        before_date=None,
        confirmation_token=preview["confirmation_token"],
    )
    assert result["cleared"] == 1 and not db.has("1001") and db.has("no-status")


def test_connector_keepalive_ssl_eof_retry_and_gateway_no_double_retry(monkeypatch):
    assert connector._transient(ssl.SSLEOFError())
    assert connector._transient(ssl.SSLZeroReturnError())
    assert not connector._transient(ssl.SSLCertVerificationError())

    address = urlsplit("https://example.invalid")
    ctx = object()
    attempts = []

    def make_conn(host, port, timeout, context):
        conn = Mock()
        conn.sock = object()

        def request(method, route, payload, headers):
            attempts.append(json.loads(payload))

        conn.request.side_effect = request
        if len(attempts) == 0:
            # First call succeeds and leaves keep-alive socket cached.
            resp = Mock(status=200, will_close=False)
            resp.read.return_value = b"{}"
            conn.getresponse.return_value = resp
        else:
            resp = Mock(status=200, will_close=False)
            resp.read.return_value = b'{"ok":true}'
            conn.getresponse.return_value = resp
        return conn

    monkeypatch.setattr(http.client, "HTTPSConnection", make_conn)
    connector._drop_connection()
    try:
        assert connector.poll(address, "t" * 48, {"store": "a" * 32}, ctx) == {}
        # Simulate idle TLS EOF on reused socket: heartbeat retries once transparently.
        connector._POLL_STATE.conn.getresponse.side_effect = ssl.SSLEOFError("eof")
        assert connector.poll(address, "t" * 48, {"store": "a" * 32}, ctx) == {
            "ok": True
        }
        assert len(attempts) == 3

        # HTTP 503 on reused socket must NOT retry immediately inside poll().
        resp_503 = Mock(status=503, will_close=False)
        resp_503.read.return_value = b""
        connector._POLL_STATE.conn.getresponse.side_effect = None
        connector._POLL_STATE.conn.getresponse.return_value = resp_503
        with pytest.raises(ConnectionError):
            connector.poll(address, "t" * 48, {"store": "a" * 32}, ctx)
        assert len(attempts) == 4
    finally:
        connector._drop_connection()


def test_connector_decoded_cleared_on_unchanged_refresh():
    payload = b'{"version":2,"candidates":{"x":{"expectId":"x","status":"new"}}}'
    store = ConnectorStore("a" * 32, "b" * 64)
    store._request = lambda op, **kw: (
        "k",
        {"status": "ok", "data": connector.encode(payload)},
    )
    db = CandidateDB(store)
    db.refresh()
    assert store._decoded is None
    db.refresh()
    assert store._decoded is None


def test_uppercase_https_scheme_and_resume_save_task_cleanup():
    assert is_boss_url("HTTPS://www.zhipin.com/web/chat/")

    reader = resume.ResumeReader(Mock())
    reader._resume_screenshots = AsyncMock(return_value=[b"img"])
    reader._candidate_dialog = AsyncMock(return_value=(AsyncMock(), {"expectId": "e1"}))
    reader._save_screenshots = Mock(side_effect=OSError("disk full"))

    async def slow_blocked(*_args):
        await asyncio.sleep(0.01)
        raise resume.SharePanelBlocked

    reader._extract_share_link = slow_blocked
    dialog = AsyncMock()
    dialog.query_selector.return_value = AsyncMock()
    result = asyncio.run(
        reader._read_verified_resume(AsyncMock(), dialog, {"expectId": "e1"}, 0)
    )
    assert result["error"] == "share_panel_open"
