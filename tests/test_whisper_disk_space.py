import subprocess
import sys
from collections import namedtuple
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

import server

DiskUsage = namedtuple("DiskUsage", "total used free")


def _completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(
        args=["yt-dlp"],
        returncode=returncode,
        stdout=stdout,
        stderr=stderr,
    )


def _disk_usage(free_gb):
    return DiskUsage(total=10_000_000_000, used=0, free=int(free_gb * 1e9))


def test_get_video_transcript_reports_low_disk_before_loading_whisper(tmp_path):
    audio_file = tmp_path / "audio.mp3"
    audio_file.write_text("audio")

    with (
        patch("server.subprocess.run", side_effect=[_completed(), _completed()]),
        patch("server.glob.glob", side_effect=[[], [str(audio_file)]]),
        patch("server._whisper_cache_dir", return_value=str(tmp_path / "hf" / "hub")),
        patch("server._whisper_model_is_cached", return_value=False),
        patch("server.shutil.disk_usage", return_value=_disk_usage(0.1)),
        patch.object(server, "_WHISPER_MODEL", "base"),
    ):
        with pytest.raises(RuntimeError) as exc:
            server._get_video_transcript("https://example.com/video", "en", str(tmp_path))

    message = str(exc.value)
    assert "Insufficient disk space for Whisper model download" in message
    assert "model='base'" in message
    assert "need at least 0.35GB" in message
    assert "have 0.10GB free" in message


def test_cached_whisper_model_skips_disk_check_and_transcribes(tmp_path):
    audio_file = tmp_path / "audio.mp3"
    audio_file.write_text("audio")

    whisper_model = Mock()
    whisper_model.transcribe.return_value = (
        [SimpleNamespace(text=" hello "), SimpleNamespace(text="world ")],
        None,
    )
    whisper_cls = Mock(return_value=whisper_model)

    with (
        patch("server.subprocess.run", side_effect=[_completed(), _completed()]),
        patch("server.glob.glob", side_effect=[[], [str(audio_file)]]),
        patch("server._whisper_cache_dir", return_value=str(tmp_path / "hf" / "hub")),
        patch("server._whisper_model_is_cached", return_value=True),
        patch("server.shutil.disk_usage") as disk_usage,
        patch.object(server, "_WHISPER_MODEL", "base"),
        patch.dict(
            sys.modules,
            {"faster_whisper": SimpleNamespace(WhisperModel=whisper_cls)},
        ),
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://example.com/video", "en", str(tmp_path)
        )

    assert transcript == "hello world"
    assert is_carousel is False
    disk_usage.assert_not_called()
    whisper_cls.assert_called_once_with(
        "base", device=server._DEVICE, compute_type=server._COMPUTE_TYPE
    )
    whisper_model.transcribe.assert_called_once_with(str(audio_file), language="en")


def test_missing_audio_file_returns_without_checking_disk(tmp_path):
    with (
        patch("server.subprocess.run", side_effect=[_completed(), _completed()]),
        patch("server.glob.glob", side_effect=[[], []]),
        patch("server.shutil.disk_usage") as disk_usage,
    ):
        transcript, is_carousel = server._get_video_transcript(
            "https://example.com/video", "en", str(tmp_path)
        )

    assert (transcript, is_carousel) == ("", False)
    disk_usage.assert_not_called()


def test_whisper_disk_check_allows_exact_required_space(tmp_path):
    cache_dir = tmp_path / "hf" / "hub"

    with (
        patch("server._whisper_cache_dir", return_value=str(cache_dir)),
        patch("server._whisper_model_is_cached", return_value=False),
        patch("server.shutil.disk_usage", return_value=_disk_usage(0.35)),
    ):
        server._ensure_whisper_model_available("base")


def test_whisper_disk_check_uses_default_size_for_unknown_model(tmp_path):
    cache_dir = tmp_path / "hf" / "hub"

    with (
        patch("server._whisper_cache_dir", return_value=str(cache_dir)),
        patch("server._whisper_model_is_cached", return_value=False),
        patch("server.shutil.disk_usage", return_value=_disk_usage(0.69)),
    ):
        with pytest.raises(RuntimeError) as exc:
            server._ensure_whisper_model_available("custom-model")

    assert "model='custom-model'" in str(exc.value)
    assert "need at least 0.70GB" in str(exc.value)


def test_whisper_model_cache_detection_finds_huggingface_snapshot(tmp_path):
    snapshot_file = (
        tmp_path
        / "models--Systran--faster-whisper-base"
        / "snapshots"
        / "abc123"
        / "model.bin"
    )
    snapshot_file.parent.mkdir(parents=True)
    snapshot_file.write_text("cached")

    assert server._whisper_model_is_cached("base", str(tmp_path)) is True


def test_whisper_cache_dir_honors_huggingface_environment(monkeypatch, tmp_path):
    monkeypatch.setenv("HF_HUB_CACHE", str(tmp_path / "hub-cache"))

    assert server._whisper_cache_dir() == str(tmp_path / "hub-cache")

    monkeypatch.delenv("HF_HUB_CACHE")
    monkeypatch.setenv("HF_HOME", str(tmp_path / "hf-home"))

    assert server._whisper_cache_dir() == str(tmp_path / "hf-home" / "hub")
