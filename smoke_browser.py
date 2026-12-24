"""Offline browser packaging smoke test. No app startup or external-site access.
Run with the pinned project dependencies and the image's browser cache environment.
"""
import asyncio
from camoufox.pkgman import camoufox_path, launch_path
from playwright.async_api import async_playwright


async def run():
    executable = launch_path(browser_path=camoufox_path(download_if_missing=False))
    async with async_playwright() as playwright:
        browser = await playwright.firefox.launch(
            executable_path=executable, headless=True, timeout=30000
        )
        try:
            page = await browser.new_page()
            await page.route('**/*', lambda route: route.abort())
            await page.set_content(
                '<html><head><title>Packaging smoke test</title></head>'
                '<body><h1>Local page only</h1></body></html>'
            )
            assert await page.title() == 'Packaging smoke test'
            assert await page.locator('h1').inner_text() == 'Local page only'
            print('PASS: actual browser launched; local HTML title and DOM verified.')
            print('No external site navigation or solve requests performed.')
        finally:
            await browser.close()


if __name__ == '__main__':
    asyncio.run(asyncio.wait_for(run(), timeout=50))
