import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from functools import cache
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import BrowserContext, ElementHandle, Page
from playwright.async_api import Frame as PlaywrightFrame
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from tabvio_agent.browser.browser_manager import BrowserManager
from tabvio_agent.browser.browser_utils import (
    evaluate_handle_with_timeout,
    evaluate_with_timeout,
    get_js_script,
    normalize_host,
    normalize_key,
    url_origin,
)
from tabvio_agent.browser.constants import (
    FRAME_QUALITY,
    LOAD_TIMEOUT_MS,
    OBSERVE_ATTEMPTS,
    SCAN_BUDGET_SECONDS,
    TYPING_DELAY_MS,
    VIEWPORT_HEIGHT,
    VIEWPORT_WIDTH,
)
from tabvio_agent.browser.element_factory import ElementFactory
from tabvio_agent.browser.models import Element, Iframe, Observation, Tab, Viewport
from tabvio_agent.browser.page_content import PageContent
from tabvio_agent.browser.payment_detection_result import PaymentDetectionResult
from tabvio_agent.browser.payment_detector import PaymentDetector
from tabvio_agent.browser.target_registry import TargetRegistry

logger = logging.getLogger(__name__)

MASK_FIELD_SCRIPT = """field => {
    field.dataset.tabvioSensitive = 'true';
    field.style.setProperty('-webkit-text-security', 'disc', 'important');
}"""


