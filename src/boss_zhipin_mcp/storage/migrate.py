"""Offline candidate snapshot copy. No browser credentials or configuration files."""

import argparse
import hashlib
import json
import os
import secrets
import sys
from pathlib import Path

from ..paths import data_dir
from .backend import DatabaseChanged, FileStore, revision
from .candidates import decode_snapshot
from .factory import configured_store
from .postgres import PostgresStore


def _snapshot(store):
    data = store.read()
    if data is None:
        raise ValueError("未找到源候选人库，请核对源配置。")
    parsed = decode_snapshot(data)
    if parsed.get("version", 2) != 2:
        raise ValueError("无法迁移此数据版本，请先检查源库版本。")
    return data, parsed


def _require_empty(store):
    if isinstance(store, FileStore):
        root = store.path.parent
        pending = store.path.with_name(store.path.name + ".tmp")
        if (
            store.path.is_symlink()
            or (root / "seen_candidates.json").exists()
            or pending.exists()
        ):
            raise ValueError("目标为链接、含旧库或有未完成写入，请改用全新的目标。")
    if store.read() is not None:
        raise ValueError("目标已有数据，请选择未写入的存储。")


def migrate(source, target, *, apply=None):
    if source.identity == target.identity:
        raise ValueError("源和目标标识相同，请为目标选择独立存储。")
    data, parsed = _snapshot(source)
    _require_empty(target)
    digest = hashlib.sha256(data).hexdigest()
    key = hashlib.sha256(
        b"\0".join((source.identity, target.identity, digest.encode()))
    ).hexdigest()
    report = {"status": "preview", "count": len(parsed["candidates"]), "sha256": digest}
    if apply is None:
        return {**report, "plan": key}
    if not secrets.compare_digest(key, apply):
        raise DatabaseChanged("源数据或目标配置已变化，请重新预览迁移。")
    sync = parsed.setdefault("sync", {"version": 0, "changes": {}})
    sync.pop("initial_epoch", None)
    sync["epoch"] = secrets.token_hex(16)
    payload = json.dumps(
        parsed, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    decode_snapshot(payload)
    if source.read() != data:
        raise DatabaseChanged("源库发生变化，请停止写入后重新预览。")
    target.write(payload, None)
    copied, records = _snapshot(target)
    if copied != payload or records != parsed or source.read() != data:
        raise OSError("迁移后校验失败，请保留源库并检查目标，不要切换或自动重试。")
    return {
        **report,
        "status": "verified",
        "target_sha256": revision(copied).hex(),
        "reset_checkpoints": True,
    }


def endpoint(side, name):
    prefix = f"BOSS_{side}_"
    config = {
        "BOSS_" + k[len(prefix) :]: v
        for k, v in os.environ.items()
        if k.startswith(prefix)
    }
    config["BOSS_STORAGE_BACKEND"] = name
    root = Path(config.get("BOSS_DATA_DIR", data_dir()))
    if not root.is_absolute():
        raise ValueError(f"请使用 {prefix}DATA_DIR 绝对路径。")
    return configured_store(root, env=config)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser(
        "init-postgres",
        help="Explicitly provision the configured PostgreSQL or Supabase store",
    )
    copy = commands.add_parser(
        "copy", help="Use BOSS_SOURCE_* and BOSS_TARGET_* settings; preview by default"
    )
    for side in ("source", "target"):
        copy.add_argument(
            f"--{side}", required=True, choices=("file", "postgres", "supabase")
        )
    copy.add_argument("--apply", metavar="PREVIEW_PLAN")
    args = parser.parse_args()
    try:
        if args.action == "init-postgres":
            store = configured_store(data_dir())
            if not isinstance(store, PostgresStore):
                parser.error(
                    "Select postgres or supabase with BOSS_STORAGE_BACKEND first."
                )
            store.initialize()
            result = {"status": "initialized"}
        else:
            result = migrate(
                endpoint("SOURCE", args.source),
                endpoint("TARGET", args.target),
                apply=args.apply,
            )
        print(json.dumps(result))
    except (ValueError, OSError, TypeError):
        sys.exit(
            "存储操作未确认，请检查源库、空目标、驱动和预览标识；不要覆盖或自动重试。"
        )


if __name__ == "__main__":
    main()
