import json
import os

from boss_zhipin_mcp.storage.candidates import CandidateDB
from tests.support import script


def test_checkpoint_isolated_and_conditional(project):
    db = CandidateDB(str(project / "candidates_db.json"))
    start = db.cursor()
    cmd = "checkpoint.py"
    folder = project / ".boss-checkpoints"
    for name in ("claude-code", "codex"):
        assert json.loads(script(project, cmd, name).stdout) == {"cursor": None}
        script(project, cmd, name, "--save", start)
    db.bulk_add([{"expectId": "private-id", "name": "private"}])
    end = db.cursor()
    script(project, cmd, "codex", "--save", end, "--previous", start)
    script(project, cmd, "codex", "--save", end, "--previous", start, code=1)
    script(project, cmd, "codex", "--save", start, "--previous", end, code=1)
    assert json.loads(script(project, cmd, "codex").stdout)["cursor"] == end
    assert (folder / "codex").read_text() == end
    assert (folder / "claude-code").read_text() == start
    if os.name != "nt":
        assert not (folder / "codex").stat().st_mode & 0o077
    condition = {"status": "new", "expect_ids": None, "before_date": None}
    preview = db.cleanup(**condition, confirmation_token=None)
    db.cleanup(**condition, confirmation_token=preview["confirmation_token"])
    script(project, cmd, "codex", "--save", end, "--previous", end, code=1)
    script(project, cmd, "codex", "--save", db.cursor(), "--previous", end)
    assert (folder / "codex").read_text() == db.cursor()


def test_checkpoint_rejects_bad_input_and_lock(project):
    db = CandidateDB(str(project / "candidates_db.json"))
    for value in ("not-a-cursor", "f" * 32 + ":0", db.cursor()[:-1] + "9"):
        script(project, "checkpoint.py", "codex", "--save", value, code=1)
    folder = project / ".boss-checkpoints"
    assert not list(folder.iterdir())
    lock = folder / "codex.tmp"
    lock.write_text("other process")
    script(project, "checkpoint.py", "codex", "--save", db.cursor(), code=1)
    assert lock.read_text() == "other process"
    damaged = folder / "claude-code"
    damaged.write_bytes(b"\xffprivate")
    result = script(project, "checkpoint.py", "claude-code", code=1)
    assert not result.stdout and "private" not in result.stderr


def test_rc_checkpoint_can_resync_after_restore(project):
    path = project / "candidates_db.json"
    db = CandidateDB(str(path))
    db.bulk_add([{"expectId": "a"}])
    backup = path.read_bytes()
    before = db.cursor()
    db.bulk_add([{"expectId": "b"}])
    later = db.cursor()
    script(project, "checkpoint.py", "codex", "--save", later)
    script(
        project, "checkpoint.py", "codex", "--save", before, "--previous", later, code=1
    )
    path.write_bytes(backup)
    script(
        project,
        "checkpoint.py",
        "codex",
        "--save",
        before,
        "--previous",
        before,
        code=1,
    )
    script(project, "checkpoint.py", "codex", "--save", before, "--previous", later)
    assert (
        json.loads(script(project, "checkpoint.py", "codex").stdout)["cursor"] == before
    )
