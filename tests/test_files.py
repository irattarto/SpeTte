"""Transcribing audio and video files: decoding real files of several formats, the text, the window's queue."""

import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from spette import local_stt, transcript
from spette.local_stt import AudioFileError, Segment


def make_media(path, acodec="pcm_s16le", vcodec=None, rate=48000, seconds=1.0):
    """A small real file: a 440 Hz tone (stereo), and black frames when a video codec is given."""
    av = pytest.importorskip("av")
    try:
        with av.open(str(path), "w") as out:
            video = None
            if vcodec:
                video = out.add_stream(vcodec, rate=10)
                video.width, video.height, video.pix_fmt = 64, 48, "yuv420p"
            if acodec:
                audio = out.add_stream(acodec, rate=rate, layout="stereo")
                tone = (np.sin(2 * np.pi * 440 * np.arange(int(rate * seconds)) / rate) * 8000).astype(np.int16)
                frame = av.AudioFrame.from_ndarray(np.repeat(tone, 2).reshape(1, -1), format="s16", layout="stereo")
                frame.sample_rate = rate
                for packet in list(audio.encode(frame)) + list(audio.encode(None)):
                    out.mux(packet)
            if video:
                for i in range(int(10 * seconds)):
                    image = av.VideoFrame.from_ndarray(np.zeros((48, 64, 3), np.uint8), format="rgb24")
                    image.pts = i
                    for packet in video.encode(image):
                        out.mux(packet)
                for packet in video.encode(None):
                    out.mux(packet)
    except av.error.FFmpegError as e:            # an encoder this PyAV build does not have
        pytest.skip(f"cannot write {path.name} here: {e}")
    return path


@pytest.mark.parametrize("name,acodec,vcodec", [
    ("meeting.webm", "libopus", "libvpx"),       # Jitsi: recording saved in the browser
    ("meeting.mp4", "aac", "mpeg4"),             # Jitsi server recordings, phones
    ("voice.m4a", "aac", None),
    ("voice.mp3", "libmp3lame", None),
    ("voice.ogg", "libopus", None),
    ("voice.wav", "pcm_s16le", None),
])
def test_audio_and_video_formats_decode_to_16_khz_mono(tmp_path, name, acodec, vcodec):
    path = make_media(tmp_path / name, acodec, vcodec, rate=48000, seconds=1.0)
    samples = local_stt.decode_file(path)
    assert samples.dtype == np.float32 and samples.ndim == 1
    assert abs(len(samples) - 16000) < 1200                     # one second (encoders add a little padding)
    assert 0.1 < np.abs(samples).max() < 0.5                     # the tone, not silence


def test_a_video_without_sound_is_explained(tmp_path):
    path = make_media(tmp_path / "screen.webm", None, "libvpx")
    with pytest.raises(AudioFileError, match="no sound track"):
        local_stt.decode_file(path)


def test_files_that_are_not_media_or_missing_are_explained(tmp_path):
    fake = tmp_path / "notes.mp4"
    fake.write_text("not a video")
    with pytest.raises(AudioFileError, match="cannot read"):
        local_stt.decode_file(fake)
    with pytest.raises(AudioFileError, match="not found"):
        local_stt.decode_file(tmp_path / "gone.mp3")


def test_decoding_can_be_cancelled(tmp_path):
    path = make_media(tmp_path / "long.wav", seconds=2.0)
    with pytest.raises(local_stt.TranscriptionCancelled):
        local_stt.decode_file(path, should_stop=lambda: True)


# --- the text -----------------------------------------------------------------------------------------------
SEGMENTS = [Segment(0.0, 2.0, " Good morning."), Segment(2.2, 4.0, "Shall we start?"),
            Segment(9.0, 11.0, "Yes."), Segment(3725.0, 3727.0, "Bye.")]


def test_transcript_with_timestamps():
    assert transcript.format_transcript(SEGMENTS, timestamps=True).splitlines() == [
        "[00:00:00] Good morning.", "[00:00:02] Shall we start?", "[00:00:09] Yes.", "[01:02:05] Bye."]


