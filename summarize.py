"""Summary generation at ingest, via the local claude CLI.

Same OAuth trick as vision.py: the user is logged into Claude Code, so
`claude -p` with the prompt on STDIN costs no API key or credits. The
prompt MUST go through stdin — variadic flags like --allowedTools
swallow a bare prompt argument that follows them (lesson from vision.py).

Contract with ingest:
- summarize_cached_post(url) NEVER raises; any failure degrades to the
  extractive fallback with confidence 'low'.
- Results are memoized in summaries.json next to the cache database,
  keyed on a hash of the post content, so an unchanged post is never
  summarized twice even across forced re-ingests.
- The generated summary is stored on the row via cache.update_summary.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess

import cache
import output_config as cfg

DEFAULT_TIMEOUT = 180.0

SUMMARY_PROMPT = """Summarize this social media post for an archive. \
Write so someone can decide whether to open the full post.

CAPTION:
{caption}

TRANSCRIPT:
{transcript}

ON-SCREEN TEXT AND IMAGE DESCRIPTIONS:
{vision}

Return ONLY a JSON object, nothing before or after it:
{{
  "summary": "what the post actually says, under {summary_max} characters",
  "key_points": ["up to {key_points_max} specific facts, steps or claims"],
  "quotes": ["up to {quotes_max} short VERBATIM excerpts copied exactly \
from the transcript or caption"]
}}
"""


def _cache_path() -> str:
    root = os.environ.get(
        "REEL_WATCHER_CACHE",
        os.path.expanduser("~/.cache/reel-watcher/transcripts.db"),
    )
    return os.path.join(os.path.dirname(root), "summaries.json")


def _load_cache() -> dict:
    try:
        with open(_cache_path(), encoding="utf-8") as handle:
            return json.load(handle)
    except Exception:
        return {}


def _save_cache(store: dict) -> None:
    path = _cache_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(store, handle)
        os.replace(tmp, path)
    except OSError:
        pass


def content_hash(caption: str, transcript: str, vision: str) -> str:
    return hashlib.sha256(
        "\x1f".join((caption or "", transcript or "", vision or "")).encode()
    ).hexdigest()


def _timeout() -> float:
    try:
        return float(os.environ.get("FILMROOM_SUMMARY_TIMEOUT", DEFAULT_TIMEOUT))
    except ValueError:
        return DEFAULT_TIMEOUT


def cli_enabled() -> bool:
    return os.environ.get("FILMROOM_SUMMARY_CLI", "1") not in ("0", "false", "off")


# ---------------------------------------------------------------------------
# claude CLI call (prompt via stdin)
# ---------------------------------------------------------------------------

def _run_cli(prompt: str) -> str:
    cmd = ["claude", "-p"]
    model = os.environ.get("FILMROOM_SUMMARY_MODEL", "")
    if model:
        cmd += ["--model", model]
    result = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        timeout=_timeout(),
    )
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        raise RuntimeError(f"claude CLI failed: {stderr[:300]}")
    return result.stdout.strip()


def _extract_json(text: str) -> dict | None:
    """Parse the JSON object out of a reply that may have prose or fences."""
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    candidate = fenced.group(1) if fenced else text
    start, end = candidate.find("{"), candidate.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        parsed = json.loads(candidate[start : end + 1])
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _strings(value) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _fit_sentence(text: str, limit: int) -> str:
    """Cut to limit chars without splitting mid-sentence when possible."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    match = list(re.finditer(r"[.!?] ", cut))
    if match and match[-1].end() > limit * 0.5:
        return cut[: match[-1].end()].strip()
    return cut.strip()


# ---------------------------------------------------------------------------
# Extractive fallback (confidence low)
# ---------------------------------------------------------------------------

