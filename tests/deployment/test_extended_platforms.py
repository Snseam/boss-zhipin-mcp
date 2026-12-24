import json
import os
from unittest.mock import Mock

import pytest
import yaml

from tests.support import ROOT


def test_tencent_template_pins_source_and_retains_disk():
    document = json.loads((ROOT / "deploy/tencent/main.tf.json").read_text())
    resources = document["resource"]
    disk = resources["tencentcloud_cbs_storage"]["data"]
    assert disk["encrypt"] and disk["lifecycle"]["prevent_destroy"]
    rule = resources["tencentcloud_security_group_rule"]["admin"]
    assert rule["port_range"] == "22" and rule["cidr_ip"] == "${var.operator_cidr}"
    variables = document["variable"]
    assert "/32" in variables["operator_cidr"]["validation"]["condition"]
    assert (
        variables["client_digest"]["sensitive"] and not variables["browser"]["default"]
    )
    assert "client_digest" not in str(document["output"])
    init = (ROOT / "deploy/tencent/init.sh.tftpl").read_text()
    assert init.index("git rev-parse FETCH_HEAD") < init.index("deploy/vm/bootstrap.sh")
    assert "(d|disk)-" in (ROOT / "deploy/vm/bootstrap.sh").read_text()


def test_sealos_no_public_service_or_shared_disk():
    template, stateful, service, ingress = yaml.safe_load_all(
        (ROOT / "deploy/sealos/template.yaml").read_text()
    )
    assert template["spec"]["inputs"]["image"]["required"]
    spec = stateful["spec"]
    assert spec["replicas"] == 1
    pod = spec["template"]["spec"]
    assert (
        pod["securityContext"]["runAsNonRoot"]
        and not pod["automountServiceAccountToken"]
    )
    (container,) = pod["containers"]
    assert container["image"] == "${{ inputs.image }}"
    assert container["volumeMounts"][0]["mountPath"] == "/data"
    env = {v["name"]: v for v in container["env"]}
    assert env["BOSS_PLATFORM"]["value"] == "sealos"
    assert "secretKeyRef" in env["BOSS_CLIENTS_JSON"]["valueFrom"]
    assert service["spec"]["type"] == "ClusterIP"
    assert ingress["spec"]["tls"][0]["hosts"] == [env["BOSS_PUBLIC_HOST"]["value"]]


def test_zeabur_no_project_hosted_image_or_credentials():
    template = yaml.safe_load((ROOT / "deploy/zeabur/template.yaml").read_text())
    (service,) = template["spec"]["services"]
    spec = service["spec"]
    assert spec["source"]["image"] == "${SOURCE_IMAGE}"
    assert spec["volumes"][0]["dir"] == "/data"
    assert spec["env"]["BOSS_CLIENTS_JSON"]["default"] == "${CLIENT_GRANTS}"
    assert spec["env"]["BOSS_PLATFORM"]["default"] == "zeabur"
    assert spec["ports"][0]["port"] == 8090


@pytest.mark.skipif(os.name != "posix", reason="Linux deployment entry point")
@pytest.mark.parametrize("provider", ["zeabur", "sealos", "railway"])
@pytest.mark.parametrize("backend", ["postgres", "supabase", "connector"])
def test_external_storage_can_run_without_disk_except_for_browser(
    monkeypatch, provider, backend
):
    from deploy.docker import serve

    monkeypatch.setenv("BOSS_DATA_DIR", "/data")
    monkeypatch.setenv("BOSS_STORAGE_BACKEND", backend)
    monkeypatch.setenv("BOSS_PUBLIC_HOST", "fixture.invalid")
    monkeypatch.setenv("RAILWAY_PUBLIC_DOMAIN", "fixture.invalid")
    monkeypatch.delenv("RAILWAY_VOLUME_MOUNT_PATH", raising=False)
    monkeypatch.setenv("PORT", "8090")
    assert serve.hosted_config(provider).domain == "fixture.invalid"
    monkeypatch.setattr(
        serve, "require_mount", Mock(side_effect=ValueError("missing disk"))
    )
    monkeypatch.setattr(serve, "drop_volume_privileges", Mock())
    monkeypatch.setattr(serve.os, "geteuid", lambda: 10001)
    from unittest.mock import MagicMock

    monkeypatch.setattr(serve, "NamedTemporaryFile", MagicMock())
    serve.check_volume(hosted=True)
    with pytest.raises(ValueError, match="missing disk"):
        serve.check_volume(hosted=True, cloud_browser=True)
    monkeypatch.setenv("BOSS_STORAGE_BACKEND", "file")
    with pytest.raises(ValueError, match="missing disk"):
        serve.check_volume(hosted=True)
