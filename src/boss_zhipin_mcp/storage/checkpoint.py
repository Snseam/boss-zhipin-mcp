import argparse
import json
import os
import sys

from ..paths import data_dir
from .factory import backend_name, open_database, store_id
from .sync import CursorExpired, parse_cursor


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


def _checkpoint_name(root, client, *, role="recruiter"):
    if role == "seeker":
        return client
    backend = backend_name()
    if backend == "connector":
        from .connector import check_pair

        check_pair(root, store_id(os.environ))
    if backend in ("postgres", "supabase"):
        return f"{client}-{store_id(os.environ)}"
    return client


def _open_role_db(root, *, role="recruiter"):
    if role == "seeker":
        from .jobs import JobDB

        return JobDB(root / "jobs_db.json")
    if backend_name() == "connector":
        from .candidates import CandidateDB
        from .connector import check_pair

        check_pair(root, store_id(os.environ))
        return CandidateDB(root / "candidates_db.json")
    return open_database(root, migrate_legacy=False)


def validate_progress(root, cursor, previous, *, role="recruiter"):
    db = _open_role_db(root, role=role)
    position, _, boundary = db.validate_cursor(cursor)
    if previous is None or cursor == previous:
        return
    try:
        old_position, _, _ = db.validate_cursor(previous)
    except CursorExpired:
        if boundary is not None:
            raise ValueError(
                "旧检查点已失效，请先核对全量名单并保存新的基准游标。"
            ) from None
        return
    if position <= old_position:
        raise ValueError("不能回退检查点，请重新读取当前进度。")


def save_cursor(path, cursor, previous, *, role="recruiter"):
    if path.parent.is_symlink():
        raise ValueError("检查点目录是符号链接，请核对 .boss-checkpoints。")
    path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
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
            validate_progress(path.parent.parent, cursor, previous, role=role)
            stream.write(cursor)
        os.replace(temp, path)
    except (ValueError, OSError):
        temp.unlink(missing_ok=True)
        raise


def main(argv=None, *, default_role="recruiter"):
    parser = argparse.ArgumentParser(
        description="读取或推进本项目中指定客户端的增量查询进度。"
    )
    parser.add_argument("client", choices=("claude-code", "codex"))
    parser.add_argument(
        "--role",
        default=default_role,
        choices=("recruiter", "seeker"),
        help="角色：recruiter 或 seeker（默认 recruiter）",
    )
    parser.add_argument("--save", help="处理完成的 cursor 或 next_cursor")
    parser.add_argument("--previous", help="更新时必须提供原游标，防止覆盖其他会话")
    args = parser.parse_args(argv)
    if args.previous is not None and args.save is None:
        parser.error("--previous 必须和 --save 同时使用。")
    try:
        base = data_dir()
        role_root = base / "seeker" if args.role == "seeker" else base
        path = (
            role_root
            / ".boss-checkpoints"
            / _checkpoint_name(role_root, args.client, role=args.role)
        )
        if args.save is not None:
            save_cursor(path, args.save, args.previous, role=args.role)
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


def main_seeker(argv=None):
    return main(argv, default_role="seeker")


if __name__ == "__main__":
    raise SystemExit(main())
