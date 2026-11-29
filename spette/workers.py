"""Background threads: transcription, model download and the one-time GPU library download."""

import os
import re
import time

from typing import Iterable, List, Optional

from PyQt6.QtCore import QThread, pyqtSignal

from spette.logger import get_logger

# Threads that are still busy when their owner goes away (a closed dialog, the closing window). A QThread must never
# be destroyed while it runs, so such a thread is kept here until it finishes, and the program ends without waiting.
_kept: set = set()


def keep_alive(worker: QThread) -> None:
    worker.setParent(None)
    _kept.add(worker)
    worker.finished.connect(lambda w=worker: _kept.discard(w))


def running_workers() -> List[QThread]:
    return [w for w in list(_kept) if w.isRunning()]


def stop_workers(workers: Iterable, wait_ms: int = 500) -> None:
    """Ask threads to stop and give them a moment; the ones that are still running are kept alive on their own."""
    workers = [w for w in workers if w is not None]
    for worker in workers:
        worker.requestInterruption()
    deadline = time.monotonic() + wait_ms / 1000.0
    for worker in workers:
        if worker.isRunning():
            worker.wait(max(0, int((deadline - time.monotonic()) * 1000)))
    for worker in workers:
        if worker.isRunning():
            keep_alive(worker)


class _UserMessage(Exception):
    """An error whose text can be shown to the user as is."""


# Whole words, and the graphics card first: a CUDA error can say "cannot resolve symbol", which is not a download.
_GPU_ERROR = re.compile(r"\bcuda|\bcublas|\bcudnn|out of memory")
_DOWNLOAD_ERROR = re.compile(r"connection|\bresolve\b|failed to resolve|timed out|\boffline\b|huggingface|\bssl\b|"
                             r"\bproxy\b|getaddrinfo")


def describe_error(error: Exception) -> str:
    """A short, actionable reason (the full traceback is in the log file)."""
    text = f"{type(error).__name__}: {error}".strip()
    lowered = text.lower()
    if _GPU_ERROR.search(lowered):
        return f"the graphics card could not be used ({text[:160]}). Set the compute device to CPU in Settings."
    if _DOWNLOAD_ERROR.search(lowered):
        return (f"the speech model could not be downloaded ({text[:160]}). Check the internet connection "
                "(only needed once), or choose Google in Settings.")
    return text[:240]