def extractive_summary(caption: str, transcript: str, vision: str) -> dict:
    """First-sentence fallback. Never raises, needs no external tool."""
    source = ""
    for part in (transcript, caption, vision):
        cleaned = re.sub(r"^\[(low confidence|music|no speech)[^\]]*\]\s*", "",
                         (part or "").strip())
        if cleaned.strip():
            source = cleaned.strip()
            break

    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", source) if s.strip()]
    if not sentences and source:
        sentences = [source]

    summary_parts: list[str] = []
    for sentence in sentences:
        candidate = " ".join([*summary_parts, sentence])
        if len(candidate) > cfg.SUMMARY_MAX_CHARS and summary_parts:
            break
        summary_parts.append(sentence)
        if len(" ".join(summary_parts)) >= cfg.SUMMARY_MAX_CHARS:
            break
    summary = _fit_sentence(" ".join(summary_parts), cfg.SUMMARY_MAX_CHARS)

    key_points = [
        _fit_sentence(s, 200) for s in sentences[: cfg.KEY_POINTS_MAX]
    ]
    quotes = [
        s for s in (_fit_sentence(x, 300) for x in sentences)
        if s
    ][: cfg.QUOTES_MAX]
    return {"summary": summary, "key_points": key_points, "quotes": quotes}


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def summarize_content(
    caption: str,
    transcript: str,
    vision: str = "",
    use_cache: bool = True,
) -> tuple[dict, str]:
    """(result, confidence). Never raises.

    confidence 'high' means a claude CLI summary; 'low' means the
    extractive fallback was used (CLI missing, failed, timed out, or
    returned unparseable output).
    """
    digest = content_hash(caption, transcript, vision)
    if use_cache:
        cached = _load_cache().get(digest)
        if cached:
            stored = {k: v for k, v in cached.items() if k != "confidence"}
            return stored, cached.get("confidence", "high")

    inputs = (caption or "") + (transcript or "") + (vision or "")
    if not inputs.strip():
        return {"summary": "", "key_points": [], "quotes": []}, "low"

    result: dict | None = None
    if cli_enabled() and shutil.which("claude"):
        prompt = SUMMARY_PROMPT.format(
            caption=(caption or "(none)").strip(),
            transcript=(transcript or "(none)").strip(),
            vision=(vision or "(none)").strip(),
            summary_max=cfg.SUMMARY_MAX_CHARS,
            key_points_max=cfg.KEY_POINTS_MAX,
            quotes_max=cfg.QUOTES_MAX,
        )
        try:
            parsed = _extract_json(_run_cli(prompt))
            if parsed and isinstance(parsed.get("summary"), str):
                result = {
                    "summary": _fit_sentence(
                        parsed["summary"].strip(), cfg.SUMMARY_MAX_CHARS
                    ),
                    "key_points": _strings(parsed.get("key_points"))
                    [: cfg.KEY_POINTS_MAX],
                    "quotes": _strings(parsed.get("quotes"))[: cfg.QUOTES_MAX],
                }
        except Exception:
            result = None

    if result is None or not result["summary"].strip():
        result = extractive_summary(caption, transcript, vision)
        confidence = "low"
    else:
        confidence = "high"

    # Quotes must be verbatim: drop any that are not exact substrings.
    haystack = "\n".join(x for x in (transcript, caption, vision) if x)
    result["quotes"] = [
        q for q in result["quotes"] if q and q in haystack
    ][: cfg.QUOTES_MAX]

    if use_cache:
        store = _load_cache()
        store[digest] = {**result, "confidence": confidence}
        _save_cache(store)
    return result, confidence


def summarize_cached_post(url: str, force: bool = False) -> bool:
    """Generate and store the summary for one cached post. Never raises.

    Skips silently when the stored summary already matches the current
    content hash (an unchanged post is never summarized twice).
    Returns True when the row carries a usable summary afterwards.
    """
    try:
        post = cache.cache_get(url)
        if post is None:
            return False
        digest = content_hash(post.get("caption") or "",
                              post.get("transcript") or "",
                              post.get("vision") or "")
        if (not force and post.get("confidence")
                and post.get("summary_hash") == digest):
            return True
        result, confidence = summarize_content(
            post.get("caption") or "",
            post.get("transcript") or "",
            post.get("vision") or "",
        )
        cache.update_summary(
            url,
            summary=result["summary"],
            key_points=result["key_points"],
            quotes=result["quotes"],
            confidence=confidence,
            summary_hash=digest,
        )
        return bool(result["summary"].strip())
    except Exception:
        return False
