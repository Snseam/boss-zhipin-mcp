"""Lightweight BOSS Zhipin URL validation without importing Playwright or Patchright."""

import re
from urllib.parse import urlsplit

_BOSS_HOSTS = frozenset(("www.zhipin.com", "zhipin.com", "login.zhipin.com"))
_JOB_ID_RE = re.compile(r"^[A-Za-z0-9_~-]+$")


def is_boss_url(url):
    if (
        not isinstance(url, str)
        or url[:8].lower() != "https://"
        or "\\" in url
        or any(ord(c) < 33 for c in url)
    ):
        return False
    try:
        address = urlsplit(url)
        return address.scheme == "https" and address.netloc.lower() in _BOSS_HOSTS
    except ValueError:
        return False


def valid_job_id(encrypt_job_id: str) -> bool:
    return bool(
        isinstance(encrypt_job_id, str)
        and encrypt_job_id == encrypt_job_id.strip()
        and _JOB_ID_RE.fullmatch(encrypt_job_id)
    )


def matches_job_detail_url(url: str, encrypt_job_id: str) -> bool:
    if not is_boss_url(url) or not valid_job_id(encrypt_job_id):
        return False
    return urlsplit(url).path == f"/job_detail/{encrypt_job_id}.html"