def test_transcript_as_paragraphs_breaks_at_pauses():
    assert transcript.format_transcript(SEGMENTS, timestamps=False) == \
        "Good morning. Shall we start?\n\nYes.\n\nBye."


def test_file_names_and_the_open_dialog():
    for name in ("a.webm", "B.MP4", "c.m4a", "d.opus", "e.mkv", "f.wav"):
        assert transcript.is_media_file(name), name
    assert not transcript.is_media_file("photo.webp") and not transcript.is_media_file("notes.txt")
    assert "*.webm" in transcript.file_filter() and "Jitsi" in transcript.file_filter()
    assert transcript.heading("C:/rec/meeting.webm", 3725) == "--- meeting.webm (01:02:05) ---"


# --- the worker -----------------------------------------------------------------------------------------------
def _run(worker):
    results, errors = [], []
    worker.result_ready.connect(results.append)
    worker.error.connect(errors.append)
    worker.run()
    return results, errors


@pytest.fixture
def fake_whisper(monkeypatch):
    seen = {}
    monkeypatch.setattr(local_stt, "resolve_plan", lambda model, device: local_stt.Plan("small", "cpu", "int8"))

    def transcribe(audio, plan, progress=None, **kwargs):
        seen["audio"] = audio
        if progress:
            progress(0.5)
        return seen.get("segments", SEGMENTS[:2]), plan
    monkeypatch.setattr(local_stt, "transcribe_file", transcribe)
    return seen


def test_a_file_becomes_a_headed_transcript(app, tmp_path, fake_whisper):
    from spette.workers import FileTranscriptionWorker
    path = make_media(tmp_path / "meeting.webm", "libopus", "libvpx", seconds=2.0)
    worker = FileTranscriptionWorker(str(path), "hu-HU", timestamps=True)
    progress = []
    worker.progress.connect(progress.append)
    results, errors = _run(worker)
    assert errors == [] and results == ["--- meeting.webm (00:00:02) ---\n[00:00:00] Good morning.\n"
                                        "[00:00:02] Shall we start?"]
    assert isinstance(fake_whisper["audio"], np.ndarray) and progress[-1] == 100
    assert any(45 <= p <= 55 for p in progress)      # halfway (the stated length includes encoder padding)


def test_a_file_without_speech_or_sound_gives_a_reason(app, tmp_path, fake_whisper):
    from spette.workers import FileTranscriptionWorker
    fake_whisper["segments"] = []
    results, errors = _run(FileTranscriptionWorker(str(make_media(tmp_path / "hum.wav")), "en-US"))
    assert results == [] and "No speech was found in hum.wav" in errors[0]
    results, errors = _run(FileTranscriptionWorker(str(make_media(tmp_path / "screen.webm", None, "libvpx")),
                                                   "en-US"))
    assert results == [] and errors == ["screen.webm: The file has no sound track."]


def test_files_go_to_whisper_even_when_google_is_chosen(app, settings, monkeypatch):
    from spette import workers
    from spette.main_window import MainWindow
    created = []
    monkeypatch.setattr(workers, "FileTranscriptionWorker", lambda *a, **k: created.append(a) or FakeWorker())
    settings.stt.provider = "google"
    window = MainWindow(settings)
    window.transcribe_files(["a.mp3"])
    assert created and created[0][0] == "a.mp3"


# --- the window -------------------------------------------------------------------------------------------------
class FakeWorker:
    """Records connections; ``finish`` plays a run that ends with the given text."""

    def __init__(self):
        self.slots = {}
        self.interrupted = False
        for name in ("status", "progress", "result_ready", "error", "finished"):
            setattr(self, name, SimpleNamespace(connect=lambda slot, n=name: self.slots.setdefault(n, slot)))

    def start(self):
        pass

    def requestInterruption(self):
        self.interrupted = True

    def isInterruptionRequested(self):
        return self.interrupted

    def isRunning(self):
        return False

    def deleteLater(self):
        pass

    def finish(self, text=None, error=None):
        if text:
            self.slots["result_ready"](text)
        if error:
            self.slots["error"](error)
        self.slots["finished"]()