class TranscriptionWorker(QThread):
    """Transcribe one recording; emits the text or a readable error."""

    status = pyqtSignal(str)
    result_ready = pyqtSignal(str)
    error = pyqtSignal(str)

    def __init__(self, audio_data, provider: str, language: str, whisper_model: str = "small",
                 whisper_device: str = "auto", parent=None):
        super().__init__(parent)
        self.audio_data = audio_data
        self.provider = provider
        self.language = language
        self.whisper_model = whisper_model
        self.whisper_device = whisper_device
        self.logger = get_logger('transcription_worker')

    def run(self):
        from spette.local_stt import TranscriptionCancelled
        try:
            text = self._whisper() if self.provider == "whisper" else self._google()
            if not self.isInterruptionRequested():
                self.result_ready.emit(text)
        except TranscriptionCancelled:
            self.logger.info("Transcription cancelled")
        except _UserMessage as e:
            self.error.emit(str(e))
        except Exception as e:
            self.logger.error(f"Transcription failed: {e}", exc_info=True)
            self.error.emit(f"Transcription failed: {describe_error(e)}")

    def _google(self) -> str:
        try:
            import speech_recognition as sr
        except ImportError:
            raise _UserMessage("Speech recognition is not available in this build.")
        from spette import google_stt, keystore
        key = keystore.get()                    # read here: a keyring can take a moment to answer
        self.status.emit(f"Transcribing with Google ({self.language})"
                         + (" with your own key" if key else " with the shared free key") + "...")
        try:
            return google_stt.recognize(self.audio_data, self.language, key)
        except sr.UnknownValueError:
            raise _UserMessage("Google could not understand the audio (the connection and the key are fine).")
        except sr.RequestError as e:
            self.logger.warning(f"Google request failed: {google_stt.explain_request_error(e, key)[:200]}")
            raise _UserMessage(google_stt.explain_request_error(e, key))

    def _whisper(self) -> str:
        """Local, offline transcription (GPU when usable, otherwise CPU). The recording stays in memory: no
        temporary file that a crash or a forced exit could leave behind."""
        from spette import local_stt
        try:
            samples = local_stt.pcm16_to_whisper(self.audio_data.get_raw_data(convert_width=2),
                                                 self.audio_data.sample_rate)
            plan = local_stt.resolve_plan(self.whisper_model, self.whisper_device)
            self.status.emit(f"Transcribing locally with {plan.describe()}...")
            started = time.monotonic()
            self.logger.info(f"Local transcription started: plan={plan.model}/{plan.device}/{plan.compute_type}, "
                             f"{len(samples) / local_stt.WHISPER_RATE:.1f} s of audio")
            segments, used = local_stt.transcribe_file(
                samples, plan, language=self.language, status=self.status.emit,
                should_stop=self.isInterruptionRequested)
            elapsed = time.monotonic() - started
            self.logger.info(f"Local transcription finished in {elapsed:.1f} s on {used.device}")
            if used.device != plan.device:
                self.status.emit(f"Transcribed on the CPU in {elapsed:.0f} s (the GPU could not be used).")
            else:
                self.status.emit(f"Transcribed on the {'GPU' if used.device == 'cuda' else 'CPU'} in {elapsed:.0f} s.")
            return " ".join(seg.text for seg in segments).strip()
        except RuntimeError as e:
            raise _UserMessage(str(e))


