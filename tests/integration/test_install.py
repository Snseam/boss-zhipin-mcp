import json
import sys
import tomllib
from pathlib import Path

import pytest

import install
from tests.support import script


@pytest.mark.parametrize("client", install.CLIENTS)
@pytest.mark.parametrize("demo", [True, False])
def test_client_snippet(project, client, demo):
    name = "boss-recruiter-demo" if demo else "boss-recruiter"
    python = install.python_path(project / ".venv")
    text = install.configuration(client, python, demo)
    if client == "codex":
        entry = tomllib.loads(text)["mcp_servers"][name]
    else:
        root = "servers" if client == "vscode-local" else "mcpServers"
        entry = json.loads(text)[root][name]
    assert entry["command"] == str(python)
    assert entry["env"]["NO_PROXY"] == "localhost,127.0.0.1"
    args = (
        [str(project / "demo.py"), "--stdio"] if demo else [str(project / "server.py")]
    )
    assert entry["args"] == args
    if client == "workbuddy":
        assert entry["timeout"] == 300000
    if client.startswith("vscode"):
        assert entry["type"] == "stdio"


def test_incomplete_venv_not_overwritten(project):
    env = project / ".venv"
    env.mkdir()
    marker = env / "keep"
    marker.write_text("keep")
    result = script(project, "install.py", "--demo", code=1)
    assert "虚拟环境" in result.stderr and not result.stdout
    assert list(env.iterdir()) == [marker]


def test_install_no_uv(project, monkeypatch):
    monkeypatch.setattr(install.shutil, "which", lambda _: None)
    calls = []
    original = install.run

    def fake_pip(cmd, **kwargs):
        calls.append(cmd)
        if "pip" not in cmd:
            return original(cmd, **kwargs)
        return None

    monkeypatch.setattr(install, "run", fake_pip)
    python = install.prepare()
    assert python.is_file()
    assert "venv" in calls[0]
    assert calls[-1][:5] == [str(python), "-I", "-m", "pip", "install"]


def test_installer_checks_before_emitting(project, monkeypatch, capsys):
    monkeypatch.setattr(install, "prepare", lambda **kwargs: Path(sys.executable))
    monkeypatch.setattr(sys, "argv", ["install.py", "--client", "codex"])
    settings = project / ".mcp.json"
    settings.write_bytes(b"existing")
    assert install.main() == 0
    output = capsys.readouterr()
    assert "boss-recruiter" in tomllib.loads(output.out)["mcp_servers"]
    (project / "candidates_db.json").write_text("[broken")
    assert install.main() == 1
    assert not capsys.readouterr().out
    assert settings.read_bytes() == b"existing"
