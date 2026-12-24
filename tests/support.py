import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path
from unittest.mock import AsyncMock

from boss_zhipin_mcp.storage.candidates import CandidateDB

ROOT = Path(__file__).resolve().parents[1]


def call(tool, **kwargs):
    return asyncio.run(getattr(tool, "fn", tool)(**kwargs))


def reopen(app):
    return CandidateDB(str(app.runtime.root / "candidates_db.json"))


def mock_page():
    page = AsyncMock()
    page.url = "https://www.zhipin.com/"
    page.evaluate.return_value = None
    return page


def candidate_dialog(eid):
    dialog = AsyncMock()
    dialog.evaluate.return_value = {"expectId": eid, "geekId": "mock", "jid": "job"}
    return dialog


def run_diagnostic(folder, flags="-IB"):

    env = {
        **os.environ,
        "BOSS_DATA_DIR": str(folder),
        "BOSS_CDP_URL": "http://remote.invalid:9222",
    }
    run = subprocess.run(
        [sys.executable, flags, "-X", "utf8", str(ROOT / "server.py"), "--check"],
        cwd=folder,
        env=env,
        encoding="utf-8",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert not run.stdout
    report = json.loads(run.stderr)
    assert report["checks"]["cdp"]["status"] == "skipped"
    return run.returncode, report


def script(project, name, *args, code=0):
    result = subprocess.run(
        [sys.executable, "-IB", "-X", "utf8", str(project / name), *args],
        cwd=project.parent,
        # Windows 直接继承进程环境时，空字符串可能变成未设置。
        env=os.environ.copy(),
        check=False,
        capture_output=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == code, result.stderr
    return result
