import asyncio
import os
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from boss_zhipin_mcp.browser import cloud, search
from boss_zhipin_mcp.runtime import Runtime
from tests.support import ROOT


class ComposeLoader(yaml.SafeLoader):
    pass


ComposeLoader.add_constructor("!override", ComposeLoader.construct_sequence)


def service(filename):
    return yaml.load(
        (ROOT / filename).read_text(encoding="utf-8"), Loader=ComposeLoader
    )["services"]["mcp"]


@pytest.mark.parametrize(
    "overlays", [(), ("browser",), ("remote",), ("remote", "browser")]
)
def test_all_compose_modes_share_storage_selection(overlays):
    base = service("compose.yaml")
    build = base["build"]
    env = base["environment"]
    for name in overlays:
        overlay = service(f"compose.{name}.yaml")
        assert "args" not in overlay.get("build", {})
        build.update(overlay.get("build", {}))
        env.update(overlay.get("environment", {}))
    assert build["args"] == {"BOSS_STORAGE_BACKEND": "${BOSS_STORAGE_BACKEND-file}"}
    assert env["BOSS_STORAGE_BACKEND"] == build["args"]["BOSS_STORAGE_BACKEND"]
    assert "BOSS_STORE_ID" in env and "BOSS_DATABASE_CA_FILE" in env
    assert "BOSS_DATABASE_URL" not in env
    directory = "/run/boss-access" if "remote" in overlays else "/data"
    assert f"{directory}/postgres.url" in env["BOSS_DATABASE_URL_FILE"]
    assert build["target"] == ("cloud-browser" if "browser" in overlays else "local")
    assert (
        base["cap_drop"] == ["ALL"] and "no-new-privileges:true" in base["security_opt"]
    )


def test_browser_stage_checks_decoder_and_preserves_sandbox():
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    browser = dockerfile.split("FROM base AS cloud-browser")[1].split(
        "FROM base AS local"
    )[0]
    assert "libzbar0" in browser and "from pyzbar.pyzbar import decode" in browser
    assert "USER recruiter" in browser and "--no-sandbox" not in browser
    config = service("compose.browser.yaml")
    assert not config.get("privileged") and "cap_add" not in config


@pytest.mark.skipif(os.name != "posix", reason="Linux deployment entry point")
def test_browser_preflight_is_required_only_for_browser_mode(tmp_path, monkeypatch):
    from deploy.docker import serve

    checks = {"database": {"status": "ok"}, "qr_decoder": {"status": "warning"}}
    monkeypatch.setattr(serve, "DATA", tmp_path)
    monkeypatch.setattr(
        "boss_zhipin_mcp.diagnostics.startup_check", lambda: {"checks": checks}
    )
    probe = AsyncMock()
    monkeypatch.setattr(cloud, "verify_cloud_runtime", probe)
    serve.prepare_storage()
    with pytest.raises(ValueError, match="libzbar0"):
        serve.prepare_storage(cloud_browser=True)
    probe.assert_not_awaited()
    checks["qr_decoder"]["status"] = "ok"
    serve.prepare_storage(cloud_browser=True)
    probe.assert_awaited_once()


def test_cloud_search_quota_survives_runtime_recreation(tmp_path, monkeypatch):
    monkeypatch.setenv("BOSS_STORAGE_BACKEND", "file")
    monkeypatch.setattr(search.config_mod, "MAX_SEARCHES_PER_DAY", 1)
    monkeypatch.setattr(
        search, "SEARCH_THROTTLE_FILE", str(tmp_path / "ephemeral.json")
    )

    def actions(hosted):
        runtime = Runtime(tmp_path, cloud_only=hosted)
        runtime.get_browser = AsyncMock(return_value=Mock())
        return asyncio.run(runtime.get_actions()).search

    first = actions(True)
    first._record_search_timestamp()
    assert (tmp_path / "cloud-session/search_throttle.json").is_file()
    second = actions(True)
    assert second._check_daily_search_limit()["error"] == "rate_limit"
    assert second._last_search_ts == first._last_search_ts
    assert actions(False)._check_daily_search_limit() is None
