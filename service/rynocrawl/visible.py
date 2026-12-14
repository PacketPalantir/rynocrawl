"""What the service reads of a rendered page: its HTML, as the browser holds it
once the load is done.
"""


async def page_html(page):
    """The page's HTML as the browser holds it now."""
    return await page.content()
