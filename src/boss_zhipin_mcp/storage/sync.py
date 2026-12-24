import re

_NUMBER = r"(?:0|[1-9][0-9]{0,19})"
_HEX32_RE = re.compile(r"[0-9a-f]{32}")
_CURSOR_RE = re.compile(rf"[0-9a-f]{{32}}:{_NUMBER}(?::{_NUMBER}:{_NUMBER})?")


class CursorExpired(ValueError):
    pass


def parse_cursor(value):
    if not isinstance(value, str) or not _CURSOR_RE.fullmatch(value):
        raise CursorExpired("游标格式无效，请重新同步本地摘要。")
    epoch, position, *bounds = value.split(":")
    position = int(position)
    if not bounds:
        return epoch, position, position, None
    start, end = int(bounds[0]), int(bounds[1])
    if not start < position < end:
        raise CursorExpired("分页边界无效，请重新同步本地摘要。")
    return epoch, position, start, end


def _sync_header(sync):
    if not isinstance(sync, dict) or not isinstance(sync.get("epoch"), str):
        raise TypeError("同步标识无效，请检查数据库备份。")
    if not _HEX32_RE.fullmatch(sync["epoch"]):
        raise ValueError("同步标识格式无效，请检查数据库备份。")
    if "initial_epoch" in sync and (
        not isinstance(sync["initial_epoch"], str)
        or not _HEX32_RE.fullmatch(sync["initial_epoch"])
    ):
        raise ValueError("初始同步标识无效，请检查数据库备份。")
    version = sync.get("version")
    changes = sync.get("changes")
    if (
        type(version) is not int
        or not 0 <= version < 10**20
        or not isinstance(changes, dict)
    ):
        raise ValueError("同步版本无效，请检查数据库备份。")
    return version, changes


def validate_sync(sync, rows):
    version, changes = _sync_header(sync)
    seen = set()
    seen_add = seen.add
    for eid, pair in changes.items():
        if eid not in rows or type(pair) is not list or len(pair) != 2:
            raise ValueError("同步索引与候选人库不一致，请检查数据库备份。")
        created, updated = pair
        if (
            type(created) is not int
            or type(updated) is not int
            or not 0 <= created <= updated <= version
            or updated <= 0
            or updated in seen
        ):
            raise ValueError("同步索引与候选人库不一致，请检查数据库备份。")
        if created and created != updated:
            if created in seen:
                raise ValueError("同步索引包含重复版本，请检查数据库备份。")
            seen_add(created)
        seen_add(updated)
    if version and version not in seen:
        raise ValueError("同步索引缺少最新变更，请检查数据库备份。")
