"""Audio and video files: which ones SpeTte offers, and how their transcript is written into the text box."""

from pathlib import Path
from typing import Iterable

AUDIO_EXTENSIONS = ("mp3", "wav", "m4a", "aac", "ogg", "oga", "opus", "flac", "wma", "amr", "aiff", "aif")
VIDEO_EXTENSIONS = ("mp4", "webm", "mkv", "mov", "avi", "wmv", "m4v", "mpg", "mpeg", "3gp", "ts")
MEDIA_EXTENSIONS = frozenset(AUDIO_EXTENSIONS + VIDEO_EXTENSIONS)
PARAGRAPH_PAUSE = 2.0      # seconds of silence that start a new paragraph (without timestamps)


def file_filter() -> str:
    """The choices of the open-file dialog."""
    def patterns(exts):
        return " ".join(f"*.{e}" for e in exts)
    return (f"Audio and video ({patterns(AUDIO_EXTENSIONS + VIDEO_EXTENSIONS)});;"
            f"Audio ({patterns(AUDIO_EXTENSIONS)});;"
            f"Video, e.g. Jitsi recordings ({patterns(VIDEO_EXTENSIONS)});;"
            "All files (*)")


def is_media_file(path) -> bool:
    """True for a file whose name says audio or video (dropped files are checked with this)."""
    return Path(str(path)).suffix.lower().lstrip(".") in MEDIA_EXTENSIONS


def timestamp(seconds: float) -> str:
    """75.4 -> '00:01:15'."""
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def format_transcript(segments: Iterable, timestamps: bool = True) -> str:
    """With timestamps: one line per segment, '[00:01:15] text'. Without: paragraphs, a new one after a pause."""
    segments = [s for s in segments if (s.text or "").strip()]
    if timestamps:
        return "\n".join(f"[{timestamp(s.start)}] {s.text.strip()}" for s in segments)
    paragraphs, current, last_end = [], [], None
    for s in segments:
        if current and last_end is not None and s.start - last_end >= PARAGRAPH_PAUSE:
            paragraphs.append(" ".join(current))
            current = []
        current.append(s.text.strip())
        last_end = s.end
    if current:
        paragraphs.append(" ".join(current))
    return "\n\n".join(paragraphs)


def heading(path, duration: float, cut: bool = False) -> str:
    """The line above a file's transcript: its name and length (and a warning when its end could not be read)."""
    note = "; damaged, the rest could not be read" if cut else ""
    return f"--- {Path(str(path)).name} ({timestamp(duration)}{note}) ---"
