import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from candidate_db import CandidateDB, parse_cursor


def read_cursor(path):
    if path.parent.is_symlink() or path.is_symlink():
        raise ValueError("检查点路径含符号链接，请核对项目中的 .boss-checkpoints。")
    try:
        with path.open(encoding="ascii") as stream:
            value = stream.read(128)
    except FileNotFoundError:
        return None
    except UnicodeError:
        raise ValueError("检查点内容损坏，请先备份并移走该文件，再重新同步。") from None
    parse_cursor(value)
    return value


def validate_progress(cursor, previous):
    epoch, version, _, boundary = parse_cursor(cursor)
    db = CandidateDB(str(ROOT / "candidates_db.json"))
    current_epoch, current_version, _, _ = parse_cursor(db.cursor())
    if epoch != current_epoch or (boundary or version) > current_version:
        raise ValueError("游标不属于当前正式库或已过期，请核对项目并重新同步。")
    if previous:
        old_epoch, old_version, _, _ = parse_cursor(previous)
        if old_epoch == epoch and cursor != previous and version <= old_version:
            raise ValueError("不能回退检查点，请重新读取当前进度。")


def save_cursor(path, cursor, previous):
    if path.parent.is_symlink():
        raise ValueError("检查点目录是符号链接，请核对 .boss-checkpoints。")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    temp = path.with_suffix(".tmp")
    try:
        fd = os.open(temp, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ValueError(
            "检查点正在写入或存在遗留临时文件，请先检查其他会话。"
        ) from None
    try:
        with os.fdopen(fd, "w", encoding="ascii") as stream:
            if read_cursor(path) != previous:
                raise ValueError("检查点已变化，请重新读取并用 --previous 指定原游标。")
            validate_progress(cursor, previous)
            stream.write(cursor)
        os.replace(temp, path)
    except (ValueError, OSError):
        temp.unlink(missing_ok=True)
        raise


def main():
    parser = argparse.ArgumentParser(
        description="读取或推进本项目中指定客户端的增量查询进度。"
    )
    parser.add_argument("client", choices=("claude-code", "codex"))
    parser.add_argument("--save", help="处理完成的 cursor 或 next_cursor")
    parser.add_argument("--previous", help="更新时必须提供原游标，防止覆盖其他会话")
    args = parser.parse_args()
    if args.previous is not None and args.save is None:
        parser.error("--previous 必须和 --save 同时使用。")
    path = ROOT / ".boss-checkpoints" / args.client
    try:
        if args.save is not None:
            save_cursor(path, args.save, args.previous)
        print(json.dumps({"cursor": args.save or read_cursor(path)}))
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except OSError:
        print(
            "无法读写检查点，请核对路径、权限并运行 server.py --check。",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
