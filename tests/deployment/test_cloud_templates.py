import asyncio
import hashlib
import json
import os
import re
import tomllib
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
import yaml
from starlette.responses import Response

from boss_zhipin_mcp.remote.access import READ_TOOLS
from boss_zhipin_mcp.server import RecruiterServer
from deploy.links import deployment_links
from tests.support import ROOT

FIXTURE = "fixture-only-" * 4
DOMAIN = "service.example.invalid"


def test_links_do_not_assume_an_official_repository_or_published_template():
    source = "https://git.example.invalid/team/fork"
    template = "https://objects.example.invalid/release/ros.yaml"
    assert set(deployment_links(repository=source)) == {"render"}
    links = deployment_links(
        repository=source, ros_template=template, railway_template="user-template"
    )
    assert parse_qs(urlsplit(links["render"]).query) == {"repo": [source]}
    assert parse_qs(urlsplit(links["aliyun"]).query) == {"templateURL": [template]}
    assert links["railway"].endswith("/deploy/user-template")


@pytest.mark.parametrize(
    "options",
    [
        {"repository": "https://user:password@example.invalid/repo"},
        {"ros_template": "https://example.invalid/ros.yaml?signature=fixture"},
        {"railway_template": "template?token=fixture"},
        {"region": "../invalid", "ros_template": "https://example.invalid/ros.yaml"},
    ],
)
def test_links_reject_credentials_and_query_injection(options):
    with pytest.raises(ValueError) as error:
        deployment_links(**{"repository": "https://example.invalid/repo", **options})
    assert "fixture" not in str(error.value) and "password" not in str(error.value)


def test_render_blueprint():
    blueprint = yaml.safe_load((ROOT / "render.yaml").read_text())
    (service,) = blueprint["services"]
    assert service["runtime"] == "docker" and service["type"] == "web"
    assert (ROOT / service["dockerfilePath"]).resolve() == ROOT / "Dockerfile"
    assert service["autoDeploy"] is False and service["numInstances"] == 1
    assert service["disk"]["mountPath"] == "/data" and service["disk"]["sizeGB"] >= 1
    assert service["healthCheckPath"] == "/healthz" and service["plan"] != "free"
    env = {item["key"]: item for item in service["envVars"]}
    assert env["BOSS_PLATFORM"]["value"] == "render"
    assert env["BOSS_CLIENTS_JSON"] == {"key": "BOSS_CLIENTS_JSON", "sync": False}


def test_railway_build_and_runtime():
    config = tomllib.loads((ROOT / "railway.toml").read_text())
    assert config["build"] == {"builder": "DOCKERFILE", "dockerfilePath": "Dockerfile"}
    deploy = config["deploy"]
    assert deploy["numReplicas"] == 1
    assert deploy["startCommand"] == "python -I /app/serve.py --platform railway"
    assert deploy["healthcheckPath"] == "/healthz"
    assert 0 < deploy["restartPolicyMaxRetries"] <= 3


@pytest.fixture
def ros():
    return yaml.safe_load((ROOT / "deploy/aliyun/ros.yaml").read_text())


def test_ros_limits_ingress_and_retains_encrypted_data(ros):
    resources = ros["Resources"]
    (ingress,) = resources["SecurityGroup"]["Properties"]["SecurityGroupIngress"]
    assert ingress == {
        "IpProtocol": "tcp",
        "PortRange": "22/22",
        "SourceCidrIp": {"Ref": "OperatorCidr"},
    }
    pattern = ros["Parameters"]["OperatorCidr"]["AllowedPattern"]
    assert re.fullmatch(pattern, "192.0.2.1/32") and not re.fullmatch(
        pattern, "0.0.0.0/0"
    )
    assert resources["DataDisk"]["DeletionPolicy"] == "Retain"
    assert resources["DataDisk"]["Properties"]["Encrypted"] is True
    assert resources["Attachment"]["Properties"] == {
        "DiskId": {"Ref": "DataDisk"},
        "InstanceId": {"Ref": "Instance"},
        "DeleteWithInstance": False,
    }
    assert ros["Parameters"]["ClientDigest"]["NoEcho"] is True
    assert "ClientDigest" not in str(ros["Outputs"])


def test_ros_pins_source_and_uses_the_shared_compose_stack(ros):
    params = ros["Parameters"]
    source = params["SourceRepository"]["AllowedPattern"]
    assert re.fullmatch(source, "https://git.example.invalid/team/fork.git")
    for url in (
        "http://example.invalid/repo",
        "https://user:password@example.invalid/repo",
        "https://example.invalid/a';exit",
    ):
        assert not re.fullmatch(source, url)
    assert not re.fullmatch(params["SourceCommit"]["AllowedPattern"], "main")
    user_data = ros["Resources"]["Instance"]["Properties"]["UserData"]["Fn::Base64"][
        "Fn::Sub"
    ]
    assert user_data.index("git rev-parse FETCH_HEAD") < user_data.index(
        "git checkout --detach"
    )
    assert "bash deploy/vm/bootstrap.sh '${DataDisk.DiskId}'" in user_data
    bootstrap = (ROOT / "deploy/vm/bootstrap.sh").read_text()
    assert bootstrap.index("wipefs --no-act") < bootstrap.index("mkfs.ext4")
    assert "ConditionPathIsMountPoint=/srv/boss-data" in bootstrap
    assert "BOSS_BIND_IP=127.0.0.1" in bootstrap
    for name in ("compose.yaml", "compose.remote.yaml", "compose.browser.yaml"):
        assert (ROOT / name).is_file() and f"-f {name}" in bootstrap


