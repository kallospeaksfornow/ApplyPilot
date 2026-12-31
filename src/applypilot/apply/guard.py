"""Switch the submit guard on (agent driving) or off (person driving).

New pages get the guard from the Playwright MCP server's --init-script. This module
handles the pages that are already open when control changes hands.
"""

import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)

GUARD_SCRIPT = Path(__file__).with_name("submit_guard.js")


def set_locked(port: int, locked: bool, attempts: int = 3) -> bool:
    """Lock or unlock submit buttons in every open page of the Chrome on this port.

    Returns:
        True if every open page was updated.
    """
    from playwright.sync_api import sync_playwright

    script = GUARD_SCRIPT.read_text(encoding="utf-8")
    flag = f"window.__applypilotGuard.locked = {str(locked).lower()};"
    for attempt in range(attempts):
        try:
            # Leaving the block disconnects. It doesn't close the person's Chrome.
            with sync_playwright() as p:
                browser = p.chromium.connect_over_cdp(f"http://localhost:{port}")
                pages = [page for ctx in browser.contexts for page in ctx.pages]
                for page in pages:
                    if page.url.startswith(("chrome://", "devtools://", "chrome-extension://")):
                        continue
                    for frame in page.frames:
                        if not frame.is_detached():
                            frame.evaluate(f"() => {{ {script}\n{flag} }}")
                if pages and not locked:
                    pages[-1].bring_to_front()
            return True
        except Exception:
            logger.debug("Could not update the submit guard", exc_info=True)
            if attempt < attempts - 1:
                time.sleep(1)
    return False
