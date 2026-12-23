import asyncio
import json
from unittest.mock import AsyncMock

from boss_zhipin_mcp.browser.session import BossBrowser


def test_cookie_scope_in_both_directions(tmp_path):
    browser = BossBrowser(tmp_path)
    file = browser.cookie_file
    file.parent.mkdir()
    browser._context = context = AsyncMock()
    valid = [
        {"name": "a", "value": "sample", "domain": domain, "path": "/"}
        for domain in (".zhipin.com", "www.zhipin.com")
    ]
    unrelated = [
        {"name": "b", "value": "other", "domain": domain, "path": "/"}
        for domain in ("notzhipin.com", "zhipin.com.example.org", "example.org", None)
    ]
    file.write_text(json.dumps(valid + unrelated))
    context.cookies.return_value = unrelated
    asyncio.run(browser._load_cookies())
    context.add_cookies.assert_awaited_once_with(valid)
    context.cookies.return_value = valid + unrelated
    asyncio.run(browser._save_cookies())
    assert json.loads(file.read_text()) == valid
    context.cookies.assert_awaited_with("https://www.zhipin.com")
    asyncio.run(browser._load_cookies())
    assert context.add_cookies.await_count == 1
