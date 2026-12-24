"""Read-only by default. Remote clients require explicit HTTPS configuration."""

import argparse
import asyncio
import fcntl
import http.client
import os
import re
import socket
import ssl
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile

DATA = Path("/data")
PORT = 8090
ACCESS = Path("/run/boss-access")


@dataclass(frozen=True)
class Hosted:
    provider: str
    domain: str
    port: int


def hosted_config(provider):
    if provider == "railway":
        domain = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
        if requires_disk() and os.getenv("RAILWAY_VOLUME_MOUNT_PATH") != str(DATA):
            raise ValueError("Attach a Railway volume at /data before deployment.")
    elif provider == "render":
        domain = os.getenv("RENDER_EXTERNAL_HOSTNAME", "")
    elif provider in ("sealos", "zeabur"):
        domain = os.getenv("BOSS_PUBLIC_HOST", "")
    else:
        raise ValueError(
            "Choose railway, render, sealos or zeabur for the managed HTTPS edge."
        )
    validate_host(domain)
    port = os.getenv("PORT", str(PORT))
    if not re.fullmatch(r"[0-9]{1,5}", port) or not 1024 <= int(port) <= 65535:
        raise ValueError("Set the platform PORT to an integer from 1024 to 65535.")
    return Hosted(provider, domain, int(port))


def drop_volume_privileges():
    if os.geteuid() != 0:
        return
    if all(item.name == "lost+found" for item in DATA.iterdir()):
        os.chown(DATA, 10001, 10001)
        DATA.chmod(0o700)
    os.setgroups([])
    os.setgid(10001)
    os.setuid(10001)
    os.environ["HOME"] = "/home/recruiter"


def requires_disk():
    from boss_zhipin_mcp.storage.factory import backend_name

    return backend_name() == "file"


def check_volume(*, hosted=False, cloud_browser=False):
    if os.environ.get("BOSS_DATA_DIR") != str(DATA):
        raise ValueError("Mount the data volume at /data and set BOSS_DATA_DIR=/data.")
    if requires_disk() or cloud_browser:
        require_mount()
    if hosted:
        drop_volume_privileges()
    if os.geteuid() == 0:
        raise ValueError("Refusing to run MCP as root. Restore the default image user.")
    try:
        with NamedTemporaryFile(dir=DATA) as probe:
            probe.write(b"ok")
            probe.flush()
    except OSError as exc:
        raise ValueError(
            "Cannot write /data. Grant UID 10001 access to the volume."
        ) from exc


def require_mount():
    for line in Path("/proc/self/mounts").read_text().splitlines():
        _, target, filesystem, *_ = line.split()
        if target == str(DATA) and filesystem not in {"tmpfs", "ramfs"}:
            return
    raise ValueError("Missing persistent mount at /data. Use docker compose up.")


def prepare_storage(*, cloud_browser=False):
    from boss_zhipin_mcp.diagnostics import startup_check

    if requires_disk() and (DATA / "candidates_db.json.tmp").exists():
        raise ValueError(
            "Pending database write in /data. Check the writer and backups before restarting."
        )
    checks = startup_check()["checks"]
    for name, check in checks.items():
        if check["status"] == "error":
            raise ValueError(f"{name}: {check['message']}")
    if checks["database"]["status"] != "ok":
        raise ValueError(
            "Database not ready. Back up and migrate legacy files locally before mounting /data."
        )
    if cloud_browser:
        from boss_zhipin_mcp.browser.cloud import verify_cloud_runtime

        if checks["qr_decoder"]["status"] != "ok":
            raise ValueError(
                "QR decoder unavailable. Rebuild the cloud-browser image with libzbar0."
            )
        asyncio.run(verify_cloud_runtime())


def validate_host(hostname):
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if len(hostname) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*", hostname):
        raise ValueError(
            "Configure a public hostname without scheme, wildcard or port."
        )


def tls_options(hostname):
    validate_host(hostname)
    cert, key = ACCESS / "cert.pem", ACCESS / "key.pem"
    if not cert.is_file() or not key.is_file():
        raise ValueError(
            "Mount cert.pem and key.pem under /run/boss-access to enable HTTPS."
        )
    return {"ssl_certfile": str(cert), "ssl_keyfile": str(key)}


def transport_settings(remote_host, hosted):
    from boss_zhipin_mcp.remote.auth import ClientVerifier

    options = {"access_log": False, "proxy_headers": False}
    if hosted:
        if remote_host is not None:
            raise ValueError("Do not combine provider TLS with BOSS_REMOTE_HOST.")
        verifier = ClientVerifier(
            None, edge_host=hosted.domain, policy=os.getenv("BOSS_CLIENTS_JSON")
        )
        hosts = [hosted.domain]
        if hosted.provider == "railway":
            hosts.append("healthcheck.railway.app")
        return verifier, hosts, options
    if remote_host is not None:
        options.update(tls_options(remote_host))
        return ClientVerifier(ACCESS / "clients.json"), [remote_host], options
    return None, None, options


