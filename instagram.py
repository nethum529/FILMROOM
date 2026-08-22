"""Instagram scraping helpers backed by browser session cookies."""

import cookies


def get_instagram_cookies() -> list[dict]:
    """Instagram session cookies, or RuntimeError without a live login."""
    cookies.require_instagram_session()
    return cookies.get_cookies_for_domain("instagram.com")


def get_carousel_image_urls(url: str) -> list[str]:
    """Image URLs of an Instagram carousel post."""
    from scrapling.fetchers import DynamicFetcher

    page = DynamicFetcher.fetch(
        url,
        headless=True,
        network_idle=True,
        cookies=get_instagram_cookies(),
        timeout=20000,
    )
    imgs = page.css('img[src*="t51.82787-15"]::attr(src)').getall()
    return list(dict.fromkeys(imgs))


def list_collection(url: str) -> list[str]:
    """Post and reel links from an Instagram saved collection page."""
    from scrapling.fetchers import DynamicFetcher

    page = DynamicFetcher.fetch(
        url,
        headless=True,
        network_idle=True,
        cookies=get_instagram_cookies(),
        timeout=20000,
    )
    links = page.css('a[href*="/p/"]::attr(href)').getall()
    links += page.css('a[href*="/reel/"]::attr(href)').getall()
    seen: set[str] = set()
    result: list[str] = []
    for link in links:
        full = "https://www.instagram.com" + link if link.startswith("/") else link
        if full not in seen:
            seen.add(full)
            result.append(full)
    return result
