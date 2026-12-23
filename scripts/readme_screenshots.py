"""Take the README's pictures from a running scratch instance (invented mail only).

    python scripts/scratch-instance.py start --rich --home /var/tmp/mf-scratch
    python scripts/readme_screenshots.py "$(python scripts/scratch-instance.py url --home /var/tmp/mf-scratch)" \\
        docs/screenshots/readme

Writes today, reader-light, send-confirm, keys and phone-today as PNG. Look at every picture at full size
before you commit it. Never point this at a mailbox of your own. Needs Playwright with Chromium.
"""

from __future__ import annotations

import sys
from urllib.parse import urlsplit

from playwright.sync_api import Page, sync_playwright


def _open(page: Page, sender: str) -> None:
    page.locator(".bb-row", has_text=sender).first.click(position={"x": 150, "y": 40})
    page.locator("[data-testid=reader-reply]").first.wait_for(timeout=15000)
    page.mouse.move(1300, 880)  # no row under the pointer
    page.evaluate("window.scrollTo(0, 0)")
    page.wait_for_timeout(1200)


def main(url: str, out: str) -> None:
    parts = urlsplit(url)
    if parts.hostname not in {"127.0.0.1", "localhost"}:
        sys.exit("only a scratch instance on this machine")
    base = f"{parts.scheme}://{parts.netloc}"
    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
        page = ctx.new_page()
        page.goto(url)
        page.goto(base + "/")
        page.locator(".bb-row").first.wait_for(timeout=20000)
        page.wait_for_timeout(2500)
        _open(page, "Alex Rivera")
        page.screenshot(path=f"{out}/today.png")

        page.locator("[data-testid=reader-reply]").first.click()
        page.wait_for_timeout(1500)
        page.locator("[data-testid=reader-editor] textarea:not([readonly])").first.fill(
            "Hi Alex,\n\nThe storage room works. Please move the door to the left wall.\n\nBest,\nSam")
        page.wait_for_timeout(800)
        page.locator("[data-testid=editor-send]").first.click()
        page.locator("[data-testid=presend-send]").wait_for(timeout=15000)
        page.wait_for_timeout(1500)
        page.screenshot(path=f"{out}/send-confirm.png")

        page.goto(base + "/settings/keys")
        page.wait_for_timeout(2500)
        page.screenshot(path=f"{out}/keys.png")

        phone = browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=2,
                                    storage_state=ctx.storage_state()).new_page()
        phone.goto(base + "/")
        phone.locator(".bb-row").first.wait_for(timeout=20000)
        phone.wait_for_timeout(2500)
        phone.screenshot(path=f"{out}/phone-today.png")

        page.goto(base + "/")
        page.locator("select").first.select_option("paper")
        page.wait_for_timeout(1000)
        page.goto(base + "/")
        page.locator(".bb-row").first.wait_for(timeout=20000)
        page.wait_for_timeout(1500)
        _open(page, "Casey Lin")
        page.screenshot(path=f"{out}/reader-light.png")
        browser.close()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    main(sys.argv[1], sys.argv[2])
