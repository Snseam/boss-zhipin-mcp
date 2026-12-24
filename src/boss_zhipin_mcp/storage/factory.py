import os
import re
from pathlib import Path

from . import candidates
from .backend import FileStore

BACKENDS = ("file", "postgres", "supabase", "connector")
_STORE_ID_RE = re.compile(r"[a-f0-9]{32}")


def backend_name(env=None):
    config = os.environ if env is None else env
    name = config.get("BOSS_STORAGE_BACKEND", "file")
    if name not in BACKENDS:
        raise ValueError(
            "BOSS_STORAGE_BACKEND 必须是 file、postgres、supabase 或 connector。"
        )
    return name


def store_id(config):
    value = config.get("BOSS_STORE_ID", "")
    if not _STORE_ID_RE.fullmatch(value):
        raise ValueError("请为每个独立存储配置唯一的 32 位小写十六进制 BOSS_STORE_ID。")
    return value


def secret(config, key):
    file = config.get(key + "_FILE")
    value = config.get(key)
    if file is not None:
        if value is not None or not Path(file).is_absolute():
            raise ValueError(f"请仅指定 {key}_FILE 的绝对路径，不要同时配置 {key}。")
        try:
            value = Path(file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ValueError(f"无法读取 {key}_FILE，请检查文件权限。") from None
    if not value:
        raise ValueError(f"缺少 {key}，请配置对应的密钥文件或服务商 Secret。")
    return value


def configured_store(root, *, env=None, allow_connector=False):
    config = os.environ if env is None else env
    name = backend_name(config)
    if name == "file":
        return FileStore(root / "candidates_db.json")
    identifier = store_id(config)
    if name == "connector":
        if not allow_connector:
            raise ValueError("本机连接器仅支持已启用认证的远程容器，请检查部署方式。")
        from .connector import ConnectorStore

        return ConnectorStore(identifier, secret(config, "BOSS_CONNECTOR_SHA256"))
    from .postgres import PostgresStore

    return PostgresStore(
        secret(config, "BOSS_DATABASE_URL"),
        identifier,
        ca_file=config.get("BOSS_DATABASE_CA_FILE") or None,
    )


def open_database(root, *, allow_connector=False, migrate_legacy=True):
    store = configured_store(root, allow_connector=allow_connector)
    legacy = root / "seen_candidates.json" if migrate_legacy else None
    return candidates.CandidateDB(store, str(legacy) if legacy else None)