class FileTranscriptionWorker(QThread):
    """Transcribe an audio or video file with local Whisper (Google takes at most a minute, so files never go
    there). Emits the finished text, or a readable error. The transcript is also saved to ``save_folder`` here, off
    the window's thread (a slow or unreachable folder cannot freeze the window). When the job is cancelled or
    fails, the whole 15-minute pieces already transcribed are kept and saved too, marked as incomplete."""

    status = pyqtSignal(str)
    progress = pyqtSignal(int)          # 0..100
    result_ready = pyqtSignal(str)
    error = pyqtSignal(str)
    saved = pyqtSignal(str)             # the file the transcript was saved to
    save_failed = pyqtSignal(str)       # why it could not be saved (the text is still delivered)

    def __init__(self, path: str, language: Optional[str], whisper_model: str = "small", whisper_device: str = "auto",
                 timestamps: bool = True, parent=None, save_folder: Optional[str] = None):
        # language None: Whisper detects it from the first 30 seconds of speech
        super().__init__(parent)
        self.path = path
        self.language = language
        self.whisper_model = whisper_model
        self.whisper_device = whisper_device
        self.timestamps = timestamps
        self.save_folder = save_folder
        self.logger = get_logger('file_transcription_worker')

    def run(self):
        from spette import local_stt, transcript
        name = os.path.basename(self.path)
        segments, done = [], 0.0            # what is transcribed so far, and up to where in the file
        try:
            self.status.emit(f"Reading the sound of {name}...")
            report = {}
            total = local_stt.media_duration(self.path)        # for the progress bar (0.0 when unknown)
            plan = local_stt.resolve_plan(self.whisper_model, self.whisper_device)
            self.logger.info(f"File transcription started: {os.path.splitext(name)[1]} file, {total:.0f} s, "
                             f"plan={plan.model}/{plan.device}/{plan.compute_type}")
            started = time.monotonic()
            language, duration, used = self.language, 0.0, plan
            # piece by piece: memory stays that of one piece (about 15 minutes) however long the file is
            for start, samples in local_stt.iter_file_chunks(self.path, should_stop=self.isInterruptionRequested,
                                                             report=report):
                length = len(samples) / local_stt.WHISPER_RATE
                duration = start + length
                if length < 0.3:
                    done = duration
                    continue
                where = f" at {transcript.timestamp(start)} of {transcript.timestamp(total)}" if total > \
                    local_stt.CHUNK_SECONDS else f" ({transcript.timestamp(total or length)})"
                self.status.emit(f"Transcribing {name}{where} locally with {plan.describe()}...")
                info = {}
                pieces, used = local_stt.transcribe_file(
                    samples, plan, language=language, status=self.status.emit,
                    progress=lambda share, s=start, n=length: self._progress(s + share * n, total),
                    should_stop=self.isInterruptionRequested, report=info, word_timing=True, batched=True)
                if language is None and pieces and info.get('language'):
                    language = info['language']     # detected once, from the first piece with speech, then kept
                segments += [local_stt.Segment(p.start + start, p.end + start, p.text,
                                               tuple((w, a + start, b + start) for w, a, b in p.words))
                             for p in pieces]
                done = duration                     # this piece is complete
                del samples                         # the next piece is decoded only after this one is gone
            if duration < 0.5:
                raise _UserMessage(f"{name} has no sound to transcribe.")
            elapsed = time.monotonic() - started
            self.logger.info(f"File transcription finished in {elapsed:.0f} s on {used.device}")
            if self.isInterruptionRequested():
                raise local_stt.TranscriptionCancelled()
            text = transcript.format_transcript(segments, self.timestamps)
            if not text:
                raise _UserMessage(f"No speech was found in {name}.")
            self.progress.emit(100)
            cut = bool(report.get('cut'))      # never a silently shorter transcript
            self.status.emit(f"Transcribed {name} on the {'GPU' if used.device == 'cuda' else 'CPU'} "
                             f"in {transcript.timestamp(elapsed)}."
                             + (" The end of the file is damaged and could not be read." if cut else ""))
            self._deliver(transcript.heading(self.path, duration, cut) + "\n" + text)
        except local_stt.TranscriptionCancelled:
            self.logger.info("File transcription cancelled")
            self._deliver_partial(segments, done, "cancelled")
        except local_stt.AudioFileError as e:
            self.error.emit(f"{name}: {e}")
            self._deliver_partial(segments, done, "stopped")
        except _UserMessage as e:
            self.error.emit(str(e))
        except Exception as e:
            # the error text can hold the file's path: the log gets only its kind and where it happened
            import traceback
            where = "".join(traceback.format_tb(e.__traceback__)[-3:])
            self.logger.error(f"File transcription failed: {type(e).__name__}\n{where}")
            reason = str(e)[:240] if isinstance(e, RuntimeError) else describe_error(e)
            self.error.emit(f"{name}: transcription failed: {reason}")
            self._deliver_partial(segments, done, "stopped by an error")

    def _deliver(self, text: str) -> None:
        """Save the transcript first (it then survives whatever happens to the window), then hand it over."""
        from spette import transcript
        if self.save_folder:
            try:
                path = transcript.save(text, self.path, self.save_folder)
                self.saved.emit(str(path))
            except OSError as e:
                self.logger.warning(f"A transcript could not be saved: {type(e).__name__}")
                self.save_failed.emit(type(e).__name__)
        self.result_ready.emit(text)

    def _deliver_partial(self, segments, done: float, why: str) -> None:
        """The whole pieces finished before a cancel or an error are not thrown away: kept, marked, saved."""
        from spette import transcript
        text = transcript.format_transcript(segments, self.timestamps) if segments else ""
        if text:
            note = f"{why} at {transcript.timestamp(done)}, the rest is not transcribed"
            self._deliver(transcript.heading(self.path, done, note=note) + "\n" + text)

    def _progress(self, position: float, total: float) -> None:
        if total > 0:
            self.progress.emit(int(min(position / total, 1.0) * 100))