@pytest.fixture
def entry(monkeypatch):
    if os.name != "posix":
        pytest.skip("Linux container entry point")
    from deploy.docker import serve

    policy = [
        {
            "client_id": "fixture",
            "sha256": hashlib.sha256(FIXTURE.encode()).hexdigest(),
            "scopes": ["read"],
            "expires_at": 4000000000,
        }
    ]
    monkeypatch.setenv("BOSS_CLIENTS_JSON", json.dumps(policy))
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", DOMAIN)
    monkeypatch.setenv("RENDER_EXTERNAL_HOSTNAME", DOMAIN)
    monkeypatch.setenv("RAILWAY_VOLUME_MOUNT_PATH", "/data")
    monkeypatch.setenv("PORT", "18090")
    return serve


@pytest.mark.parametrize("provider", ["railway", "render"])
def test_hosted_entrypoint_does_not_start_anonymous_local_service(
    entry, monkeypatch, provider
):
    monkeypatch.delenv("BOSS_REMOTE_HOST", raising=False)
    monkeypatch.delenv("BOSS_PLATFORM", raising=False)
    monkeypatch.delenv("RAILWAY_SERVICE_ID", raising=False)
    monkeypatch.setenv(f"{provider.upper()}_SERVICE_ID", "fixture")
    monkeypatch.setattr(entry.sys, "argv", ["serve.py"])
    launch = Mock()
    monkeypatch.setattr(entry, "launch", launch)
    entry.main()
    assert launch.call_args.args[1] == entry.Hosted(provider, DOMAIN, 18090)


@pytest.mark.parametrize("name", ["render", "railway"])
def test_managed_edge_uses_bearer_and_explicit_host(entry, tmp_path, name):
    config = entry.hosted_config(name)
    assert config.port == 18090
    verifier, hosts, options = entry.transport_settings(None, config)
    assert options == {"access_log": False, "proxy_headers": False}
    server = RecruiterServer(tmp_path, remote_auth=verifier)

    @server.mcp.custom_route("/healthz", methods=["GET"])
    async def health(_request):
        return Response(status_code=204)

    app = server.mcp.http_app(
        stateless_http=True,
        json_response=True,
        host_origin_protection=True,
        allowed_hosts=hosts,
        allowed_origins=[],
    )
    payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}
    auth = {"authorization": f"Bearer {FIXTURE}"}
    edge = {"x-forwarded-proto": "https"}

    async def run():
        async with (
            app.router.lifespan_context(app),
            httpx2.AsyncClient(
                base_url=f"http://{DOMAIN}",
                transport=httpx2.ASGITransport(app=app),
                trust_env=False,
                headers={
                    "accept": "application/json, text/event-stream",
                    "mcp-protocol-version": "2025-11-25",
                },
            ) as client,
        ):
            check_host = "healthcheck.railway.app" if name == "railway" else DOMAIN
            assert (
                await client.get("/healthz", headers={"host": check_host})
            ).status_code == 204
            assert (
                await client.post("/mcp", json=payload, headers=edge)
            ).status_code == 401
            for invalid in (
                {},
                {"x-forwarded-proto": "http"},
                {"x-forwarded-proto": "https,http"},
                {**edge, "host": "localhost"},
                {**edge, "origin": "https://example.invalid"},
            ):
                response = await client.post(
                    "/mcp", json=payload, headers={**auth, **invalid}
                )
                assert response.status_code == 403
            response = await client.post("/mcp", json=payload, headers={**auth, **edge})
            assert {t["name"] for t in response.json()["result"]["tools"]} == READ_TOOLS

    asyncio.run(run())


@pytest.mark.parametrize(
    "key,value",
    [
        ("RAILWAY_VOLUME_MOUNT_PATH", "/tmp"),
        ("RAILWAY_PUBLIC_DOMAIN", ""),
        ("RAILWAY_PUBLIC_DOMAIN", "*.invalid"),
        ("PORT", "0"),
        ("PORT", "65536"),
        ("PORT", "not-a-port"),
    ],
)
def test_invalid_platform_settings(entry, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError):
        entry.hosted_config("railway")


@pytest.mark.parametrize(
    "policy", ["", "[]", "not-a-secret", '[{"token":"sensitive"}]']
)
def test_never_fall_back_to_anonymous_mcp(entry, monkeypatch, policy):
    monkeypatch.setenv("BOSS_CLIENTS_JSON", policy)
    with pytest.raises(ValueError) as exc:
        entry.transport_settings(None, entry.hosted_config("render"))
    assert "sensitive" not in str(exc.value)


def test_direct_tls_rejects_forwarded_scheme(entry, tmp_path):
    from unittest.mock import AsyncMock

    from boss_zhipin_mcp.remote.auth import SecureTransport

    handler, send = AsyncMock(), AsyncMock()
    scope = {
        "type": "http",
        "scheme": "http",
        "headers": [(b"x-forwarded-proto", b"https")],
    }
    asyncio.run(SecureTransport(handler)(scope, AsyncMock(), send))
    assert send.await_args_list[0].args[0]["status"] == 403
    handler.assert_not_called()
    with pytest.raises(ValueError, match="combine"):
        entry.transport_settings("example.invalid", entry.hosted_config("render"))


@pytest.mark.parametrize("nonempty", [True, False])
def test_volume_init_does_not_touch_existing_data_or_keep_root(
    entry, monkeypatch, nonempty
):
    ops = Mock(environ={})
    ops.geteuid.return_value = 0
    data = Mock()
    data.iterdir.return_value = [Mock()] if nonempty else []
    monkeypatch.setattr(entry, "DATA", data)
    monkeypatch.setattr(entry, "os", ops)
    entry.drop_volume_privileges()
    assert ops.chown.call_count == data.chmod.call_count == int(not nonempty)
    ops.setgroups.assert_called_once_with([])
    ops.setgid.assert_called_once_with(10001)
    ops.setuid.assert_called_once_with(10001)
