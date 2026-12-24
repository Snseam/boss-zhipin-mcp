"""Configuration for boss-recruiter-mcp."""

import logging
import os

import yaml

from .diagnostics import search_limits

log = logging.getLogger("boss-config")

# BOSS 直聘
BOSS_BASE_URL = "https://www.zhipin.com"
BOSS_SEARCH_URL = "https://www.zhipin.com/web/boss/recommend"

# 浏览器配置
MIN_DELAY = 2.0  # 最小随机延迟（秒）
MAX_DELAY = 5.0  # 最大随机延迟（秒）

# 搜索节流与安全限制（可通过环境变量覆盖）
SEARCH_MIN_INTERVAL, SEARCH_JITTER_MAX, MAX_SEARCHES_PER_DAY = search_limits()


_YAML_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)


def load_profile(path) -> dict | None:
    """Load search profile from YAML config file."""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.load(f, Loader=_YAML_LOADER)
            return data if isinstance(data, dict) else None
        except (OSError, UnicodeError, yaml.YAMLError):
            log.warning(
                "Profile unavailable. Check YAML encoding, syntax and file permissions."
            )
            return None
    return {}
