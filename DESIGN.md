# reel-watcher Design Notes

The MCP server in this repo is for AI agents only. It ships no human-facing UI.

A React + Vite static transcript wiki used to live here. It was removed:
the `wiki/` app, `BRAND_GUIDELINES.md`, `wiki_export.py`, and the old
`build_wiki` tool are gone, along with the design-system spec that
described them (this file replaces that document).

If a human-facing viewer is ever wanted again, build it as a separate
project that reads the same sqlite cache (`cache.cache_path()`), not as
part of this server.
