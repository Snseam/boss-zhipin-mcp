import argparse
import importlib.util
import logging
import sys

from .diagnostics import run_check


def parse_cli_args(argv=None) -> argparse.Namespace:
    """Parse CLI arguments for MCP server startup."""
    parser = argparse.ArgumentParser(description="BOSS 直聘招聘者 MCP Server")
    parser.add_argument(
        "--transport",
        default="stdio",
        choices=["stdio", "http", "streamable-http"],
        help="MCP transport mode (default: stdio)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=8090,
        help="Port for streamable-http transport (default: 8090)",
    )
    parser.add_argument(
        "--show-banner",
        action="store_true",
        help="Show FastMCP startup banner on stderr",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run startup self-check and exit without starting the server",
    )
    return parser.parse_args(argv)


def _require_playwright():
    try:
        spec = importlib.util.find_spec("playwright.async_api")
    except (ImportError, ValueError):
        spec = None
    if spec is None:
        raise ModuleNotFoundError("No module named 'playwright'", name="playwright")


def main(argv=None):
    args = parse_cli_args(argv)
    if args.check:
        return run_check()
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    try:
        _require_playwright()
        from .paths import data_dir
        from .server import RecruiterServer

        app = RecruiterServer(data_dir())
    except ImportError as exc:
        sys.stderr.write(
            f"缺少依赖 {exc.name}，请在源码目录运行 install.py，或安装 browser 扩展。\n"
        )
        return 1
    except (ValueError, OSError):
        sys.stderr.write("本地配置或数据不可用，请先运行 --check。\n")
        return 1
    options = {}
    if args.transport != "stdio":
        options.update(transport="streamable-http", host="127.0.0.1", port=args.port)
    app.mcp.run(show_banner=args.show_banner, **options)
    return 0
