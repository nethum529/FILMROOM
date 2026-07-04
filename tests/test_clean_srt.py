import server


def test_clean_srt_removes_indices_and_timestamps():
    raw = """
1
00:00:00,000 --> 00:00:01,000
First line

2
00:00:01,000 --> 00:00:02,000
Second line
"""

    assert server._clean_srt(raw) == "First line Second line"


def test_clean_srt_deduplicates_rolling_captions():
    raw = (
        "We're no strangers to We're no strangers to love. "
        "You know the rules and so do I."
    )

    result = server._clean_srt(raw)

    assert "We're no strangers to love." in result
    assert result.count("We're no strangers to") == 1


def test_clean_srt_keeps_non_overlapping_repeated_words():
    raw = "very very clear instructions with real real emphasis"

    assert server._clean_srt(raw) == raw


def test_clean_srt_returns_empty_string_for_empty_input():
    assert server._clean_srt("") == ""
