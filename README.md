# reel-watcher

An MCP server that turns your Instagram saved posts and X bookmarks into
text an agent can search. Agent only. There is no UI.

## Pipeline

```
Instagram saved folder, or X bookmarks
      |  fetched through the private web APIs
      |  (cookies from your logged in browser)
      +-- audio --> Whisper on GPU --> transcript
      +-- images --> tesseract OCR, then a vision
      |              pass over the local claude CLI
      v
SQLite at ~/.cache/reel-watcher/transcripts.db
      |
      v
search: FTS5 keyword plus bge-small-en-v1.5 vectors,
merged by reciprocal rank fusion
      |
      v
your agent over MCP
```

Whisper uses CUDA libraries from the installed nvidia pip wheels. Set
REEL_WATCHER_CACHE to store the database somewhere else.

## Install

```bash
git clone https://github.com/nethum529/reel-watcher
cd reel-watcher
pip install -e ".[semantic,cuda]"
sudo apt install tesseract-ocr ffmpeg
```

## Setup

Log into instagram.com and x.com in a Firefox family browser. Zen works.
The server reads that profile's session cookies. No API keys.

The vision pass runs the local claude CLI. Be logged into Claude Code on
the same machine.

Register the server:

```bash
claude mcp add reel-watcher python /path/to/reel-watcher/server.py
```

## Tools

| Tool | Purpose |
|---|---|
| get_transcript | Text of one post URL: caption, transcript, slide text. |
| get_transcripts_from_page | Text for a saved folder, profile, or playlist. |
| list_saved_folders | Instagram saved folders with names, ids, and counts. |
| index_saved_folder | Index one folder, or "all" for the whole library. |
| list_x_bookmark_folders | X bookmark folders, if the account has them. |
| index_x_bookmarks | Index all X bookmarks, or one folder by name. |
| run_vision_pass | Describe post images with the local claude CLI. |
| search_cache | Keyword, semantic, or hybrid; a folder name narrows results. |
| get_post | Full cached record for one URL found by search_cache. |
| reindex_search | Rebuild keyword and vector indexes after new posts arrive. |
| health_check | Report on ffmpeg, tesseract, CUDA, cookies, and the database. |

index_saved_folder("all") keeps every post's folder ids, so
search_cache can filter by saved folder across the whole library.

## Known limits

- X bookmark folders are often not available. The API returns an
  authorization error for them. In that case index_x_bookmarks indexes
  all bookmarks instead and says so.
- Audio source separation was tested and dropped. Separating vocals from
  music never improved a single transcript, so there is no second pass.
