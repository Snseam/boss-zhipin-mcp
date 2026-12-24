from __future__ import annotations

import http.client
import importlib
import io
import json
import math
import os
import platform
import shutil
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from urllib.parse import urlsplit

from .paths import data_dir


def _item(status, message, **details):
    return {"status": status, "message": message, **details}


def _available(module, attr):
    try:
        return hasattr(importlib.import_module(module), attr)
    except (
        ImportError,
        OSError,
        AttributeError,
        RuntimeError,
        SyntaxError,
        ValueError,
        TypeError,
    ):
        return False


def _dependencies():
    required = {
        "fastmcp": ("fastmcp", "FastMCP"),
        "playwright": ("playwright.async_api", "async_playwright"),
        "pyyaml": ("yaml", "safe_load"),
        "pydantic": ("pydantic", "Field"),
    }
    missing = [name for name, spec in required.items() if not _available(*spec)]
    if missing:
        return _item(
            "error",
            "请用 install.py 安装正式环境，或安装包含 browser 扩展的包。",
            missing=missing,
        )
    return _item("ok", "核心依赖可以导入。")


def _search_limit(key, default, parse):
    try:
        value = parse(os.environ.get(key, default))
        if value >= 0 and math.isfinite(value):
            return value
    except (ValueError, OverflowError):
        raise _invalid_limit(key, parse) from None
    raise _invalid_limit(key, parse)


def _invalid_limit(key, parse):
    expected = "非负整数" if parse is int else "非负有限数值"
    return ValueError(f"{key} 无效，请设置为{expected}，或移除此变量以恢复默认值。")


def search_limits():
    return (
        _search_limit("BOSS_SEARCH_MIN_INTERVAL", "15", float),
        _search_limit("BOSS_SEARCH_JITTER_MAX", "3", float),
        _search_limit("BOSS_MAX_SEARCHES_PER_DAY", "60", int),
    )


def _environment():
    try:
        search_limits()
    except ValueError as exc:
        return _item("error", str(exc))
    return _item("ok", "搜索间隔和次数上限有效。")


def valid_profile(data):
    if not isinstance(data, dict):
        return False
    sections = ("job", "filter", "scoring", "company", "requirements")
    if not all(isinstance(data.get(key, {}), dict) for key in sections):
        return False
    if not all(
        isinstance(data.get("job", {}).get(key, ""), str) for key in ("city", "title")
    ):
        return False
    lists = [data.get("keywords", []), data.get("filter", {}).get("exclude_status", [])]
    for field in ("tech_keywords", "domain_keywords", "bonus_keywords"):
        lists.append(data.get("scoring", {}).get(field, []))
    if not all(_valid_terms(values) for values in lists):
        return False
    return _valid_limits(data)


def _valid_terms(values):
    return isinstance(values, list) and all(
        isinstance(k, str) and k.strip() for k in values
    )


def _valid_limits(data):
    settings = data.get("filter", {})
    for key in ("max_salary_k", "max_age"):
        value = settings.get(key)
        if value is not None and (type(value) is not int or value <= 0):
            return False
    return True


def _profile(root):
    path = root / "search_profile.yaml"
    if not path.exists():
        return _item("warning", "未配置岗位，仍可查询本地库；按需复制示例配置。")
    if not _available("yaml", "safe_load"):
        return _item("skipped", "安装 PyYAML 后再检查岗位配置。")
    import yaml

    loader = getattr(yaml, "CSafeLoader", None)
    try:
        raw = path.read_text(encoding="utf-8")
        data = (
            yaml.load(raw, Loader=loader)
            if loader is not None and hasattr(yaml, "load")
            else yaml.safe_load(raw)
        )
    except (yaml.YAMLError, OSError, UnicodeError):
        return _item("error", "无法读取岗位配置，请检查 YAML 语法、编码和权限。")
    if not valid_profile(data):
        return _item(
            "error",
            "岗位配置无效：job.city 和 job.title 须为字符串，请同时核对关键词列表和筛选参数。",
        )
    return _item("ok", "岗位配置可读取。")


def _database(root):
    if os.getenv("BOSS_STORAGE_BACKEND", "file") == "file":
        return _file_database(root)
    try:
        from .storage.factory import backend_name, configured_store

        name = backend_name()
        configured_store(root, allow_connector=True)
        if name != "connector" and not _available("psycopg", "connect"):
            return _item("error", "请安装 deploy/postgres/requirements.txt。")
        return _item("ok", "已校验存储配置，未联网或写入数据。", backend=name)
    except (ImportError, OSError, ValueError):
        return _item("error", "请检查 BOSS_STORAGE_BACKEND、存储标识和凭据配置。")


def _file_database(root):
    path = root / "candidates_db.json"
    if not path.exists():
        if (root / "seen_candidates.json").exists():
            try:
                from .storage.candidates import read_legacy

                read_legacy(root / "seen_candidates.json")
            except (ImportError, SyntaxError, OSError):
                return _item("error", "旧去重库不可用，请核对原文件、编码和备份。")
            return _item(
                "warning", "发现旧去重库，自检不会迁移，请在正式启动前备份。", count=0
            )
        return _item("ok", "尚无候选人库，首次写入时创建。", count=0)
    try:
        from .storage.candidates import decode_snapshot

        data = decode_snapshot(path.read_bytes())
    except (ImportError, OSError, ValueError, TypeError, SyntaxError):
        return _item("error", "无法读取候选人库，请检查权限、JSON 格式和备份。")
    if path.with_suffix(".json.tmp").exists() or not os.access(root, os.W_OK):
        return _item(
            "warning",
            "候选人库可能无法写入，请检查目录权限和其他写入进程。",
            count=len(data["candidates"]),
        )
    return _item("ok", "候选人库可读取。", count=len(data["candidates"]))


