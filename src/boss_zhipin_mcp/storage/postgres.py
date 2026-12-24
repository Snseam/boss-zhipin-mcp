"""One isolated, revision-checked snapshot per provisioned PostgreSQL store."""

import json
import os
import re
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .backend import (
    DatabaseChanged,
    WriteRejected,
    WriteUnconfirmed,
    check_active,
    check_revision,
)

SCHEMA = (
    "CREATE SCHEMA IF NOT EXISTS boss_private",
    "CREATE TABLE IF NOT EXISTS boss_private.snapshots "
    "(store_id text PRIMARY KEY, payload bytea)",
    "REVOKE ALL ON boss_private.snapshots FROM PUBLIC",
    "ALTER TABLE boss_private.snapshots ENABLE ROW LEVEL SECURITY",
)
SELECT = "SELECT payload FROM boss_private.snapshots WHERE store_id = %s"
_PCT_RE = re.compile(r"%(?![a-fA-F0-9]{2})")
_HOST_RE = re.compile(r"[a-z0-9.:-]+")


def _field(value):
    if not value or _PCT_RE.search(value):
        raise ValueError
    decoded = unquote(value, errors="strict")
    if not decoded.isprintable():
        raise ValueError
    return decoded


def validate_url(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme not in ("postgres", "postgresql") or parsed.fragment:
            raise ValueError
        if parsed.query not in ("", "sslmode=require", "sslmode=verify-full"):
            raise ValueError
        if not _HOST_RE.fullmatch(parsed.hostname or "") or parsed.port == 0:
            raise ValueError
        return {
            "host": parsed.hostname,
            "port": parsed.port or 5432,
            "user": _field(parsed.username),
            "dbname": _field(parsed.path.removeprefix("/")),
            "password": _field(parsed.password) if parsed.password else None,
        }
    except ValueError:
        raise ValueError(
            "请明确指定单个 PostgreSQL 主机、用户和库名；仅允许 sslmode=require 或 verify-full 参数。"
        ) from None


class PostgresStore:
    def __init__(self, url, store_id, *, ca_file=None):
        address = validate_url(url)
        if ca_file is not None and not Path(ca_file).is_absolute():
            raise ValueError("请将 BOSS_DATABASE_CA_FILE 设为可信证书的绝对路径。")
        self._params = address
        self._ca = ca_file or "system"
        self.store_id = store_id
        target = {key: value for key, value in address.items() if key != "password"}
        self.identity = json.dumps(
            ["postgres", target, store_id], sort_keys=True
        ).encode()

    @contextmanager
    def transaction(self, *, writing=False):
        if os.getenv("PGHOSTADDR") or os.getenv("PGSERVICE"):
            raise WriteRejected(
                "请移除 PGHOSTADDR 和 PGSERVICE，避免覆盖已核对的数据库目标。"
            )
        try:
            import psycopg
        except ImportError:
            raise WriteRejected(
                "缺少 PostgreSQL 驱动，请安装 deploy/postgres/requirements.txt。"
            ) from None
        committing = False
        try:
            with psycopg.connect(
                **self._params,
                sslmode="verify-full",
                sslrootcert=self._ca,
                prepare_threshold=None,
                connect_timeout=8,
            ) as connection:
                connection.execute("SET LOCAL statement_timeout = '10s'")
                yield connection
                check_active()
                committing = writing
        except (DatabaseChanged, WriteRejected):
            raise
        except (psycopg.Error, ValueError, OSError):
            if committing:
                raise WriteUnconfirmed(
                    "数据库提交回执丢失，请人工核对记录，勿自动重试。"
                ) from None
            raise WriteRejected(
                "数据库操作失败，请核对 TLS、连接权限和存储编号。"
            ) from None

    def initialize(self):
        with self.transaction(writing=True) as conn:
            for statement in SCHEMA:
                conn.execute(statement)
            conn.execute(
                "INSERT INTO boss_private.snapshots (store_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (self.store_id,),
            )

    def _read(self, conn, *, lock=False):
        statement = SELECT + (" FOR UPDATE" if lock else "")
        row = conn.execute(statement, (self.store_id,)).fetchone()
        if row is None:
            raise OSError("存储编号不存在，请核对配置后显式初始化。")
        return None if row[0] is None else bytes(row[0])

    def read(self):
        with self.transaction() as conn:
            return self._read(conn)

    def write(self, data, expected):
        with self.transaction(writing=True) as conn:
            check_revision(self._read(conn, lock=True), expected)
            check_active()
            result = conn.execute(
                "UPDATE boss_private.snapshots SET payload = %s WHERE store_id = %s",
                (data, self.store_id),
            )
            if result.rowcount != 1 or self._read(conn) != data:
                raise DatabaseChanged(
                    "数据库回读不一致，已拒绝提交，请核对数据库权限。"
                )
