"""One bounded login per interactive Docker exec, never a network listener."""

import asyncio
import base64
import contextlib
import os
import socket
import sys
from functools import partial
from pathlib import Path

from playwright.async_api import Error as PlaywrightError

from ..operator_socket import private_listener
from .cloud import CloudBrowser

SOCKET = Path("/run/boss-login/operator.sock")
SCAN_SECONDS = 180
_QR_TOP_LUT = bytes([1] * 128 + [0] * 128)
_QR_BOT_LUT = bytes([2] * 128 + [0] * 128)
_QR_BLOCKS = str.maketrans("\x00\x01\x02\x03", " ▀▄█")
MESSAGES = {
    "success": "招聘者登录已确认，会话已保存。",
    "session_only": "已登录但会话未保存，请检查数据卷权限。",
    "verification_required": "遇到验证或限流，已停止。请本人在官方客户端核对，不要自动重试。",
    "ambiguous_page": "无法唯一确认招聘者页面，已停止。请本人检查登录页面。",
    "busy": "浏览器正在使用中，请等待当前操作完成。",
    "timeout": "扫码已超时。如仍需登录，请本人重新发起。",
    "unavailable": "无法确认登录。请检查 Chromium 沙箱、虚拟显示和登录页面。",
}


async def _close_browser(runtime):
    browser = runtime.browser
    runtime.browser = runtime.actions = None
    if browser:
        with contextlib.suppress(PlaywrightError, OSError):
            await browser.close()


async def scan(runtime, display):
    if runtime.page_lock.locked():
        return "busy"
    async with runtime.page_lock:
        result = None
        try:
            async with asyncio.timeout(SCAN_SECONDS):
                if not runtime.browser or not runtime.browser.is_alive:
                    await _close_browser(runtime)
                    runtime.browser = CloudBrowser(runtime.root)
                    await runtime.browser.launch()
                result = await runtime.browser.scan_login(display)
                return result
        except TimeoutError:
            return "timeout"
        except (PlaywrightError, RuntimeError, OSError):
            return "unavailable"
        finally:
            if result not in ("success", "session_only"):
                await _close_browser(runtime)


async def _disconnect(reader):
    with contextlib.suppress(OSError):
        await reader.read(1)


async def operator(runtime, reader, writer):
    async def display(image):
        writer.write(b"qr " + base64.b64encode(image or b"") + b"\n")
        await writer.drain()

    try:
        request = await asyncio.wait_for(reader.readexactly(5), timeout=5)
        if request != b"scan\n":
            return
        async with asyncio.TaskGroup() as group:
            task = group.create_task(scan(runtime, display))
            disconnected = group.create_task(_disconnect(reader))
            await asyncio.wait(
                (task, disconnected), return_when=asyncio.FIRST_COMPLETED
            )
            if disconnected.done():
                task.cancel()
                return
            disconnected.cancel()
        writer.write(task.result().encode("ascii") + b"\n")
        await writer.drain()
    except (OSError, asyncio.IncompleteReadError):
        pass
    finally:
        writer.close()


@contextlib.asynccontextmanager
async def login_console(runtime):
    try:
        async with private_listener(SOCKET, partial(operator, runtime)):
            yield
    finally:
        await _close_browser(runtime)


def render_qr(image, size):
    from io import BytesIO

    from PIL import Image

    with Image.open(BytesIO(image), formats=["PNG"]) as source:
        width, height = source.size
        if not 80 <= width <= 640 or abs(width - height) > 4:
            raise ValueError("Unexpected QR dimensions. Check the login page.")
        side = min(size.columns - 10, (size.lines - 7) * 2, width) // 2 * 2
        if side < 80:
            raise ValueError(
                "Terminal too small. Use at least 90 columns and 47 lines."
            )
        gray = source.convert("L").resize((side, side), Image.Resampling.BOX)
    raw = gray.tobytes()
    top_all = raw.translate(_QR_TOP_LUT)
    bot_all = raw.translate(_QR_BOT_LUT)
    border = " " * (side + 8)
    rows = [border, border]
    step = side * 2
    from_bytes = int.from_bytes
    for offset in range(0, side * side, step):
        merged = (
            from_bytes(top_all[offset : offset + side])
            | from_bytes(bot_all[offset + side : offset + step])
        ).to_bytes(side)
        rows.append(f"    {merged.decode('latin1').translate(_QR_BLOCKS)}    ")
    return "\033[30;107m" + "\n".join(rows + [border, border]) + "\033[0m"


def run_terminal(stream):
    for line in stream:
        if not line.startswith(b"qr "):
            return line.strip().decode("ascii")
        image = base64.b64decode(line[3:].strip(), validate=True)
        print("\033[2J\033[H请使用 BOSS 直聘 App 扫码并确认；Ctrl+C 取消。")
        if image:
            print(render_qr(image, os.get_terminal_size()), flush=True)
    return "unavailable"


def main():
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        sys.exit("请从交互终端运行扫码命令，不要重定向或记录输出。")
    with socket.socket(socket.AF_UNIX) as client:
        try:
            client.connect(str(SOCKET))
            client.sendall(b"scan\n")
            with client.makefile("rb") as stream:
                print("\033[?1049h等待云端浏览器登录…", flush=True)
                status = run_terminal(stream)
        except KeyboardInterrupt:
            sys.exit("已取消登录。")
        except (OSError, ValueError):
            sys.exit(
                "无法显示登录码，请检查浏览器部署和终端尺寸（至少 90 列、47 行）。"
            )
        finally:
            print("\033[0m\033[?1049l", end="", flush=True)
    print(MESSAGES.get(status, MESSAGES["unavailable"]))
    return int(status not in ("success", "session_only"))


if __name__ == "__main__":
    sys.exit(main())
