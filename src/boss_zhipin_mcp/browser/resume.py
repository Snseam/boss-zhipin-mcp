import asyncio
import base64
import contextlib
import io
import logging
import os
import tempfile

from .driver import driver_errors
from .page import RecruiterPage

BrowserError = driver_errors() or (RuntimeError,)

_QR_DEPS = None


def _load_qr_deps():
    global _QR_DEPS
    if _QR_DEPS is not None:
        return _QR_DEPS
    try:
        from PIL import Image
        from pyzbar.pyzbar import ZBarSymbol
        from pyzbar.pyzbar import decode as decode_qr

        _QR_DEPS = (Image, decode_qr, (ZBarSymbol.QRCODE,))
    except (ImportError, OSError):
        _QR_DEPS = False
    return _QR_DEPS


def __getattr__(name):
    if name == "HAS_QR_DECODER":
        return bool(_load_qr_deps())
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


log = logging.getLogger("boss-scraper")

SCREENSHOT_DIR = os.path.join(tempfile.gettempdir(), "boss-recruiter-screenshots")
SHARE_MARKERS = "img.share-image:visible, .c-pay-4-another:visible"


class SharePanelBlocked(Exception):
    pass


class ResumeReader(RecruiterPage):
    async def _close_resume(self, dialog):
        try:
            close = await dialog.query_selector(
                "button[aria-label='关闭'], .dialog-close"
            )
            if close and await close.is_visible():
                await close.click(timeout=2000)
        except BrowserError:
            log.warning("Resume dialog could not be closed. Check it manually.")

    async def _find_share_icon_position(self, resume_frame) -> tuple[int, int] | None:
        """Dynamically calculate the forward icon position on canvas."""
        canvas_size = await resume_frame.evaluate("""() => {
            const c = document.querySelector('canvas');
            return c ? {w: c.offsetWidth, h: c.offsetHeight} : null;
        }""")
        if not canvas_size:
            return None
        # Forward icon is at ~94% width, ~9.5% height of canvas
        x = int(canvas_size["w"] * 0.938)
        y = int(canvas_size["h"] * 0.095)
        return (x, y)

    async def view_candidate_by_index(self, index: int, *, expected: str) -> dict:
        """Return local screenshot paths, dialog identifiers and any available link."""
        p = self.browser.page

        frame = await self._find_existing_search_frame(p, require_visible=False)
        if not frame:
            return {"error": "当前列表已失效，请重新核对候选人和页面。"}

        if blocked := await self._page_blocker(p):
            return blocked
        if not await self._click_card(frame, index, expected):
            return {
                "error": "target_mismatch",
                "message": "候选人列表已变化，请重新核对编号。",
            }

        await asyncio.sleep(3)
        if blocked := await self._page_blocker(p):
            return blocked
        dialog, ids = await self._candidate_dialog(p, expected)
        if not dialog:
            return {
                "error": "target_mismatch",
                "message": "无法唯一核实简历弹窗，请重新核对页面。",
            }

        return await self._read_verified_resume(p, dialog, ids, index)

    async def _read_verified_resume(self, p, dialog, ids, index):
        expected = ids["expectId"]
        resume_iframe_el = await dialog.query_selector("iframe[src*='c-resume']")
        shots = await self._resume_screenshots(dialog, resume_iframe_el)

        if not (await self._candidate_dialog(p, expected))[0]:
            return {
                "error": "target_mismatch",
                "message": "截图期间页面已变化，请重新核对。",
            }
        save_task = asyncio.create_task(
            asyncio.to_thread(self._save_screenshots, index, shots)
        )
        # Extract share link by clicking the forward icon on canvas
        share_url = ""
        share_card_path = ""
        awaited = False
        try:
            try:
                share_url, share_card_path = await self._extract_share_link(
                    p, resume_iframe_el, index
                )
            except SharePanelBlocked:
                return {
                    "error": "share_panel_open",
                    "message": "无法确认分享面板已关闭，已停止。请人工核对并关闭面板。",
                }
            except (*BrowserError, OSError, ValueError, RuntimeError):
                log.warning(
                    "Share link unavailable; check the original profile manually."
                )

            if not (await self._candidate_dialog(p, expected))[0]:
                return {
                    "error": "target_mismatch",
                    "message": "页面已变化，未更新分享链接。请人工核对。",
                }
            awaited = True
            paths = await save_task
        finally:
            if not awaited:
                await self._drain_save_task(save_task)
        await self._close_resume(dialog)

        return {
            "screenshots": paths,
            "ids": ids,
            "share_url": share_url,
            "share_card": share_card_path,
            "pages": len(paths),
        }

    @staticmethod
    async def _drain_save_task(task):
        if task.done():
            if not task.cancelled():
                task.exception()
            return
        with contextlib.suppress(OSError, ValueError, RuntimeError):
            await task

    async def _resume_screenshots(self, dialog, resume_iframe_el):
        # Screenshot the dialog (captures the canvas-rendered resume)
        screenshot = await dialog.screenshot()

        # Check if resume is scrollable and capture full content
        all_screenshots = [screenshot]

        if resume_iframe_el:
            resume_frame = await resume_iframe_el.content_frame()
            if resume_frame:
                # Check canvas height vs container height
                scroll_info = await resume_frame.evaluate("""() => {
                    const canvas = document.querySelector('canvas');
                    const container = canvas?.parentElement;
                    if (!canvas || !container) return null;
                    return {
                        canvasH: canvas.height,
                        containerH: container.clientHeight,
                        styleH: parseInt(canvas.style.height) || 0
                    };
                }""")

                if (
                    scroll_info
                    and scroll_info.get("containerH", 0) > 0
                    and scroll_info.get("canvasH", 0) > scroll_info["containerH"] * 2
                ):
                    # Canvas is taller than viewport, need to scroll
                    container_h = scroll_info["containerH"]
                    canvas_h = scroll_info["styleH"] or scroll_info["canvasH"] // 2
                    scroll_steps = max(1, (canvas_h // container_h))

                    for step in range(1, min(scroll_steps + 1, 5)):
                        await resume_frame.evaluate(f"""() => {{
                            const canvas = document.querySelector('canvas');
                            if (canvas) {{
                                canvas.style.transform = 'translateY(-{step * container_h}px)';
                            }}
                        }}""")
                        await asyncio.sleep(0.5)
                        shot = await dialog.screenshot()
                        all_screenshots.append(shot)

                    # Reset scroll
                    await resume_frame.evaluate("""() => {
                        const canvas = document.querySelector('canvas');
                        if (canvas) canvas.style.transform = 'translateY(0px)';
                    }""")

        return all_screenshots

    def _write_image(self, prefix, data):
        with tempfile.NamedTemporaryFile(
            prefix=prefix, suffix=".png", dir=SCREENSHOT_DIR, delete=False
        ) as stream:
            stream.write(data)
            return stream.name

    def _save_image(self, prefix, data):
        os.makedirs(SCREENSHOT_DIR, mode=0o700, exist_ok=True)
        return self._write_image(prefix, data)

    def _save_screenshots(self, index, all_screenshots):
        os.makedirs(SCREENSHOT_DIR, mode=0o700, exist_ok=True)
        return [
            self._write_image(f"resume_{index}_p{i}_", shot)
            for i, shot in enumerate(all_screenshots)
        ]

    async def _extract_share_link(
        self, p, resume_iframe_el, index: int
    ) -> tuple[str, str]:
        """Click the forward icon on canvas, extract QR code, decode share URL.

        Returns:
            (share_url, share_card_path) tuple
        """
        if not resume_iframe_el:
            return "", ""

        resume_frame = await resume_iframe_el.content_frame()
        if not resume_frame:
            return "", ""

        if await p.query_selector(SHARE_MARKERS):
            raise SharePanelBlocked
        position = await self._find_share_icon_position(resume_frame)
        if not position:
            return "", ""
        canvas = await resume_frame.query_selector("canvas")
        if not canvas:
            return "", ""
        try:
            await canvas.click(
                position={"x": position[0], "y": position[1]}, timeout=2000
            )
            return await self._read_share_card(p, index)
        finally:
            await self._finish_share(p)

    async def _finish_share(self, page):
        try:
            panels = await page.query_selector_all(
                ".boss-popup__wrapper:visible:has(img.share-image:visible), "
                ".boss-popup__wrapper:visible:has(.c-pay-4-another:visible)"
            )
            if len(panels) > 1:
                raise SharePanelBlocked
            if panels:
                buttons = await panels[0].query_selector_all(
                    "button[aria-label='关闭']:visible, .close:visible, .dialog-close:visible"
                )
                if len(buttons) != 1:
                    raise SharePanelBlocked
                await buttons[0].click(timeout=2000)
                await panels[0].wait_for_element_state("hidden", timeout=2000)
            if await page.query_selector(SHARE_MARKERS):
                raise SharePanelBlocked
        except (*BrowserError, RuntimeError, OSError) as exc:
            raise SharePanelBlocked from exc

    async def _read_share_card(self, p, index):
        await asyncio.sleep(0.5)
        options = await p.query_selector_all(
            ".c-pay-4-another .item:visible:has-text('转发至其他')"
        )
        if len(options) != 1:
            return "", ""
        await options[0].click(timeout=2000)
        await asyncio.sleep(2)
        images = await p.query_selector_all("img.share-image:visible")
        if len(images) != 1:
            return "", ""
        img_data = await images[0].get_attribute("src") or ""
        return await asyncio.to_thread(self._save_share_card, index, img_data)

    def _save_share_card(self, index, img_data):
        header, _, b64 = img_data.partition(",")
        if (
            not header.startswith("data:image/")
            or not header.endswith(";base64")
            or not b64
        ):
            return "", ""
        try:
            image = base64.b64decode(b64, validate=True)
        except ValueError:
            return "", ""
        path = self._save_image(f"share_{index}_", image)
        if globals().get("HAS_QR_DECODER") is False:
            return "", path
        deps = _load_qr_deps()
        if not deps:
            return "", path
        image_cls, decode_qr, symbols = deps
        try:
            with image_cls.open(io.BytesIO(image)) as img:
                results = decode_qr(img.convert("L"), symbols=symbols)
            return results[0].data.decode("utf-8") if results else "", path
        except (OSError, ValueError, RuntimeError, image_cls.DecompressionBombError):
            log.warning(
                "Could not decode the share card QR code; check the saved image manually."
            )
            return "", path

    async def view_candidate(self, profile_url: str) -> dict:
        """View detailed candidate resume by URL (legacy, may not work in SPA)."""
        p = self.browser.page
        if blocked := await self._open_profile(p, profile_url):
            return blocked

        resume = {"profile_url": profile_url}
        try:
            body = await p.query_selector("body")
            if body:
                resume["full_text"] = (await body.inner_text())[:5000]
        except BrowserError:
            resume["error"] = "无法读取简历，请核对当前页面。"
        return resume
