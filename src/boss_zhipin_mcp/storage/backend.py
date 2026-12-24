import hashlib
import os
import re
import secrets
from contextvars import ContextVar
from pathlib import Path
from typing import Protocol

cancellation = ContextVar("storage_cancellation", default=None)
_HEX32_RE = re.compile(r"[a-f0-9]{32}")


class WriteRejected(OSError):
    """The backend did not commit this operation."""


class ConnectorOffline(WriteRejected):
    pass


class WriteUnconfirmed(OSError):
    def __init__(self, message, *, operation_id=None):
        super().__init__(message)
        self.operation_id = operation_id or secrets.token_hex(16)


def check_active():
    event = cancellation.get()
    if event is not None and event.is_set():
        raise WriteRejected("操作已取消，未提交写入，请重新核对数据。")


def connector_identity(identifier):
    if not _HEX32_RE.fullmatch(identifier):
        raise ValueError("存储标识无效，请检查配对配置。")
    return f"connector:{identifier}".encode()


class DatabaseChanged(ValueError):
    pass


def revision(data):
    return None if data is None else hashlib.sha256(data).digest()


def check_revision(data, expected):
    if revision(data) != expected:
        raise DatabaseChanged("候选人库已发生变化，请重载服务并重新预览。")


class SnapshotStore(Protocol):
    identity: bytes

    def read(self) -> bytes | None: ...

    def write(self, data: bytes, expected: bytes | None) -> None: ...


def _stat_stamp(info):
    return (
        info.st_dev,
        info.st_ino,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


class FileStore:
    def __init__(self, path):
        self.path = Path(path).absolute()
        self.identity = os.fsencode(os.path.realpath(self.path))
        self.last_write_stamp = None

    def cursor_identity(self):
        if self.path.name != "candidates_db.json":
            return self.identity
        marker = self.path.with_name(".boss-storage-id")
        if marker.is_symlink():
            raise OSError("配对标识不能是符号链接，请核对本机数据目录。")
        try:
            return connector_identity(marker.read_text(encoding="ascii"))
        except FileNotFoundError:
            return self.identity
        except ValueError:
            raise OSError("配对标识损坏，请核对本机数据目录。") from None

    def read(self):
        try:
            return self.path.read_bytes()
        except FileNotFoundError:
            return None

    def stamp(self):
        try:
            return _stat_stamp(self.path.stat())
        except FileNotFoundError:
            return None

    def write(self, data, expected):
        self.last_write_stamp = None
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp = self.path.with_name(self.path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(fd, "wb") as stream:
                check_revision(self.read(), expected)
                stream.write(data)
                stream.flush()
                written = os.fstat(stream.fileno())
            os.replace(temp, self.path)
        except (OSError, DatabaseChanged):
            temp.unlink(missing_ok=True)
            raise
        try:
            after = self.stamp()
        except OSError:
            after = None
        if (
            after is not None
            and written.st_ino != 0
            and after[:4]
            == (written.st_dev, written.st_ino, written.st_size, written.st_mtime_ns)
        ):
            self.last_write_stamp = after