@pytest.fixture
def window(app, settings, monkeypatch):
    from spette import workers
    from spette.main_window import MainWindow
    made = []

    def factory(path, *args, **kwargs):
        worker = FakeWorker()
        worker.path = path
        made.append(worker)
        return worker
    monkeypatch.setattr(workers, "FileTranscriptionWorker", factory)
    w = MainWindow(settings)
    w.made = made
    return w


def test_files_are_done_one_after_another(window):
    window.transcribe_files(["one.mp3", "two.webm"])
    assert [w.path for w in window.made] == ["one.mp3"] and window._busy
    assert window.record_button.text() == "✖ Cancel" and window.record_button.isEnabled()
    assert not window.progress_bar.isHidden() and window.file_button.isEnabled()      # more can be queued
    window.made[0].finish("--- one.mp3 ---\nfirst")
    assert [w.path for w in window.made] == ["one.mp3", "two.webm"]
    window.made[1].finish(error="two.webm: The file has no sound track.")
    assert not window._busy and window.progress_bar.isHidden() and window.record_button.text() == "🎤 Record"
    assert window.text_edit.toPlainText() == "--- one.mp3 ---\nfirst\n"
    assert "no sound track" in window.statusBar().currentMessage()


def test_the_recording_shortcut_never_cancels_a_file(window):
    window.transcribe_files(["long-meeting.mp4"])
    window._on_hotkey("toggle")
    window._on_hotkey("start")
    assert not window.made[0].interrupted and not window._recording
    assert "file is being transcribed" in window.statusBar().currentMessage()


def test_cancel_asks_first_and_drops_the_queue(window, monkeypatch):
    from spette import main_window
    answers = [main_window.QMessageBox.StandardButton.No, main_window.QMessageBox.StandardButton.Yes]
    monkeypatch.setattr(main_window.QMessageBox, "question", lambda *a, **k: answers.pop(0))
    window.transcribe_files(["a.mp3", "b.mp3"])
    window.toggle_recording()                         # the Cancel button, answered No
    assert not window.made[0].interrupted
    window.toggle_recording()                         # answered Yes
    assert window.made[0].interrupted and window._file_queue == []
    window.made[0].finish()
    assert len(window.made) == 1 and not window._busy and "cancelled" in window.statusBar().currentMessage()


def test_cancel_still_works_when_the_next_file_started_during_the_question(window, monkeypatch):
    from spette import main_window

    def answer(*args, **kwargs):
        window.made[0].finish("--- a.mp3 ---\ntext")    # meanwhile the first file ends and the second starts
        return main_window.QMessageBox.StandardButton.Yes
    monkeypatch.setattr(main_window.QMessageBox, "question", answer)
    window.transcribe_files(["a.mp3", "b.mp3", "c.mp3"])
    window.toggle_recording()
    assert window.made[1].interrupted and window._file_queue == []      # b is cancelled, c never starts
    window.made[1].finish()
    assert len(window.made) == 2 and not window._busy


def test_unexpected_errors_name_the_file_and_keep_the_path_out_of_the_log(app, tmp_path, monkeypatch, caplog):
    from spette.workers import FileTranscriptionWorker
    secret = tmp_path / "Secret Meeting.wav"
    make_media(secret)
    monkeypatch.setattr(local_stt, "resolve_plan", lambda model, device: local_stt.Plan("small", "cpu", "int8"))

    def boom(*args, **kwargs):
        raise PermissionError(f"[Errno 13] Permission denied: '{secret}'")
    monkeypatch.setattr(local_stt, "transcribe_file", boom)
    results, errors = _run(FileTranscriptionWorker(str(secret), "en-US"))
    assert results == [] and errors[0].startswith("Secret Meeting.wav: transcription failed")
    assert "Secret Meeting" not in caplog.text and "PermissionError" in caplog.text


def test_no_files_during_a_recording(window):
    window._recording = True
    window.transcribe_files(["a.mp3"])
    assert window.made == [] and "Finish the current recording" in window.statusBar().currentMessage()


