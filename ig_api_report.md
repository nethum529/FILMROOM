# Instagram Private Web API (`api/v1`) — Investigation Report

*Filmroom research · read-only probes · 2026-08-21 · session cloned from `test_api2.py` · ~11 API calls total, 2–3s spacing, zero 429s/challenges*

## 1. Endpoint table

All endpoints are GET on `https://www.instagram.com`, return `application/json` with `"status": "ok"`.

| # | Purpose | URL | Key params | Pagination | Notes |
|---|---------|-----|------------|------------|-------|
| 1 | Posts in one saved folder | `/api/v1/feed/collection/<collection_id>/posts/` | `max_id=<next_max_id>` | `more_available` bool + opaque `next_max_id`, ~12 items/page | Confirmed working; collection id is the numeric string from the folder's web URL |
| 2 | All saved posts (no folder) | `/api/v1/feed/saved/posts/` | `max_id` | same shape as #1 | Same item schema |
| 3 | **List all saved folders** | `/api/v1/collections/list/` | `max_id` | `next_max_id` + `more_available`, 20/page | Returns name, id, count, cover. Powers "index my folder called X" |
| 4 | Single post detail | `/api/v1/media/<pk>/info/` | none | n/a (`items[0]` is the media object) | Needs numeric `pk`; shortcode form returns 400. **Richer than feed**: carousel children include `accessibility_caption` here |
| 5 | oembed (`api.instagram.com/oembed/`) | — | — | — | Dead: returns an HTML page, not JSON. Don't bother |

### Auth / headers (exactly as in `test_api2.py`)
- Cookies from Zen browser profile (`browser_cookie3.firefox`, domain `instagram.com`) — `sessionid` + friends carry auth.
- Headers: Firefox UA, `x-ig-app-id: 936619743392459`, `x-csrftoken: <csrftoken cookie>`, `x-requested-with: XMLHttpRequest`, `Sec-Fetch-Dest: empty`, `Sec-Fetch-Mode: cors`, `Sec-Fetch-Site: same-origin`.
- CDN media URLs (video/audio/image/SRT) are pre-signed and need **no cookies or headers** — plain `requests` works.

### Shortcode ↔ pk conversion (offline, no API call)
Verified correct on 5/5 samples:
```python
ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
def code_to_pk(code):            # "BaAaAaAaAaA" -> 3963817986500087847
    pk = 0
    for c in code:
        pk = pk * 64 + ALPHABET.index(c)
    return pk
```
So a pasted post URL `instagram.com/p/<code>/` or `/reel/<code>/` converts locally, then hits endpoint #4 and gets the identical JSON path as the feed.

## 2. Annotated example item (reel, trimmed)

One entry of `items[]` from endpoint #1. Item wrapper is `{"media": {...}}`; everything below is inside `media`. URLs trimmed — all carry signed tokens and expire (`oe=` param, ~days).

```jsonc
{
  "pk": 3963817986500087847,              // numeric id; use for /media/<pk>/info/
  "id": "3963817986500087847_42073857273",// pk + author pk
  "code": "BaAaAaAaAaA",                  // shortcode -> instagram.com/reel/BaAaAaAaAaA/
  "taken_at": 1786744033,                 // unix ts posted
  "media_type": 2,                        // 1=image, 2=video/reel, 8=carousel
  "product_type": "clips",                // "clips"=reel; "carousel_container" for type 8
  "original_width": 720, "original_height": 1280,
  "video_duration": 26.515,               // seconds
  "has_audio": true,

  "user": { "username": "testuser_seven", "full_name": "...", "pk": ..., 
            "is_verified": true, "is_private": false },

  "caption": { "text": "Am I missing anything this time?\n\n#ai #claude ...",
               "created_at": ..., "user": { "username": "..." } },

  // engagement
  "like_count": 1909, "comment_count": 27,
  "play_count": 68931, "ig_play_count": 68931,   // reels: play_count; no view_count on these items
  "media_repost_count": 66,

  // which saved folders contain this post (great for reverse lookup)
  "saved_collection_ids": ["17900000000000001"],

  // cover/thumbnail images, multiple sizes, best last candidate = highest res
  "image_versions2": {
    "candidates": [ { "url": "https://scontent-...cdninstagram.com/v/t51.82787-15/77269...jpg?...&oe=6A8EA9C0",
                      "width": 720, "height": 1280 }, /* ...12 more sizes down to 150px */ ],
    "additional_candidates": { "first_frame": { "url": "...", "width": 640 } },
    "scrubber_spritesheet_info_candidates":
      { "default": { "sprite_urls": ["..."], "video_length": 26.516 } } // filmstrip preview!
  },

  // DIRECT DOWNLOADS — progressive MP4 with audio muxed in
  "video_versions": [ { "url": "https://scontent-dfw5-1.cdninstagram.com/o1/v/t2/f2/m86/AQPQklw…hro.mp4?…&oe=6A8AE97F",
                        "width": 720, "height": 1280, "bandwidth": 1051269,
                        "type": 101 } /* 101/102/103 = same file */ ],
  "is_dash_eligible": 1,
  "video_dash_manifest": "<MPD>…</MPD>",  // full DASH manifest: separate video-only & audio-only tracks

  // AUDIO-ONLY direct URL (the reel's sound), ~263KB vs 3.5MB video
  "clips_metadata": {
    "audio_type": "original_sounds",      // or "licensed_music"
    "music_canonical_id": "18465810703112913",
    "original_sound_info": {              // when audio_type == original_sounds
      "audio_asset_id": 37730758963235230,
      "duration_in_ms": 26000,
      "original_audio_title": "Original audio",
      "ig_artist": { "username": "testuser_seven" },
      "progressive_download_url": "https://scontent-….fbcdn.net/o1/v/t2/f2/m86/AQNrCouy…VM.mp4?…",
      "dash_manifest": "<MPD> audio-only </MPD>" },
    "music_info": null                    // populated when audio_type == licensed_music
                                          // (observed fields thin in sample: music_canonical_id)
  },

  // AUTO-CAPTIONS — only present sometimes (~1 of 12 sampled reels)
  "video_subtitles_locale": "en_US",
  "video_subtitles_uri": "https://scontent-….cdninstagram.com/v/t39.36743-6/77380…n.srt?…",

  // localization hints
  "original_lang_for_translations": "en",

  "locations": [],                        // location empty on all sampled items
  "lat": null, "lng": null,               // (present on carousel container; null here too)

  "preview_comments": [], "comment_inform_treatment": { },
  "client_cache_key": "Mzk2Mzgx…=.3"
}
```

