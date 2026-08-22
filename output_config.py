"""Size budgets for structured tool output.

Every number that controls how much a tool returns lives here, so tuning
a budget is changing one number (or setting its env var), never editing
functions. Env vars are read once at import; restart the server after a
change.
"""

import os


def _budget(env_var: str, default: int) -> int:
    try:
        value = int(os.environ[env_var])
    except (KeyError, TypeError, ValueError):
        return default
    return value if value > 0 else default


# get_post summary text cap (~100 words)
SUMMARY_MAX_CHARS = _budget("FILMROOM_SUMMARY_MAX_CHARS", 600)
# get_post key_points list cap
KEY_POINTS_MAX = _budget("FILMROOM_KEY_POINTS_MAX", 5)
# get_post quotes list cap
QUOTES_MAX = _budget("FILMROOM_QUOTES_MAX", 3)
# search_cache snippet cap per result
SEARCH_SNIPPET_MAX_CHARS = _budget("FILMROOM_SEARCH_SNIPPET_MAX_CHARS", 200)
