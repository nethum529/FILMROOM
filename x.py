"""X (Twitter) support.

Skeleton only. Extraction lands in a later ticket.
"""

from urllib.parse import urlparse

import cookies

_HOSTS = ("x.com", "twitter.com")


def is_x_url(url: str) -> bool:
    host = urlparse(url).netloc.lower().split(":", 1)[0]
    return any(
        host == h or host.endswith("." + h)
        for h in _HOSTS
    )


def get_cookies() -> list[dict]:
    """X session cookies from the resolved browser profile."""
    return cookies.get_cookies_for_domain("x.com")