def test_dropped_media_files_are_transcribed_and_other_drops_are_left_alone(window):
    from PyQt6.QtCore import QEvent, QMimeData, QPoint, QPointF, Qt, QUrl
    from PyQt6.QtGui import QDragEnterEvent, QDropEvent

    folder = Path(tempfile.gettempdir()) / "rec"                 # a real absolute path on Windows and Linux

    def local(name):
        return QUrl.fromLocalFile(str(folder / name)).toLocalFile()

    def mime(*names):
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(folder / n)) for n in names])
        return data
    viewport = window.text_edit.viewport()
    text_only = mime("notes.txt")                                  # kept: the events do not own their data
    enter = QDragEnterEvent(QPoint(5, 5), Qt.DropAction.CopyAction, text_only, Qt.MouseButton.NoButton,
                            Qt.KeyboardModifier.NoModifier)
    assert not window.eventFilter(viewport, enter)                # not audio or video: the text box handles it
    files = mime("meeting.webm", "photo.webp", "talk.mp4")
    drop = QDropEvent(QPointF(5, 5), Qt.DropAction.CopyAction, files, Qt.MouseButton.NoButton,
                      Qt.KeyboardModifier.NoModifier, QEvent.Type.Drop)
    assert window.eventFilter(viewport, drop)
    assert [w.path for w in window.made] == [local("meeting.webm")] and window._file_queue == [local("talk.mp4")]


def test_the_timestamp_choice_is_saved(app, settings):
    from spette.settings_dialog import SettingsDialog
    dialog = SettingsDialog(settings, microphones=[], detect_hardware=False)
    assert dialog.file_timestamps_check.isChecked()
    dialog.file_timestamps_check.setChecked(False)
    dialog.accept()
    settings.load()
    assert settings.stt.file_timestamps is False


