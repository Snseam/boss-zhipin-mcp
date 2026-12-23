import re


class CursorExpired(ValueError):
    pass


def parse_cursor(value):
    number = r"(?:0|[1-9][0-9]{0,19})"
    if not re.fullmatch(rf"[0-9a-f]{{32}}:{number}(?::{number}:{number})?", value):
        raise CursorExpired("游标格式无效，请重新同步本地摘要。")
    epoch, position, *bounds = value.split(":")
    position = int(position)
    if not bounds:
        return epoch, position, position, None
    start, end = map(int, bounds)
    if not start < position < end:
        raise CursorExpired("分页边界无效，请重新同步本地摘要。")
    return epoch, position, start, end


def _sync_header(sync):
    if not isinstance(sync, dict) or not isinstance(sync.get("epoch"), str):
        raise TypeError("同步标识无效，请检查数据库备份。")
    if not re.fullmatch(r"[0-9a-f]{32}", sync["epoch"]):
        raise ValueError("同步标识格式无效，请检查数据库备份。")
    if "initial_epoch" in sync and not re.fullmatch(
        r"[0-9a-f]{32}", sync["initial_epoch"]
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
    for eid, pair in changes.items():
        if eid not in rows or not _valid_versions(pair, version) or pair[1] in seen:
            raise ValueError("同步索引与候选人库不一致，请检查数据库备份。")
        created, updated = pair
        if created and created != updated:
            if created in seen:
                raise ValueError("同步索引包含重复版本，请检查数据库备份。")
            seen.add(created)
        seen.add(updated)
    if version and version not in seen:
        raise ValueError("同步索引缺少最新变更，请检查数据库备份。")


def _valid_versions(pair, version):
    return (
        isinstance(pair, list)
        and len(pair) == 2
        and all(type(value) is int for value in pair)
        and 0 <= pair[0] <= pair[1] <= version
        and pair[1] > 0
    )