class UpdateCheckWorker(QThread):
    """Asks GitHub whether a newer SpeTte exists for the chosen channel."""

    found = pyqtSignal(object)          # spette.updater.Release
    none = pyqtSignal()
    error = pyqtSignal(str)

    def __init__(self, channel: str, skipped: str = "", parent=None):
        super().__init__(parent)
        self.channel = channel
        self.skipped = skipped

    def run(self):
        from spette import updater
        try:
            release = updater.check(self.channel, self.skipped)
        except updater.UpdateError as e:
            self.error.emit(str(e))
            return
        except Exception as e:
            get_logger('update_check_worker').warning(f"Update check failed: {type(e).__name__}")
            self.error.emit(f"The update check failed ({type(e).__name__}).")
            return
        if release is None:
            self.none.emit()
        else:
            self.found.emit(release)


class UpdateDownloadWorker(QThread):
    """Downloads an update and checks its size and SHA-256 digest."""

    progress = pyqtSignal(int)          # 0..100
    done = pyqtSignal(object)           # pathlib.Path of the checked file
    error = pyqtSignal(str)

    def __init__(self, asset, parent=None):
        super().__init__(parent)
        self.asset = asset

    def run(self):
        from spette import updater
        try:
            path = updater.download(self.asset, progress=lambda done, total: self.progress.emit(done * 100 // total),
                                    should_stop=self.isInterruptionRequested)
            path = updater.prepare(path, updater.install_kind())     # the slow copy here, not at the restart
        except updater.UpdateError as e:
            self.error.emit(str(e))
            return
        except Exception as e:
            get_logger('update_download_worker').warning(f"Update download failed: {type(e).__name__}")
            self.error.emit(f"The update download failed ({type(e).__name__}).")
            return
        self.done.emit(path)


class CudaDownloadWorker(QThread):
    """Downloads the NVIDIA CUDA libraries for GPU transcription off the GUI thread."""

    status = pyqtSignal(str)
    done = pyqtSignal()
    error = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.logger = get_logger('cuda_download_worker')

    def run(self):
        from spette import cuda_libs, local_stt
        try:
            cuda_libs.download(progress=self.status.emit, should_stop=self.isInterruptionRequested)
            local_stt.reset_gpu_state()
            self.done.emit()
        except cuda_libs.CudaDownloadError as e:
            self.error.emit(str(e))
        except Exception as e:
            self.logger.error(f"CUDA library download failed: {e}", exc_info=True)
            self.error.emit(f"GPU library setup failed: {type(e).__name__}: {str(e)[:160]}")


class ModelDownloadWorker(QThread):
    """Downloads a Whisper model's files so the first recording does not have to wait for them. The model is not
    loaded: a download ahead of time takes no memory and no graphics card."""

    status = pyqtSignal(str)
    done = pyqtSignal()
    error = pyqtSignal(str)

    def __init__(self, model: str, device: str, parent=None):
        super().__init__(parent)
        self.model = model
        self.device = device
        self.logger = get_logger('model_download_worker')

    def run(self):
        from spette import local_stt
        try:
            plan = local_stt.resolve_plan(self.model, self.device)
            local_stt.download_model(plan.model, self.status.emit)
            self.done.emit()
        except Exception as e:
            self.logger.error(f"Model download failed: {e}", exc_info=True)
            self.error.emit(f"Model download failed: {describe_error(e)}")


class HardwareWorker(QThread):
    """Looks for an NVIDIA GPU (can take a few seconds) without freezing the window."""

    result_ready = pyqtSignal(object)   # spette.local_stt.Hardware

    def run(self):
        from spette import local_stt
        try:
            self.result_ready.emit(local_stt.detect_hardware(refresh=True))
        except Exception as e:
            get_logger('hardware_worker').warning(f"Hardware detection failed: {e}")
            self.result_ready.emit(local_stt.Hardware())