def test_a_damaged_end_is_reported_not_hidden(app, tmp_path, fake_whisper):
    from spette.workers import FileTranscriptionWorker
    path = make_media(tmp_path / "cut.mp3", "libmp3lame", seconds=3.0)
    data = path.read_bytes()
    path.write_bytes(data[:len(data) * 2 // 3] + bytes(range(256)) * 40)     # the end replaced by rubbish
    report = {}
    samples = local_stt.decode_file(path, report=report)
    assert len(samples) > 8000                                               # what could be read is kept
    results, errors = _run(FileTranscriptionWorker(str(path), "en-US"))
    if report.get("cut"):                                                    # FFmpeg noticed the damage
        assert "damaged, the rest could not be read" in results[0]
    else:                                                                    # or skipped the rubbish quietly
        assert results and errors == []


def test_the_heading_warns_about_a_cut_file():
    assert transcript.heading("a.webm", 65, cut=True) == "--- a.webm (00:01:05; damaged, the rest could not be read) ---"


def test_a_second_file_dialog_does_not_open_on_top_of_the_first(window, monkeypatch):
    from spette import main_window
    opened = []

    def dialog(*args, **kwargs):
        opened.append(True)
        window.choose_files()                          # the tray's Transcribe file... while the dialog is open
        return [], ""
    monkeypatch.setattr(main_window.QFileDialog, "getOpenFileNames", dialog)
    window.choose_files()
    assert opened == [True] and not window._choosing_files


def test_files_detect_their_language_unless_asked_otherwise(app, settings, monkeypatch):
    from spette import workers
    from spette.main_window import MainWindow
    languages = []

    def factory(path, language, *args, **kwargs):
        languages.append(language)
        return FakeWorker()
    monkeypatch.setattr(workers, "FileTranscriptionWorker", factory)
    window = MainWindow(settings)
    window.transcribe_files(["english-meeting.webm"])                # default: detect it
    window._file_worker.finish()
    settings.stt.file_language = "same"
    window.transcribe_files(["dictation.mp3"])
    assert languages == [None, "hu-HU"]


def test_detection_reaches_whisper(app, tmp_path, fake_whisper, monkeypatch):
    from spette.workers import FileTranscriptionWorker
    seen = {}
    real = local_stt.transcribe_file

    def spy(audio, plan, language="unset", **kwargs):
        seen["language"] = language
        return real(audio, plan, language=language, **kwargs)
    monkeypatch.setattr(local_stt, "transcribe_file", spy)
    _run(FileTranscriptionWorker(str(make_media(tmp_path / "a.wav")), None))
    assert seen["language"] is None and local_stt.normalize_language(None) is None


# --- long files: piece by piece ------------------------------------------------------------------------------------
def make_gapped_wav(path, seconds, gaps):
    """A tone with silent gaps (start, end in seconds), as a 16 kHz WAV."""
    import wave
    rate = 16000
    t = np.arange(int(rate * seconds)) / rate
    signal = np.sin(2 * np.pi * 300 * t) * 8000
    for start, end in gaps:
        signal[int(start * rate):int(end * rate)] = 0
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate)
        w.writeframes(signal.astype(np.int16).tobytes())
    return path


def test_pieces_cover_the_whole_file_and_end_in_quiet_moments(tmp_path):
    path = make_gapped_wav(tmp_path / "talk.wav", 7.0, gaps=[(1.45, 1.75), (3.2, 3.5)])
    pieces = list(local_stt.iter_file_chunks(path, chunk_seconds=2))       # search window: the last second
    starts = [start for start, _ in pieces]
    assert 1.45 < starts[1] < 1.75 and 3.2 < starts[2] < 3.5                 # cut in the silences, not in the tone
    joined = np.concatenate([samples for _, samples in pieces])
    whole = local_stt.decode_file(path)
    assert len(joined) == len(whole) and np.array_equal(joined, whole)      # nothing lost, nothing twice
    for (start, samples), (next_start, _) in zip(pieces, pieces[1:]):
        assert abs(start + len(samples) / 16000 - next_start) < 1e-9


def test_the_stated_length_of_a_file(tmp_path):
    assert abs(local_stt.media_duration(make_gapped_wav(tmp_path / "a.wav", 3.0, [])) - 3.0) < 0.05
    assert abs(local_stt.media_duration(make_media(tmp_path / "jitsi.webm", "libopus", "libvpx", seconds=2.0))
               - 2.0) < 0.2
    assert local_stt.media_duration(tmp_path / "missing.mp3") == 0.0


def test_a_long_file_is_transcribed_in_pieces_with_continuous_times_and_one_language(app, tmp_path, monkeypatch):
    from spette.workers import FileTranscriptionWorker
    path = make_gapped_wav(tmp_path / "meeting.wav", 7.0, gaps=[(1.45, 1.75), (3.2, 3.5), (5.1, 5.4)])
    real = local_stt.iter_file_chunks
    monkeypatch.setattr(local_stt, "iter_file_chunks", lambda p, **kw: real(p, chunk_seconds=2, **kw))
    monkeypatch.setattr(local_stt, "resolve_plan", lambda model, device: local_stt.Plan("small", "cpu", "int8"))
    calls = []

    def transcribe(samples, plan, language=None, report=None, progress=None, **kwargs):
        calls.append(language)
        if len(calls) == 1:                                      # the first piece: no speech, no language yet
            report["language"] = "ja"
            return [], plan
        report["language"] = language or "en"
        if progress:
            progress(1.0)
        return [Segment(0.1, 0.5, f"piece {len(calls)}")], plan
    monkeypatch.setattr(local_stt, "transcribe_file", transcribe)
    worker = FileTranscriptionWorker(str(path), None, timestamps=True)
    progress = []
    worker.progress.connect(progress.append)
    results, errors = _run(worker)
    assert errors == [] and len(calls) == 4
    assert calls == [None, None, "en", "en"]                     # detected from the first piece with speech, kept
    lines = results[0].splitlines()
    assert lines[0] == "--- meeting.wav (00:00:07) ---"
    assert [line.split("]")[0] for line in lines[1:]] == ["[00:00:01", "[00:00:03", "[00:00:05"]   # offsets added
    assert progress == sorted(progress) and progress[-1] == 100
