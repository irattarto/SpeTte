"""Audio and video files: which ones SpeTte offers, how their transcript is written into the text box, how it is
recognised there later, and how it is saved to a file."""

import re
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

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


SENTENCE_ENDS = (".", "?", "!", "…", "。", "？", "！")      # the last three: Japanese and Chinese
COMMAS = (",", ";", ":", "、", "，", "；")
# a word ending with a full stop that is not a sentence end: titles and common abbreviations (English, German,
# Hungarian, Spanish...); single letters ("z. B.", "J. K. Rowling") and ordinals ("2024.") are handled apart.
# Words that often end a sentence ("etc.", "stb.", "usw.", "No.") are left out on purpose.
ABBREVIATIONS = frozenset({
    "dr", "prof", "mr", "mrs", "ms", "jr", "sr", "st", "vs", "approx", "dept", "fig",
    "bzw", "ca", "ggf", "evtl", "inkl", "nr", "vgl", "bspw", "hr", "fr",
    "pl", "kb", "ill", "ún", "vö", "ld", "sz", "id", "ifj", "özv", "ny", "u",
    "sra", "srta", "dra", "ud", "uds", "pág",
})
LONG_LINE = 12.0           # a long sentence: a new line at the next comma after this many seconds
LONGEST_LINE = 25.0        # ... and at the latest after this many (lines stay readable, like subtitles)
LONG_CHARS = 160           # the same in characters, for fast speakers: a new line at a comma after this many
LONGEST_CHARS = 280        # ... and before a word that would make the line longer than this
_ORDINAL = re.compile(r"^\d+\.$")          # "2024." "29." (Hungarian dates and ordinals): not a sentence end
_CLOSERS = "\"'»”’)]"
_OPENERS = "\"'«„“‘([–-¿¡「『"                # also Spanish ¿ ¡ and Japanese quotes


def _words(segments) -> list:
    """All words in order as (text, start, end); a word's text keeps Whisper's leading space, which a piece of a
    word continuing the previous one does not have. A segment without word timing counts as one word."""
    words = []
    for s in segments:
        if getattr(s, "words", ()):
            words.extend(s.words)
        elif (s.text or "").strip():
            words.append((" " + s.text.strip(), s.start, s.end))
    return words


def _uncased(char: str) -> bool:
    """A letter of a script without capitals or spaces between words (Chinese, Japanese)."""
    return char.isalpha() and not char.isupper() and not char.islower()


def _ends_sentence(word: str) -> bool:
    bare = word.strip().rstrip(_CLOSERS)
    if not bare.endswith(SENTENCE_ENDS) or _ORDINAL.match(bare):
        return False
    if bare.endswith("."):
        stem = bare[:-1]
        if (len(stem) == 1 and stem.isalpha()) or stem.lower() in ABBREVIATIONS:
            return False                             # "z.", "J.", "Dr.", "pl.": the sentence goes on
    return True


def _starts_sentence(word: str) -> bool:
    first = word.strip().lstrip(_OPENERS)[:1]
    return first.isupper() or first.isdigit() or _uncased(first)


def _lines(words, pause: float, by_sentence: bool) -> list:
    """[(start, text)]: a new line after a pause, and (by_sentence) where a sentence ends."""
    lines, current, line_start, prev, chars = [], [], 0.0, None, 0
    for text, start, end in words:
        if current and prev is not None:
            prev_text, prev_end = prev
            length = start - line_start
            comma = prev_text.rstrip().endswith(COMMAS)
            # never between a word and its continuation (no leading space); in Chinese and Japanese, which have
            # no spaces, any character boundary will do
            new_word = text[:1].isspace() or _uncased(text[:1])
            if (start - prev_end >= pause
                    # a sentence end followed by a capital. A full stop before a lowercase word is not a line
                    # break: in real Hungarian recordings that full stop is Whisper's mistake inside a sentence
                    # ("a válasza. arra, hogy" for "a válasza arra, hogy"); long lines are cut at commas instead
                    or (by_sentence and _ends_sentence(prev_text) and _starts_sentence(text))
                    or (by_sentence and comma and (length >= LONG_LINE or chars >= LONG_CHARS))
                    or (by_sentence and new_word and (length >= LONGEST_LINE
                                                      or chars + len(text) > LONGEST_CHARS))):
                lines.append((line_start, "".join(current).strip()))
                current, chars = [], 0
        if not current:
            line_start = start
        current.append(text)
        chars += len(text)
        prev = (text, end)
    if current:
        lines.append((line_start, "".join(current).strip()))
    return [(start, text) for start, text in lines if text]


def format_transcript(segments: Iterable, timestamps: bool = True) -> str:
    """With timestamps: one line per sentence (also a new line after a pause), '[00:01:15] text', timed by its
    first word. Without: paragraphs, a new one after a pause. Lines are rebuilt from the words, so a sentence that
    Whisper split in two is one line again, and a piece of a word is joined to the word it continues."""
    words = _words(segments)
    if timestamps:
        return "\n".join(f"[{timestamp(start)}] {text}" for start, text in _lines(words, PARAGRAPH_PAUSE, True))
    return "\n\n".join(text for _, text in _lines(words, PARAGRAPH_PAUSE, False))


def heading(path, duration: float, cut: bool = False, note: str = "") -> str:
    """The line above a file's transcript: its name and length, and a warning when it is not complete (its end
    could not be read, or the transcription stopped)."""
    notes = (["damaged, the rest could not be read"] if cut else []) + ([note] if note else [])
    extra = "".join(f"; {n}" for n in notes)
    return f"--- {Path(str(path)).name} ({timestamp(duration)}{extra}) ---"


# a heading as heading() writes it, on a line of its own
_HEADING = re.compile(r"^--- .+ \(\d\d:\d\d:\d\d(?:;[^)]*)?\) ---$", re.MULTILINE)


def holds_transcript(text: str) -> bool:
    """True when the text contains a file transcript (its heading line). Also after Clear text and Ctrl+Z."""
    return bool(_HEADING.search(text or ""))


_UNSAFE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')


def save(text: str, source, folder, now: Optional[datetime] = None) -> Path:
    """Save a file's transcript as '<source name> - transcript <date> <time>.txt' (UTF-8) in ``folder``, which is
    created when missing. An existing file is never overwritten: ' (2)', ' (3)'... is added. Raises OSError."""
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    stem = _UNSAFE.sub("_", Path(str(source)).stem).strip(" .") or "recording"
    base = f"{stem[:100]} - transcript {(now or datetime.now()).strftime('%Y-%m-%d %H-%M')}"
    target, number = folder / f"{base}.txt", 2
    while True:
        try:
            with open(target, "x", encoding="utf-8", newline="") as out:     # "x": never replaces a file
                out.write(text if text.endswith("\n") else text + "\n")
            return target
        except FileExistsError:
            target, number = folder / f"{base} ({number}).txt", number + 1
