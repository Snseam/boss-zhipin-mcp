"""Authenticated, outbound HTTPS polling for one user-owned candidate file."""

import argparse
import base64
import errno
import hashlib
import http.client
import json
import os
import re
import secrets
import socket
import ssl
import sys
import time
from concurrent.futures import Future
from threading import Lock
from urllib.parse import urlsplit

from ..paths import data_dir
from .backend import (
    ConnectorOffline,
    DatabaseChanged,
    FileStore,
    WriteRejected,
    WriteUnconfirmed,
    cancellation,
    check_active,
    check_revision,
    connector_identity,
    revision,
)
from .candidates import decode_snapshot
from .factory import secret, store_id

MAX_FRAME = 16 * 1024 * 1024
ROUTE = "/storage/exchange"


def encode(data):
    if data is None:
        return None
    if len(data) > 12 * 1024 * 1024 - 1024:
        raise WriteRejected("候选人快照过大，请改用数据库后端。")
    return base64.b64encode(data).decode("ascii")


def decode(value):
    if value is None:
        return None
    data = base64.b64decode(value, validate=True)
    decode_snapshot(data)
    return data


class ConnectorStore:
    def __init__(self, identifier, digest):
        if not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(
                "请配置 BOSS_CONNECTOR_SHA256，仅使用独立连接器令牌的摘要。"
            )
        self.store_id = identifier
        self.identity = connector_identity(identifier)
        self.digest = digest
        self._lock = Lock()
        self.pending = None
        self.last_seen = None

    @property
    def online(self):
        return self.last_seen is not None and time.monotonic() - self.last_seen < 10

    def _dispatch(self, job):
        reply = Future()
        with self._lock:
            check_active()
            if not self.online:
                raise ConnectorOffline("存储连接器离线，请核对本机设备。")
            if self.pending is not None:
                raise WriteRejected("连接器正在处理其他请求，请稍后核对状态。")
            self.pending = job, reply, cancellation.get()
        try:
            return reply.result(timeout=15)
        except TimeoutError:
            return None
        finally:
            with self._lock:
                self.pending = None

    def _request(self, operation, **fields):
        key = secrets.token_hex(16)
        job = {
            "id": key,
            "op": operation,
            "store": self.store_id,
            "expires": time.time() + 15,
            **fields,
        }
        result = self._dispatch(job)
        if result is None and not job.get("sent"):
            raise WriteRejected("设备状态未知，请求未送达，请核对本机连接。")
        if result and result.get("status") == "conflict":
            raise DatabaseChanged("本机数据有变化，请重载后重试。")
        if not result or result.get("status") != "ok":
            if operation == "write":
                raise WriteUnconfirmed(
                    "连接器写入结果未知，请人工核对本机记录。", operation_id=key
                )
            raise OSError("本机存储读取失败，请核对本机数据和权限。")
        return key, result

    def read(self):
        _, result = self._request("read")
        try:
            return decode(result["data"])
        except (ValueError, KeyError, TypeError):
            raise OSError("本机返回内容异常，请重新核对连接。") from None

    def write(self, data, expected):
        key, result = self._request(
            "write", data=encode(data), expected=expected.hex() if expected else None
        )
        if result.get("revision") != revision(data).hex():
            raise WriteUnconfirmed(
                "写入回执不一致，请人工检查本机记录。", operation_id=key
            )

    def exchange(self, message):
        if not isinstance(message, dict) or message.get("store") != self.store_id:
            raise ValueError("Storage identity mismatch")
        with self._lock:
            self.last_seen = time.monotonic()
            if self.pending is None:
                return {}
            job, reply, cancelled = self.pending
            if reply.done():
                return {}
            if job.get("sent"):
                if job["id"] == message.get("id"):
                    reply.set_result(message)
                return {}
            if "id" in message:
                return {}
            return self._offer(job, reply, cancelled)

    @staticmethod
    def _offer(job, reply, cancelled):
        if (cancelled and cancelled.is_set()) or time.time() >= job["expires"]:
            reply.set_exception(WriteRejected("请求已取消或过期，未交付设备。"))
            return {}
        payload = dict(job)
        job["sent"] = True
        return payload

    async def handle(self, request):
        from starlette.responses import JSONResponse, Response

        keys = request.headers.getlist("x-boss-connector")
        if len(keys) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", keys[0]):
            return Response(status_code=401)
        digest = hashlib.sha256(keys[0].encode()).hexdigest()
        if not secrets.compare_digest(digest, self.digest):
            return Response(status_code=401)
        body = bytearray()
        async for chunk in request.stream():
            body.extend(chunk)
            if len(body) > MAX_FRAME:
                return Response(status_code=413)
        try:
            result = self.exchange(json.loads(body))
        except (ValueError, RecursionError):
            return Response(status_code=400)
        return JSONResponse(result, headers={"Cache-Control": "no-store"})


