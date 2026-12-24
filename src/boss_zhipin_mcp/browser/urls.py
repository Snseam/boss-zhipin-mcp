"""Lightweight BOSS Zhipin URL validation without importing Playwright."""

from urllib.parse import urlsplit

_BOSS_HOSTS = frozenset(("www.zhipin.com", "zhipin.com", "login.zhipin.com"))


def is_boss_url(url):
    if (
        not isinstance(url, str)
        or not url.startswith("https://")
        or "\\" in url
        or any(ord(c) < 33 for c in url)
    ):
        return False
    try:
        address = urlsplit(url)
        return address.scheme == "https" and address.netloc.lower() in _BOSS_HOSTS
    except ValueError:
        return False