def local_cdp():
    try:
        endpoint = urlsplit(os.getenv("BOSS_CDP_URL") or "http://localhost:9222")
        if endpoint.scheme != "http" or endpoint.hostname not in {
            "localhost",
            "127.0.0.1",
            "::1",
        }:
            return None
        if (
            endpoint.username is not None
            or endpoint.password is not None
            or endpoint.port == 0
        ):
            return None
        return (
            "::1" if endpoint.hostname == "::1" else "127.0.0.1"
        ), endpoint.port or 9222
    except ValueError:
        return None


def probe_cdp(host, port):
    connection = http.client.HTTPConnection(host, port, timeout=0.35)
    try:
        connection.request("GET", "/json/version")
        response = connection.getresponse()
        if response.status != 200:
            return None
        version = json.loads(response.read(16384))
        if not isinstance(version, dict):
            return None
        url = version.get("webSocketDebuggerUrl")
        if not isinstance(url, str):
            return None
        ws = urlsplit(url)
        if (
            ws.scheme != "ws"
            or ws.port != port
            or ws.hostname not in (host, "localhost")
        ):
            return None
        if not ws.path.startswith("/devtools/browser/"):
            return None
        local = "[::1]" if host == "::1" else host
        return f"ws://{local}:{port}{ws.path}"
    except (OSError, http.client.HTTPException, ValueError):
        return None
    finally:
        connection.close()


def _cdp():
    address = local_cdp()
    if not address:
        return _item("skipped", "仅支持本机 HTTP 调试地址，请核对 BOSS_CDP_URL。")
    if probe_cdp(*address):
        return _item("ok", "本机调试端点有响应，未检查账号登录状态。")
    return _item(
        "warning", "未找到可用的本机调试端点，请检查 Chrome；本地查询不受影响。"
    )


def _checks():
    python_ok = sys.version_info >= (3, 12)
    with ThreadPoolExecutor(max_workers=1) as pool:
        cdp_future = pool.submit(_cdp)
        chrome = find_system_chrome()
        qr = _available("PIL.Image", "open") and _available("pyzbar.pyzbar", "decode")
        deps = _dependencies()
        env = _environment()
        try:
            root = data_dir()
            local = {"profile": _profile(root), "database": _database(root)}
        except (OSError, ValueError):
            local = {
                "profile": _item("skipped", "请核对 BOSS_DATA_DIR。"),
                "database": _item(
                    "error", "请核对 BOSS_DATA_DIR，使用可访问的本机绝对目录。"
                ),
            }
        cdp = cdp_future.result()
    return {
        "python": (
            _item("ok", "Python 版本符合要求。")
            if python_ok
            else _item("error", "请使用 Python 3.12 或更高版本。")
        ),
        "dependencies": deps,
        "environment": env,
        **local,
        "chrome": (
            _item("ok", "已找到系统浏览器。")
            if chrome
            else _item(
                "warning", "未找到系统 Chrome 或 Edge，请检查 BOSS_CHROME_PATH。"
            )
        ),
        "cdp": cdp,
        "qr_decoder": (
            _item("ok", "二维码解码可用。")
            if qr
            else _item(
                "warning", "二维码解码不可用，请按需检查 Pillow、pyzbar 和 zbar。"
            )
        ),
    }


def startup_check():
    with redirect_stderr(io.StringIO()), redirect_stdout(io.StringIO()):
        checks = _checks()
    return {
        "server": "boss-recruiter",
        "status": (
            "error"
            if any(row["status"] == "error" for row in checks.values())
            else "ok"
        ),
        "python": sys.version.split()[0],
        "qr_decoder_available": checks["qr_decoder"]["status"] == "ok",
        "profile_loaded": checks["profile"]["status"] == "ok",
        "candidates_in_db": checks["database"].get("count"),
        "checks": checks,
    }


def run_check():
    report = startup_check()
    sys.stderr.write(json.dumps(report, ensure_ascii=False) + "\n")
    return int(report["status"] == "error")


def find_system_chrome() -> str | None:
    """Locate a system Chrome/Edge binary across macOS, Windows, and Linux."""
    override = os.getenv("BOSS_CHROME_PATH", "").strip()
    if override and os.path.isfile(override) and os.access(override, os.X_OK):
        return override

    system = platform.system()
    for path in _browser_paths(system):
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _browser_paths(system):
    if system == "Darwin":
        yield from (
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        )
    elif system == "Windows":
        local_app_data = os.getenv("LOCALAPPDATA", "")
        program_files = os.getenv("PROGRAMFILES", r"C:\Program Files")
        program_files_x86 = os.getenv("PROGRAMFILES(X86)", r"C:\Program Files (x86)")
        for base in (program_files, program_files_x86, local_app_data):
            if not base:
                continue
            yield os.path.join(base, "Google", "Chrome", "Application", "chrome.exe")
            yield os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe")
    else:
        for binary in (
            "google-chrome",
            "google-chrome-stable",
            "chromium",
            "chromium-browser",
            "microsoft-edge",
        ):
            found = shutil.which(binary)
            if found:
                yield found