def _apply_write(store, current, job):
    expected = bytes.fromhex(job["expected"]) if job["expected"] is not None else None
    check_revision(current, expected)
    data = decode(job["data"])
    if data is None:
        raise ValueError("Missing payload")
    if current is not None:
        decode_snapshot(current)
    store.write(data, expected)
    if store.read() != data:
        raise OSError("Local storage did not confirm the write")
    return revision(data).hex()


def apply_job(store, identifier, job):
    key = job["id"]
    try:
        if (
            job["store"] != identifier
            or not time.time() < job["expires"] <= time.time() + 30
        ):
            raise ValueError("Unexpected or expired job")
        current = store.read()
        if job["op"] == "read":
            if current is not None:
                decode_snapshot(current)
            return {"id": key, "status": "ok", "data": encode(current)}
        if job["op"] != "write":
            raise ValueError("Unknown operation")
        return {
            "id": key,
            "status": "ok",
            "revision": _apply_write(store, current, job),
        }
    except DatabaseChanged:
        return {"id": key, "status": "conflict"}
    except (OSError, ValueError, TypeError, KeyError):
        return {"id": key, "status": "error"}


def poll(address, token, message, context):
    conn = http.client.HTTPSConnection(
        address.hostname, address.port, timeout=10, context=context
    )
    try:
        conn.request(
            "POST",
            ROUTE,
            json.dumps(message).encode(),
            {"Content-Type": "application/json", "X-Boss-Connector": token},
        )
        response = conn.getresponse()
        if response.status in (502, 503, 504):
            raise ConnectionError("Storage gateway temporarily unavailable.")
        if response.status != 200:
            raise ValueError("Check connector authorization and storage ID.")
        body = response.read(MAX_FRAME + 1)
        if len(body) > MAX_FRAME:
            raise ValueError("Storage frame too large.")
        return json.loads(body)
    finally:
        conn.close()


def connect(root, identifier):
    address = urlsplit(os.environ.get("BOSS_CONNECTOR_URL", ""))
    if (
        address.scheme != "https"
        or not address.hostname
        or address.username is not None
        or address.path not in ("", "/")
        or address.query
        or address.fragment
    ):
        raise ValueError("Set BOSS_CONNECTOR_URL to an HTTPS origin.")
    token = secret(os.environ, "BOSS_CONNECTOR_TOKEN")
    if not re.fullmatch(r"[A-Za-z0-9_-]{43,128}", token):
        raise ValueError("Invalid connector token")
    context = ssl.create_default_context(cafile=os.getenv("BOSS_CONNECTOR_CA_FILE"))
    _poll_loop(root, identifier, address, token, context)


def _transient(exc):
    if isinstance(exc, ssl.SSLError):
        return False
    if isinstance(exc, (ConnectionError, TimeoutError, http.client.HTTPException)):
        return True
    if isinstance(exc, socket.gaierror):
        return exc.errno == socket.EAI_AGAIN
    return exc.errno in {
        errno.ENETDOWN,
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
        errno.EADDRNOTAVAIL,
    }


def _poll_loop(root, identifier, address, token, context):
    store = FileStore(root / "candidates_db.json")
    reply = {}
    delay = 1
    while True:
        try:
            job = poll(address, token, {"store": identifier, **reply}, context)
        except (OSError, http.client.HTTPException) as exc:
            if not _transient(exc):
                raise
            reply = {}
            time.sleep(delay)
            delay = min(delay * 2, 30)
            continue
        delay = 1
        reply = {}
        if job:
            check_pair(root, identifier)
            reply = apply_job(store, identifier, job)
        else:
            time.sleep(1)


def check_pair(root, identifier):
    marker = root / ".boss-storage-id"
    path = root / "candidates_db.json"
    if (
        marker.is_symlink()
        or path.is_symlink()
        or marker.read_text(encoding="ascii") != identifier
    ):
        raise ValueError("Storage identity mismatch")
    if not path.exists() and (root / "seen_candidates.json").exists():
        raise ValueError("Migrate legacy data locally before pairing.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("pair", "connect"))
    args = parser.parse_args()
    try:
        root = data_dir()
        identifier = store_id(os.environ)
        marker = root / ".boss-storage-id"
        if args.action == "pair":
            root.mkdir(mode=0o700, exist_ok=True, parents=True)
            with marker.open("x", encoding="ascii") as output:
                output.write(identifier)
            return
        check_pair(root, identifier)
        connect(root, identifier)
    except (ValueError, OSError, KeyError, TypeError):
        sys.exit("连接器已停止，请检查 HTTPS 地址、配对目录、存储编号和独立令牌。")


if __name__ == "__main__":
    main()