async def serve(host, *, cloud_browser, remote_host=None, hosted=None):
    from starlette.responses import Response

    from boss_zhipin_mcp.remote.access import READ_TOOLS
    from boss_zhipin_mcp.server import RecruiterServer
    from boss_zhipin_mcp.storage.connector import ConnectorStore

    verifier, allowed_hosts, options = transport_settings(remote_host, hosted)
    server = RecruiterServer(DATA, remote_auth=verifier, cloud_browser=cloud_browser)
    if verifier is None:
        server.mcp.enable(names=READ_TOOLS, only=True)

    @server.mcp.custom_route("/healthz", methods=["GET"])
    async def health(_request):
        db = server.runtime.db
        if isinstance(db.store, ConnectorStore):
            # The platform must route the first connector poll before storage can be online.
            return Response(status_code=204)
        try:
            await db.run(db.refresh)
        except (OSError, ValueError):
            return Response(status_code=503)
        return Response(status_code=204)

    async with AsyncExitStack() as stack:
        if cloud_browser:
            from boss_zhipin_mcp.browser.console import login_console

            await stack.enter_async_context(login_console(server.runtime))
        if verifier is not None:
            from boss_zhipin_mcp.operator_socket import private_listener
            from boss_zhipin_mcp.remote.approval import SOCKET

            SOCKET.parent.mkdir(mode=0o700, exist_ok=True)
            await stack.enter_async_context(
                private_listener(SOCKET, server.access.approvals.operator)
            )
        await server.mcp.run_async(
            transport="streamable-http",
            host=host,
            port=hosted.port if hosted else PORT,
            show_banner=False,
            host_origin_protection=True,
            allowed_origins=[],
            allowed_hosts=allowed_hosts,
            stateless_http=verifier is not None,
            uvicorn_config=options,
        )


def healthcheck(remote_host, port=PORT):
    connection = http.client.HTTPConnection(remote_host or "127.0.0.1", port, timeout=3)
    try:
        if remote_host is not None:
            context = ssl.create_default_context(cafile=str(ACCESS / "cert.pem"))
            context.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
            with socket.create_connection(("127.0.0.1", port), timeout=3) as raw:
                connection.sock = context.wrap_socket(raw, server_hostname=remote_host)
        connection.request("GET", "/healthz")
        return int(connection.getresponse().status != 204)
    except (OSError, http.client.HTTPException):
        return 1
    finally:
        connection.close()


def launch(args, hosted, remote_host):
    os.umask(0o077)
    check_volume(hosted=hosted is not None, cloud_browser=args.cloud_browser)
    directory = os.open(DATA, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        prepare_storage(cloud_browser=args.cloud_browser)
        host = "0.0.0.0" if args.compose or hosted else "127.0.0.1"
        asyncio.run(
            serve(
                host,
                cloud_browser=args.cloud_browser,
                remote_host=remote_host,
                hosted=hosted,
            )
        )
    finally:
        os.close(directory)


def default_platform():
    if "BOSS_PLATFORM" in os.environ:
        return os.environ["BOSS_PLATFORM"]
    if os.getenv("RAILWAY_SERVICE_ID"):
        return "railway"
    if os.getenv("RENDER_SERVICE_ID"):
        return "render"
    return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--healthcheck", action="store_true")
    parser.add_argument("--compose", action="store_true")
    parser.add_argument("--cloud-browser", action="store_true")
    parser.add_argument("--remote", action="store_true")
    parser.add_argument("--platform", default=default_platform())
    args = parser.parse_args()
    remote_host = os.environ.get("BOSS_REMOTE_HOST")
    if args.platform is not None and (
        args.remote or args.compose or args.cloud_browser
    ):
        parser.error(
            "Use the managed platform entry point without Compose or browser flags."
        )
    try:
        hosted = hosted_config(args.platform) if args.platform is not None else None
        if args.healthcheck:
            return healthcheck(remote_host, hosted.port if hosted else PORT)
        if args.remote != (remote_host is not None):
            parser.error(
                "Use --remote and BOSS_REMOTE_HOST together, or remove both for local mode."
            )
        launch(args, hosted, remote_host)
    except BlockingIOError:
        sys.exit("Data volume is busy. Run only one MCP container per volume.")
    except ValueError as exc:
        sys.exit(str(exc))
    except OSError:
        sys.exit("Cannot start MCP. Check /data permissions and the service port.")


if __name__ == "__main__":
    sys.exit(main())
