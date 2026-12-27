"""Configuration for boss-recruiter-mcp."""

import logging
import os

import yaml

from .diagnostics import search_limits

log = logging.getLogger("boss-config")

# BOSS 直聘
BOSS_BASE_URL = "https://www.zhipin.com"
BOSS_SEARCH_URL = "https://www.zhipin.com/web/boss/recommend"
BOSS_GEEK_JOBS_URL = "https://www.zhipin.com/web/geek/jobs"
BOSS_GEEK_RECOMMEND_URL = "https://www.zhipin.com/web/geek/recommend"
BOSS_GEEK_CHAT_URL = "https://www.zhipin.com/web/geek/chat"
BOSS_GEEK_JOB_DETAIL_URL = "https://www.zhipin.com/job_detail/{job_id}.html"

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


def load_resume(path, *, max_chars: int = 20000) -> str | None:
    """Load optional local seeker resume text without disclosing its contents."""
    if not os.path.exists(path):
        return ""
    try:
        with open(path, "r", encoding="utf-8") as stream:
            return stream.read(max_chars)
    except (OSError, UnicodeError):
        log.warning(
            "Seeker resume unavailable. Check UTF-8 encoding and file permissions."
        )
        return None
