import shutil
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from tests.support import ROOT


@pytest.fixture
def app(tmp_path, monkeypatch):
    from boss_zhipin_mcp.server import RecruiterServer

    monkeypatch.setenv("BOSS_DATA_DIR", str(tmp_path))
    server = RecruiterServer(tmp_path)
    db = server.runtime.db
    db.bulk_add([{"expectId": eid, "age": "28岁"} for eid in ("a", "b", "c")])
    db.update("a", first_seen="2025-01-01", status="greeted", notes="private")
    db.update("b", first_seen="2025-01-02", status="rejected")
    db.update("c", first_seen="2025-01-03")
    server.runtime.browser = SimpleNamespace(
        is_alive=True, check_and_screenshot_verification=AsyncMock(return_value=None)
    )
    server.runtime.actions = SimpleNamespace(
        search=AsyncMock(), resume=AsyncMock(), contact=AsyncMock()
    )
    return server


@pytest.fixture
def project(tmp_path, monkeypatch):
    import install

    folder = tmp_path / "演示 安装"
    folder.mkdir()
    for name in (
        "install.py",
        "server.py",
        "demo.py",
        "checkpoint.py",
        "pyproject.toml",
        "uv.lock",
        "LICENSE",
    ):
        shutil.copy(ROOT / name, folder)
    shutil.copytree(
        ROOT / "src", folder / "src", ignore=shutil.ignore_patterns("__pycache__")
    )
    monkeypatch.setattr(install, "ROOT", folder)
    monkeypatch.delenv("BOSS_DATA_DIR", raising=False)
    monkeypatch.setenv("BOSS_CDP_URL", "https://example.invalid")
    monkeypatch.setenv("BOSS_SEEKER_CDP_URL", "https://example.invalid")
    return folder
