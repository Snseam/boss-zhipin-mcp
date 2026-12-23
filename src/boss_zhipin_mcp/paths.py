import os
from pathlib import Path

from . import SOURCE_ROOT


def data_dir():
    value = os.getenv("BOSS_DATA_DIR")
    if value is None:
        return SOURCE_ROOT or Path.home() / ".boss-zhipin-mcp"
    directory = Path(value)
    if not directory.is_absolute():
        raise ValueError("BOSS_DATA_DIR 必须是绝对路径，请核对数据目录。")
    if directory.exists() and not directory.is_dir():
        raise ValueError("BOSS_DATA_DIR 不是目录，请指定有效目录。")
    return directory.resolve()