### Carousel variant (`media_type: 8`)
`product_type: "carousel_container"`; children live in `media["carousel_media"][]`, each child:
own `pk`, `taken_at`, `media_type: 1`, `image_versions2.candidates` (13 sizes). Children have **no** `accessibility_caption` in the feed response — see §4.

## 3. Direct download test (skip yt-dlp?)

HEAD + Range-tested against CDN, no cookies sent:

| Asset | Result | Size | Notes |
|-------|--------|------|-------|
| `video_versions[0].url` | `200` `video/mp4` | 3.49 MB | `accept-ranges: bytes`; Range GET → `206`, correct `content-range`. Progressive MP4 with audio muxed |
| `clips_metadata.original_sound_info.progressive_download_url` | `200` `video/mp4` | **263 KB** | Audio-only track — ideal for Whisper input |
| `video_subtitles_uri` (.srt) | `200` `text/srt` | 772 B | Real auto-caption transcript, e.g. *"Add HSTS, add CSRF tokens, reset sessions on password change…"* |

**Verdict: yes.** For saved-feed ingestion the JSON alone yields downloadable video/audio/subtitles with plain HTTP GETs. Caveats:
- URLs are signed and expire (`oe=` timestamp, order of days) — download promptly after fetching JSON, or re-fetch on 403.
- Only one resolution observed per reel in `video_versions` (720p here); DASH manifest has more variants if ever needed.

## 4. Free transcription / OCR material in the JSON

| Field | Where | What it gives | Coverage in sample |
|-------|-------|---------------|--------------------|
| `video_subtitles_uri` (+ `.video_subtitles_locale`) | video items | Full SRT transcript of the reel audio (IG speech recognition). Downloadable directly. **Eliminates Whisper for those reels** | 1 / 12 reels |
| `accessibility_caption` | carousel children — but **only via `/api/v1/media/<pk>/info/`, not the feed** | Machine alt text: *"Photo by Early Startup Days on July 19, 2026. May be an image of screen and text"* | 12 / 12 children of sampled carousel via media/info; absent in feed response for same post |
| `caption.text` | all items | Author caption w/ hashtags | 12 / 12 |
| OCR-style transcript fields | — | None exist (`ocr*`, `transcript*` keys absent) | — |

Alt text is descriptive, not verbatim — it names object types ("screen", "blueprint", "crossword") but does not transcribe slide content. Useful as a cheap first-pass summary/keyword source; real OCR still needed for dense slides.

## 5. Recommendations for Filmroom

**Use this API as the primary ingestion path:**
1. `collections/list/` (paginate `max_id`) → folder picker ("index my folder called X" = name→id match).
2. `feed/collection/<id>/posts/?max_id=` → walk all items; store pk, code, taken_at, caption, user, counts, `saved_collection_ids`.
3. Download straight from JSON: `video_versions[0].url` (mp4), `progressive_download_url` (small audio-only for transcription input), cover from `image_versions2`. No yt-dlp in the happy path.
4. Transcripts: try `video_subtitles_uri` SRT first (free, timestamped); fall back to Whisper on the 263 KB audio-only file.
5. Carousels: fetch `/api/v1/media/<pk>/info/` once per carousel to harvest per-slide `accessibility_caption`; run OCR only on slides where alt text is too vague or when slide text matters.

**Keep yt-dlp for:** reels missing `video_versions` or with expired URLs at download time, edge cases (geo/private oddities), and any future non-feed sources. It stays a fallback, not the main path.

**Keep scrapling/browser for:** cookie/session refresh and challenge recovery — the API path dies the moment `sessionid` expires; that's the one thing it can't self-heal. Also useful as a cross-check if a response schema shifts.

**Ops notes:** keep ≥2s spacing (no 429 observed at ~11 calls / ~10 min); treat `next_max_id` as opaque; re-fetch JSON if CDN URLs 403; `media_type`: 1=image, 2=video/reel, 8=carousel; location fields exist but were null on every sampled item — don't rely on them.



