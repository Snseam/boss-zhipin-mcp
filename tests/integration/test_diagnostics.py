import json

import pytest
from fastmcp.exceptions import ToolError

from boss_zhipin_mcp import config, diagnostics
from tests.support import call, run_diagnostic


def test_report_uses_configured_job_and_excludes_protected_records(app):
    app.runtime.profile = {"job": {"city": "杭州", "title": "测试工程师"}}
    call(app.tools["boss_filter_and_score"])
    report = call(app.tools["boss_export_report"])
    assert "杭州 测试工程师" in report and "不限当前岗位" in report
    assert "累计入围" in report and "Top 1" in report


def test_diagnostics_before_dependencies_and_storage(app, tmp_path):
    profile = tmp_path / "search_profile.yaml"
    profile.write_text("private_company: [invalid")
    db = app.runtime.root / "candidates_db.json"
    db.write_text("bad_private_data")
    exit_code, report = run_diagnostic(tmp_path)
    assert exit_code == 1 and report["status"] == "error"
    assert (
        report["checks"]["profile"]["status"]
        == report["checks"]["database"]["status"]
        == "error"
    )
    assert "private" not in str(report) and str(tmp_path) not in str(report)
    assert db.read_text() == "bad_private_data"
    exit_code, report = run_diagnostic(tmp_path, "-ISB")
    assert exit_code == 1 and "fastmcp" in report["checks"]["dependencies"]["missing"]
    assert report["checks"]["profile"]["status"] == "skipped"


def test_diagnostics_are_read_only(app, tmp_path):
    db = app.runtime.root / "candidates_db.json"
    before = db.read_bytes()
    files = set(tmp_path.iterdir())
    exit_code, report = run_diagnostic(tmp_path)
    assert exit_code == 0 and report["candidates_in_db"] == 3
    assert report["checks"]["profile"]["status"] == "warning"
    assert not report["profile_loaded"] and "private" not in str(report)
    assert files == set(tmp_path.iterdir()) and db.read_bytes() == before


def test_diagnostics_check_cdp_without_exposing_session(app, monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setenv("BOSS_CDP_URL", "http://127.0.0.1:19001")
    connection = Mock()
    request = connection.return_value
    response = request.getresponse.return_value
    response.status = 200
    response.read.return_value = b'{"webSocketDebuggerUrl":"ws://127.0.0.1:19001/devtools/browser/private-session"}'
    monkeypatch.setattr(diagnostics.http.client, "HTTPConnection", connection)
    cdp = diagnostics._cdp()
    assert cdp["status"] == "ok" and "private-session" not in str(cdp)
    request.request.assert_called_once_with("GET", "/json/version")
    request.close.assert_called_once()
    response.read.return_value = b"{}"
    assert diagnostics._cdp()["status"] == "warning"
    monkeypatch.setenv("BOSS_CDP_URL", "https://remote.invalid:9222")
    assert diagnostics._cdp()["status"] == "skipped"
    assert connection.call_count == 2


def test_non_browser_or_remote_ws_is_not_a_local_endpoint(app, monkeypatch):
    from unittest.mock import Mock

    connection = Mock()
    monkeypatch.setattr(diagnostics.http.client, "HTTPConnection", connection)
    response = connection.return_value.getresponse.return_value
    response.status = 200
    for url in (
        "ws://example.invalid:9222/devtools/browser/abc",
        "ws://localhost:9000/devtools/browser/abc",
        "ws://127.0.0.1:9222/devtools/page/abc",
    ):
        response.read.return_value = json.dumps({"webSocketDebuggerUrl": url}).encode()
        assert diagnostics.probe_cdp("127.0.0.1", 9222) is None


def test_unreadable_profile_stops_scoring_and_redacts_logs(app, tmp_path, caplog):
    (tmp_path / "search_profile.yaml").write_text(
        "company: [private-name", encoding="utf-8"
    )
    app.runtime.profile = config.load_profile(tmp_path / "search_profile.yaml")
    assert app.runtime.profile is None and "private-name" not in caplog.text
    before = app.runtime.db.cursor()
    with pytest.raises(ToolError, match="INVALID_ARGUMENT"):
        call(app.tools["boss_filter_and_score"])
    assert call(app.tools["boss_pipeline_status"])["cursor"] == before


@pytest.mark.parametrize(
    "key,value",
    [
        ("BOSS_SEARCH_MIN_INTERVAL", "nan"),
        ("BOSS_SEARCH_JITTER_MAX", "-1"),
        ("BOSS_MAX_SEARCHES_PER_DAY", "not-a-number"),
        ("BOSS_MAX_SEARCHES_PER_DAY", "-5"),
    ],
)
def test_rc_invalid_environment_fails_before_startup(
    app, tmp_path, monkeypatch, key, value
):
    monkeypatch.setenv(key, value)
    code, report = run_diagnostic(tmp_path)
    assert code == 1 and report["checks"]["environment"]["status"] == "error"
    assert key in str(report) and "not-a-number" not in str(report)


def test_rc_report_rejects_list_city(app, tmp_path):
    (tmp_path / "search_profile.yaml").write_text(
        "job: {city: [one, two]}", encoding="utf-8"
    )
    code, report = run_diagnostic(tmp_path)
    assert code == 1 and report["checks"]["profile"]["status"] == "error"
    app.runtime.profile = {"job": {"city": ["one", "two"]}}
    app.runtime.db.update("c", status="shortlisted")
    with pytest.raises(ToolError, match="INVALID_ARGUMENT"):
        call(app.tools["boss_export_report"])
