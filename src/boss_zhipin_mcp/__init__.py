import sys
from importlib.metadata import version
from pathlib import Path

_parent = Path(__file__).resolve().parent.parent
SOURCE_ROOT = (
    _parent.parent
    if _parent.name == "src" and (_parent.parent / "pyproject.toml").is_file()
    else None
)
if sys.version_info < (3, 12):
    __version__ = "unsupported"
elif SOURCE_ROOT:
    import tomllib

    with (SOURCE_ROOT / "pyproject.toml").open("rb") as metadata:
        __version__ = tomllib.load(metadata)["project"]["version"]
else:
    __version__ = version("boss-zhipin-mcp")