class BrowserSession:

    def __init__(
            self,
            browser_manager: BrowserManager,
            trace_path: Path | None = None,
    ):
        self._browser_manager = browser_manager
        self._trace_path = trace_path
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._iframe: PlaywrightFrame | None = None
        self._elements: list[Element] = []
        self._tabs: TargetRegistry[Page] = TargetRegistry("tab")
        self._iframes: TargetRegistry[PlaywrightFrame] = TargetRegistry("frame")
        self._sensitive_controls: list[tuple[PlaywrightFrame, ElementHandle]] = []
        self._payment_detector = PaymentDetector()
        self._payment_detection_result = PaymentDetectionResult()

    @property
    def payment_detection_result(self) -> PaymentDetectionResult:
        return self._payment_detection_result

    @property
    def is_open(self) -> bool:
        return self._page is not None and not self._page.is_closed()

    @property
    def page(self) -> Page:
        if not self.is_open:
            raise RuntimeError("No page is open")
        return self._page

    @property
    def current_hostname(self) -> str:
        hostname = urlsplit(self.page.url).hostname
        if not hostname:
            raise RuntimeError("The current page has no valid hostname")
        return hostname

    @staticmethod
    @cache
    def _get_script(name: str) -> str:
        return get_js_script(name)

    async def _ensure_context(self) -> BrowserContext:
        if self._context is None:
            browser = await self._browser_manager.start()
            self._context = await browser.new_context(
                viewport={"width": VIEWPORT_WIDTH, "height": VIEWPORT_HEIGHT}
            )
            if self._trace_path is not None:
                await self._context.tracing.start(screenshots=False, snapshots=True)

        return self._context

    async def _stop_trace(self) -> None:
        if self._trace_path is None or self._context is None:
            return

        try:
            self._trace_path.parent.mkdir(parents=True, exist_ok=True)
            await self._context.tracing.stop(path=str(self._trace_path))
            logger.info("Wrote a browser trace to %s", self._trace_path)
        except Exception:
            logger.warning(
                "Could not write a browser trace to %s",
                self._trace_path,
                exc_info=True,
            )

    def _reset_page_state(self, page: Page | None = None) -> None:
        self._page = page
        self._iframe = page.main_frame if page else None
        self._iframes.reset()
        self._elements = []

    async def _wait_for_page_to_load(self, static_wait: float = 0.50, dom_wait: float = 3_500,
                                     network_wait: float = 5_500) -> None:
        """static_wait is in seconds; dom_wait and network_wait are in milliseconds."""
        await asyncio.sleep(static_wait)
        try:
            await self._page.wait_for_load_state("domcontentloaded", timeout=dom_wait)
        except PlaywrightTimeoutError:
            pass

        try:
            await self._page.wait_for_load_state("networkidle", timeout=network_wait)
        except PlaywrightTimeoutError:
            pass

    async def attempt_navigate_and_observe(self, url: str) -> Observation:
        context = await self._ensure_context()

        if not self.is_open:
            self._reset_page_state(await context.new_page())

        await self._page.goto(url, timeout=LOAD_TIMEOUT_MS)
        self._reset_page_state(self._page)
        await self._wait_for_page_to_load(static_wait=0.50, dom_wait=2_500, network_wait=3_500)
        return await self._observe_current_page()

    async def attempt_observe_page(self) -> Observation:
        await self._wait_for_page_to_load(static_wait=0.25, dom_wait=500, network_wait=2_000)
        return await self._observe_current_page()

    async def wait_for_page_to_settle(self) -> str:
        """Let a batch of steps finish loading, and report where the page ended up."""
        await self._wait_for_page_to_load(static_wait=0.25, dom_wait=2_000, network_wait=3_000)
        return self.page.url

    def _live_pages(self) -> list[Page]:
        if self._context is None:
            return []

        pages = []
        for page in self._context.pages:
            if not page.is_closed():
                pages.append(page)

        return pages

    def _reconcile_current_page(self) -> None:
        pages = self._live_pages()
        if self._page not in pages:
            self._reset_page_state(pages[-1] if pages else None)

    async def _collect_tabs(self) -> list[Tab]:
        tabs = []
        for tab_id, page in self._tabs.sync(self._live_pages()).items():
            try:
                title = await page.title()
            except Exception:
                title = ""

            tabs.append(
                Tab(
                    id=tab_id,
                    selected=page is self._page,
                    title=title,
                    url=page.url,
                )
            )

        return tabs

    def _collect_iframes(self) -> list[Iframe]:
        if self._page is None:
            self._iframes.reset()
            return []

        main_frame = self._page.main_frame
        active_frame = self._active_frame()

        frames = []
        for frame_id, frame in self._iframes.sync(list(self._page.frames)).items():
            frames.append(
                Iframe(
                    id=frame_id,
                    selected=frame is active_frame,
                    main=frame is main_frame,
                    name=frame.name or "",
                    url=frame.url,
                )
            )

        return frames

    def _active_frame(self) -> PlaywrightFrame:
        page = self.page

        if self._iframe not in page.frames:
            self._iframe = page.main_frame

        return self._iframe

    async def _scan_page(self) -> str:
        try:
            async with asyncio.timeout(SCAN_BUDGET_SECONDS):
                return await self._scan_until_the_page_settles()
        except TimeoutError:
            raise TimeoutError(
                f"The page could not be scanned within {SCAN_BUDGET_SECONDS} seconds"
            ) from None

    async def _scan_until_the_page_settles(self) -> str:
        """Scan the page, following it if it navigates mid-scan."""
        final_attempt = OBSERVE_ATTEMPTS - 1
        for attempt in range(OBSERVE_ATTEMPTS):
            try:
                active_iframe = self._active_frame()
                await active_iframe.wait_for_load_state(
                    "domcontentloaded", timeout=LOAD_TIMEOUT_MS
                )
                await active_iframe.wait_for_load_state("load", timeout=LOAD_TIMEOUT_MS)
                sensitive_controls = await self._sensitive_controls_in(active_iframe)
                return await evaluate_with_timeout(
                    active_iframe, self._get_script("scan-page.js"), sensitive_controls
                )
            except Exception as exception:
                if attempt == final_attempt:
                    raise
                logger.info(
                    "Page navigated mid-scan, observing the new document: %s", exception
                )
                self._reset_page_state(self._page)
        raise RuntimeError("The page kept navigating and could not be observed")

    @staticmethod
    def _remove_duplicate_links(raw_elements: list[dict]) -> list[dict]:
        """Keep the first link for each (text, href) pair and every non-link element."""

        def find_href(attrs: str) -> str:
            href = ""
            for attribute in attrs.split():
                if attribute.startswith("href="):
                    href = attribute
            return href

        unique_elements = []
        seen_links = set()
        for raw_element in raw_elements:
            href = find_href(raw_element["attrs"])
            is_link = raw_element["tag"] == "a" and href != ""
            if is_link:
                link_key = (raw_element["text"], href)
                if link_key in seen_links:
                    continue
                seen_links.add(link_key)
            unique_elements.append(raw_element)
        return unique_elements

    @staticmethod
    def _keep_elements_on_screen(
            raw_elements: list[dict], viewport: Viewport
    ) -> list[Element]:
        """Return the elements a person can see, renumbered from zero."""
        elements = []
        for raw_element in raw_elements:
            element = ElementFactory.create_element(len(elements), raw_element)
            if viewport.check_if_on_screen(element.element_bounds):
                elements.append(element)
        return elements

    async def _observe_current_page(self) -> Observation:
        result = json.loads(await self._scan_page())

        unique_raw_elements = self._remove_duplicate_links(result["elements"])
        viewport = Viewport(**result["viewport"])
        self._elements = self._keep_elements_on_screen(unique_raw_elements, viewport)
        elements_outside_viewport_count = len(unique_raw_elements) - len(self._elements)

        self._reconcile_current_page()
        page_content = await PageContent.get_page_content(
            self._page, self._active_frame(), result, char_budget=500
        )
        self._payment_detection_result = await self._payment_detector.detect(self._page)

        return Observation(
            url=self.page.url,
            title=await self.page.title(),
            pages_below=float(result.get("pagesBelow", 0)),
            elements=self._elements,
            page_content=page_content,
            tabs=await self._collect_tabs(),
            iframes=self._collect_iframes(),
            elements_outside_viewport_count=elements_outside_viewport_count,
            payment_notice=self._payment_detection_result.describe(),
        )

    def get_stored_element(self, element_index: int) -> Element | None:
        if 0 <= element_index < len(self._elements):
            return self._elements[element_index]

        return None

    async def get_text_in_viewport(self) -> str:
        return await evaluate_with_timeout(
            self._active_frame(), self._get_script("get-text-in-viewport.js")
        )

    async def get_page_text(self) -> str:
        return await evaluate_with_timeout(
            self._active_frame(), self._get_script("get-page-text.js")
        )

    @staticmethod
    def _describe_form_field(field: dict) -> str:
        value = field["value"].strip()
        if not value:
            value = "(empty)"
        return f"{field['label']}: {value}"

    async def get_form_values(self) -> list[str]:
        """What the visible form controls hold now, as `Label: value` lines."""
        frame = self._active_frame()
        sensitive_controls = await self._sensitive_controls_in(frame)
        fields = await evaluate_with_timeout(
            frame, self._get_script("get-form-values.js"), sensitive_controls
        )
        lines = []
        for field in fields:
            lines.append(self._describe_form_field(field))
        return lines

    async def _sensitive_controls_in(self, frame: PlaywrightFrame) -> list[ElementHandle]:
        kept = []
        found = []
        for control_frame, control in self._sensitive_controls:
            if control_frame.is_detached():
                continue
            try:
                await evaluate_with_timeout(control, "field => field.isConnected")
            except Exception:
                continue
            kept.append((control_frame, control))
            if control_frame is frame:
                found.append(control)
        self._sensitive_controls = kept
        return found

    async def scroll(self, amount: float) -> str:
        position = await evaluate_with_timeout(
            self._active_frame(),
            self._get_script("scroll-by-pages.js"),
            amount,
        )
        return f"Scrolled to {position['current']} of {position['maximum']} pixels"

    async def _page_coordinates(
            self, horizontal: float, vertical: float
    ) -> tuple[float, float]:
        page = self.page

        frame = self._active_frame()
        if frame is page.main_frame:
            return horizontal, vertical

        frame_element = await frame.frame_element()
        bounding_box = await frame_element.bounding_box()
        if bounding_box is None:
            raise RuntimeError("The selected frame is not visible")

        border = await evaluate_with_timeout(
            frame_element,
            "element => ({horizontal: element.clientLeft, vertical: element.clientTop})",
        )
        return (
            bounding_box["x"] + border["horizontal"] + horizontal,
            bounding_box["y"] + border["vertical"] + vertical,
        )

    def _describe_element(self, element_index: int) -> str:
        """Name an element the way the observation showed it, so a result reads back."""
        element = self.get_stored_element(element_index)
        if element is None:
            return f"element [{element_index}]"

        opening_tag = f"{element.tag} {element.attrs}".strip()
        return f"<{opening_tag}> {element.text}".strip()

    async def _click_element(self, element_index: int) -> None:
        page = self.page
        element = self.get_stored_element(element_index)
        if element is None:
            raise ValueError(f"Element [{element_index}] is not available")

        horizontal, vertical = await self._page_coordinates(element.cx, element.cy)
        await page.mouse.click(horizontal, vertical)

    async def click(self, element_index: int) -> str:
        await self._click_element(element_index)
        return f"Clicked {self._describe_element(element_index)}"

    async def fill(self, element_index: int, value: str) -> str:
        page = self.page

        await self._click_element(element_index)
        await page.keyboard.press("Control+A")
        await page.keyboard.insert_text(value)
        return f"Filled {self._describe_element(element_index)}"

    async def fill_credential(
            self,
            element_index: int,
            target_host: str,
            read_value: Callable[[str], Awaitable[str]],
    ) -> str:
        element = self.get_stored_element(element_index)
        if element is None:
            raise ValueError(f"Element [{element_index}] is not available")

        frame = self._active_frame()
        self._require_credential_frame(frame, target_host)
        control = await self._find_credential_control(frame, element)
        self._sensitive_controls.append((frame, control))

        await self._click_element(element_index)
        focused = await evaluate_with_timeout(control, self._get_script("check-credential-focus.js"))
        if not focused:
            raise RuntimeError(
                f"Element [{element_index}] did not take focus, so the saved credential was not typed"
            )
        await evaluate_with_timeout(control, MASK_FIELD_SCRIPT)

        hostname = self._require_credential_frame(frame, target_host)
        value = await read_value(hostname)
        try:
            await self.page.keyboard.press("Control+A")
            await self.page.keyboard.insert_text(value)
        except Exception:
            raise RuntimeError("The browser could not type the saved credential") from None
        finally:
            del value
        return f"Filled {self._describe_element(element_index)} with a saved credential"

    def _require_credential_frame(self, frame: PlaywrightFrame, target_host: str) -> str:
        target_host = normalize_host(target_host)
        page_origin = url_origin(self.page.url)
        if page_origin is None or page_origin[1] != target_host:
            raise PermissionError(f"Saved credentials can only be typed on {target_host}")

        current = frame
        while current is not None:
            if current.is_detached():
                raise RuntimeError("The selected frame is no longer on the page")
            if url_origin(current.url) != page_origin:
                raise PermissionError(
                    f"Saved credentials cannot be typed into a frame from an origin other than {target_host}"
                )
            current = current.parent_frame
        return page_origin[1]

    async def _find_credential_control(self, frame: PlaywrightFrame, element: Element) -> ElementHandle:
        handle = await evaluate_handle_with_timeout(
            frame, self._get_script("find-credential-field.js"), {"x": element.cx, "y": element.cy},
        )
        control = handle.as_element()
        if control is None:
            await handle.dispose()
            raise ValueError(f"Element [{element.index}] is not an input or textarea on screen")
        return control

    async def type_text(self, element_index: int, value: str) -> str:
        """Enter a value key by key, for pages that only react to real keystrokes."""
        await self._click_element(element_index)
        await self.page.keyboard.press("Control+A")
        await self.page.keyboard.type(value, delay=TYPING_DELAY_MS)
        return f"Typed into {self._describe_element(element_index)}"

    async def fill_sensitive(
            self,
            element_index: int,
            value: str,
            submit_element_index: int | None = None,
    ) -> str:
        element = self.get_stored_element(element_index)
        if element is None:
            raise ValueError(f"Element [{element_index}] is not available")
        await evaluate_with_timeout(
            self._active_frame(),
            self._get_script("mask-sensitive-field.js"),
            {"x": element.cx, "y": element.cy},
        )
        await self.fill(element_index, value)
        return await self._submit_sensitive_field(element_index, submit_element_index)

    async def _submit_sensitive_field(
            self,
            element_index: int,
            submit_element_index: int | None,
    ) -> str:
        """Click the control the plan named, or fall back to pressing Enter."""
        if submit_element_index is not None:
            await self._click_element(submit_element_index)
            return (
                f"Filled element [{element_index}] and clicked "
                f"element [{submit_element_index}] to submit it"
            )

        await self.page.keyboard.press("Enter")
        return f"Filled element [{element_index}] and pressed Enter to submit it"

    async def select(self, element_index: int, value: str) -> str:
        page = self.page

        await self._click_element(element_index)
        await page.keyboard.type(value)
        await page.keyboard.press("Enter")
        return f"Selected {value!r} in {self._describe_element(element_index)}"

    async def press(self, element_index: int, value: str) -> str:
        page = self.page

        key = normalize_key(value)
        await self._click_element(element_index)
        await page.keyboard.press(key)
        return f"Pressed {key} on {self._describe_element(element_index)}"

    async def switch_tab(self, tab_id: str) -> str:
        if self._context is None:
            raise RuntimeError("No browser is open")

        page = self._tabs.get(tab_id)
        if page is None or page.is_closed():
            return f"Tab with id {tab_id} not found"

        await page.bring_to_front()
        self._reset_page_state(page)
        return f"Switched to tab with title {await page.title()} and url {page.url}"

    async def switch_to_iframe(self, iframe_id: str) -> str:
        frame = self._iframes.get(iframe_id)
        if frame is None or frame.is_detached():
            return f"Frame with id {iframe_id} not found"

        self._iframe = frame
        if frame is not self.page.main_frame:
            await (await frame.frame_element()).scroll_into_view_if_needed()
        self._invalidate_elements()
        return f"Switched to frame {iframe_id} with url {frame.url}"

    def _invalidate_elements(self) -> None:
        self._elements = []

    async def user_click(self, horizontal: float, vertical: float) -> str:
        await self.page.mouse.click(horizontal, vertical)
        self._invalidate_elements()
        return f"Clicked at {horizontal:.0f}, {vertical:.0f}"

    async def user_scroll(
            self,
            horizontal: float,
            vertical: float,
            amount: float,
    ) -> str:
        page = self.page
        await page.mouse.move(horizontal, vertical)
        await page.mouse.wheel(0, amount)
        self._invalidate_elements()
        return f"Scrolled by {amount:.0f} pixels"

    async def user_mouse_down(self, horizontal: float, vertical: float) -> str:
        page = self.page
        await page.mouse.move(horizontal, vertical)
        await page.mouse.down()
        self._invalidate_elements()
        return "Mouse button held"

    async def user_mouse_up(self) -> str:
        await self.page.mouse.up()
        self._invalidate_elements()
        return "Mouse button released"

    async def user_key(self, key: str) -> str:
        await self.page.keyboard.press(key)
        self._invalidate_elements()
        return f"Pressed {key}"

    async def user_text(self, text: str) -> str:
        await self.page.keyboard.insert_text(text)
        self._invalidate_elements()
        return "Typed text"

    async def capture_screen_frame(self, quality: int = FRAME_QUALITY) -> bytes | None:
        if not self.is_open or self._page is None:
            return None

        return await self._page.screenshot(
            type="jpeg",
            quality=quality,
            scale="css",
        )

    async def close(self) -> None:
        """Close this session's context. The browser belongs to BrowserManager."""
        if self._context is not None:
            await self._stop_trace()
            await self._context.close()
            self._context = None

        self._reset_page_state()
        self._tabs.reset()
        self._sensitive_controls = []
        self._payment_detection_result = PaymentDetectionResult()
