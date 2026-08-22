"""Pydantic return types for the structured tools.

FastMCP turns these into an automatic JSON outputSchema (including
maxItems on lists) and carries the validated object back as
structuredContent. Caps are structural and live in output_config;
whether something was cut is recorded on the payload itself, never
silent.
"""

from typing import Literal

from pydantic import BaseModel, Field

import output_config as cfg

SectionName = Literal["transcript", "caption", "slides", "vision", "translation"]

# Sections get_post can report on. `segments` is tracked separately
# because its availability has three states (present / none / pre-dates
# segment storage), expressed through notes rather than a bool.
_SECTION_FIELDS = ("caption", "transcript", "slides", "vision")


class SectionAvailability(BaseModel):
    caption: bool = False
    transcript: bool = False
    slides: bool = False
    vision: bool = False
    translation: bool = Field(
        default=False,
        description="Grok translation, x.com posts only.",
    )
    segments: bool = Field(
        default=False,
        description=(
            "False also covers posts ingested before segment storage "
            "existed; notes explains which case applies."
        ),
    )


class TruncatedField(BaseModel):
    """One capped field, where it was cut, and what returns the rest."""

    field: str
    reason: str
    full_via: str = Field(description="Exact tool call that returns the rest.")


class PostBrief(BaseModel):
    """Capped overview of one post. The default first call."""

    url: str
    code: str = ""
    source: str = ""
    creator: str = ""
    posted_at: str | None = None
    media_type: int | None = None
    slide_count: int | None = None
    summary: str = ""
    summary_confidence: Literal["high", "low"] = "low"
    key_points: list[str] = Field(default_factory=list, max_length=cfg.KEY_POINTS_MAX)
    quotes: list[str] = Field(
        default_factory=list,
        max_length=cfg.QUOTES_MAX,
        description="Verbatim excerpts from the transcript or caption.",
    )
    tags: list[str] = Field(default_factory=list)
    available: SectionAvailability = Field(default_factory=SectionAvailability)
    truncated: list[TruncatedField] = Field(
        default_factory=list,
        description="Fields cut by caps; each names the tool returning the rest.",
    )
    notes: list[str] = Field(
        default_factory=list,
        description="Plain statements about missing content.",
    )


class Section(BaseModel):
    """One full verbatim section of a post. Never summarized or capped."""

    url: str
    section: SectionName
    text: str
    available: bool
    note: str = ""


class Slide(BaseModel):
    """One carousel slide (or video cover): alt text, OCR, vision pass."""

    url: str
    # No ge=1 here on purpose: an agent will pass 0 or negatives, and the
    # tool answers with available=false instead of a validation traceback.
    index: int = Field(description="1-based slide number.")
    slide_count: int
    alt: str = ""
    ocr: str = ""
    vision: str = ""
    available: bool
    note: str = ""


class SpeechSegment(BaseModel):
    start: float = Field(description="Seconds from the start of the audio.")
    end: float
    text: str


class Segments(BaseModel):
    """Timestamped speech segments for one video post."""

    url: str
    count: int
    segments: list[SpeechSegment]
    available: bool
    note: str = ""
