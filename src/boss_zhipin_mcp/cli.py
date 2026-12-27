import argparse
import logging
import sys

from .browser.driver import has_any_driver
from .diagnostics import run_check


def parse_cli_args(argv=None, *, default_role="recruiter") -> argparse.Namespace:
    """Parse CLI arguments for MCP server startup."""
    parser = argparse.ArgumentParser(
        description="BOSS 直聘双角色 MCP Server（招聘者 / 求职者）"
    )
    parser.add_argument(
        "--role",
        default=default_role,
        choices=["recruiter", "seeker"],
        help="Service role: recruiter or seeker (default: recruiter)",
    )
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


def _require_browser_driver():
    if not has_any_driver():
        raise ModuleNotFoundError("No browser driver installed", name="patchright")


def main(argv=None, *, default_role="recruiter"):
    args = parse_cli_args(argv, default_role=default_role)
    if args.check:
        return run_check(role=args.role)
    logging.basicConfig(stream=sys.stderr, level=logging.INFO)
    try:
        _require_browser_driver()
        from .paths import data_dir

        if args.role == "seeker":
            from .seeker_server import SeekerServer

            app = SeekerServer(data_dir())
        else:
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


def main_seeker(argv=None):
    return main(argv, default_role="seeker")
