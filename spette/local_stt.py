"""
Local (offline) speech-to-text with faster-whisper.

Nothing here talks to the network except the one-time model download from Hugging Face.
The model runs on an NVIDIA GPU when one is usable and falls back to the CPU otherwise, so
weak or missing graphics cards only make it slower, never unusable.
"""

import gc
import os
import shutil
import subprocess
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from spette.envutil import clean_environment
from spette.logger import get_logger

logger = get_logger('local_stt')


class TranscriptionCancelled(Exception):
    """Raised when the user cancels a running transcription."""


@dataclass(frozen=True)
class ModelInfo:
    key: str
    label: str
    download_mb: int
    vram_mb: int       # rough GPU memory needed (int8_float16/float16)
    note: str


MODELS: List[ModelInfo] = [
    ModelInfo('tiny', 'Tiny', 75, 1000, 'Very fast, poor with Hungarian'),
    ModelInfo('base', 'Base', 145, 1000, 'Fast, weak with Hungarian'),
    ModelInfo('small', 'Small', 480, 2000, 'Good balance, minimum for Hungarian on weak PCs'),
    ModelInfo('medium', 'Medium', 1500, 4000, 'Good quality'),
    ModelInfo('large-v3-turbo', 'Large v3 Turbo', 1600, 5000, 'Near-best quality, fast'),
    ModelInfo('large-v3', 'Large v3', 3000, 6000, 'Best quality (recommended with a 6+ GB GPU)'),
]
_MODEL_KEYS = {m.key for m in MODELS}


def model_vram_mb(name: str) -> int:
    """Rough graphics memory a model needs."""
    key = normalize_model_name(name)
    return next((m.vram_mb for m in MODELS if m.key == key), 6000)


def normalize_model_name(name: str) -> str:
    """Old settings used 'large'; map it to the current best model."""
    name = (name or 'small').strip().lower()
    if name == 'large':
        return 'large-v3'
    return name if name in _MODEL_KEYS else 'small'


def normalize_language(code: Optional[str]) -> Optional[str]:
    """'hu-HU' -> 'hu'; 'auto' or empty -> None (let Whisper detect it)."""
    if not code or code.strip().lower() == 'auto':
        return None
    return code.strip().split('-')[0].lower()


def models_dir() -> Path:
    """Where downloaded models live (SpeTte keeps its own copy, separate from other programs)."""
    from spette.paths import get_data_dir
    path = get_data_dir() / 'models' / 'whisper'
    path.mkdir(parents=True, exist_ok=True)
    return path


# --- hardware ---------------------------------------------------------------
@dataclass
class Hardware:
    gpu_name: Optional[str] = None
    vram_mb: int = 0
    cuda_available: bool = False
    cpu_threads: int = 1
    libs_missing: bool = False  # NVIDIA GPU found, but the CUDA libraries are not installed yet (Windows)

    def describe(self) -> str:
        if self.gpu_name:
            gpu = f"{self.gpu_name} ({round(self.vram_mb / 1024) or '?'} GB)"   # cards report 8188 MB for 8 GB
            if self.cuda_available:
                return gpu
            reason = "the GPU libraries are not installed yet" if self.libs_missing else "CUDA libraries missing"
            return f"{gpu}, but it cannot be used for transcription ({reason})"
        return f"No NVIDIA GPU found, using the CPU ({self.cpu_threads} threads)"


_hardware: Optional[Hardware] = None
_hardware_lock = threading.Lock()
_cuda_broken = False  # a GPU run failed in this session; stop retrying (and reloading the model) every time


def detect_hardware(refresh: bool = False) -> Hardware:
    """The hardware (found once; the first call can take seconds: nvidia-smi and the ctranslate2 import)."""
    global _hardware
    with _hardware_lock:
        if _hardware is None or refresh:
            _hardware = _detect_hardware()
        return _hardware


def cached_hardware() -> Optional[Hardware]:
    """The hardware if it has been found already, else None (never waits)."""
    return _hardware


def prefetch_hardware() -> None:
    """Find the hardware in the background, so that no recording or window has to wait for it."""
    if _hardware is None:
        threading.Thread(target=detect_hardware, daemon=True, name="hardware-prefetch").start()


def reset_gpu_state() -> None:
    """Forget a failed GPU attempt and re-detect (after the CUDA libraries were installed)."""
    global _cuda_broken
    _cuda_broken = False
    clear_cache()
    detect_hardware(refresh=True)


def gpu_libs_missing() -> bool:
    """True when an NVIDIA GPU is present but the downloadable CUDA libraries are not installed."""
    return detect_hardware().libs_missing


def _detect_hardware() -> Hardware:
    from spette import cuda_libs
    cuda_libs.register()
    hw = Hardware(cpu_threads=os.cpu_count() or 1)
    exe = shutil.which('nvidia-smi')
    if exe:
        try:
            out = subprocess.run(
                [exe, '--query-gpu=name,memory.total', '--format=csv,noheader,nounits'],
                capture_output=True, text=True, timeout=8, env=clean_environment(),
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            ).stdout.strip().splitlines()
            if out:
                name, mem = [p.strip() for p in out[0].rsplit(',', 1)]
                hw.gpu_name, hw.vram_mb = name, int(float(mem))
        except Exception as e:
            logger.debug(f"nvidia-smi failed: {e}")
    try:
        import ctranslate2
        driver_ok = ctranslate2.get_cuda_device_count() > 0
        libs_ok = not cuda_libs.supported() or cuda_libs.libs_present()
        hw.cuda_available = driver_ok and libs_ok
        hw.libs_missing = driver_ok and not libs_ok
    except Exception as e:
        logger.debug(f"ctranslate2 CUDA check failed: {e}")
    return hw


@dataclass
class Plan:
    model: str
    device: str        # 'cuda' or 'cpu'
    compute_type: str

    def describe(self) -> str:
        where = "GPU" if self.device == 'cuda' else "CPU"
        return f"{self.model} on the {where}"


def recommend(hw: Hardware) -> Plan:
    """Best model/device for this PC. Weak or missing GPUs get a smaller model on the CPU."""
    if hw.cuda_available and hw.vram_mb >= 6000:
        return Plan('large-v3', 'cuda', 'float16' if hw.vram_mb >= 8000 else 'int8_float16')
    if hw.cuda_available and hw.vram_mb >= 4000:
        return Plan('medium', 'cuda', 'int8_float16')
    if hw.cuda_available and hw.vram_mb >= 2000:
        return Plan('small', 'cuda', 'int8_float16')
    return Plan('small' if hw.cpu_threads >= 4 else 'base', 'cpu', 'int8')


def resolve_plan(model: str, device: str, hw: Optional[Hardware] = None) -> Plan:
    """Turn user choices ('auto'/'cuda'/'cpu' plus a model, or 'auto') into a concrete plan."""
    hw = hw or detect_hardware()
    model = (model or 'auto').lower()
    device = (device or 'auto').lower()
    best = recommend(hw)
    chosen_model = best.model if model == 'auto' else normalize_model_name(model)
    if device == 'cpu':
        return Plan(chosen_model, 'cpu', 'int8')
    if device in ('cuda', 'gpu') or (device == 'auto' and hw.cuda_available):
        return Plan(chosen_model, 'cuda', 'float16' if hw.vram_mb >= 8000 else 'int8_float16')
    return Plan(chosen_model, 'cpu', 'int8')


# --- model cache -------------------------------------------------------------
_cache: Dict[Tuple[str, str, str], object] = {}
_cache_lock = threading.Lock()


def is_downloaded(model: str) -> bool:
    """True when the model files are already in the local cache (so loading needs no download)."""
    try:
        for repo in models_dir().glob(f"models--*faster-whisper-{model}"):
            if any(repo.glob("snapshots/*/model.bin")):
                return True
    except OSError:
        pass
    return False


def preload(plan: Plan) -> None:
    """Load the model in the background so it is ready when the recording ends."""
    def run():
        try:
            load_model(plan)
        except Exception as e:
            logger.debug(f"Model preload failed: {e}")
    threading.Thread(target=run, daemon=True, name="stt-preload").start()


def load_model(plan: Plan, status: Optional[Callable[[str], None]] = None):
    """Load (and cache) a model. Downloads it on first use."""
    key = (plan.model, plan.device, plan.compute_type)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
        try:
            from faster_whisper import WhisperModel
        except ImportError as e:
            raise RuntimeError("faster-whisper is not installed in this build.") from e
        if status:
            if is_downloaded(plan.model):
                status(f"Loading the {plan.model} model into memory (it is already downloaded; "
                       "this takes a while only the first time after starting the app)...")
            else:
                status(f"Downloading the {plan.model} model (one time only, up to a few GB)...")
        if _cache:                  # keep one model in memory: the old one goes first, so that two never share
            _cache.clear()          # the graphics memory (which can run out and push the run onto the CPU)
            gc.collect()
        model = WhisperModel(plan.model, device=plan.device, compute_type=plan.compute_type,
                             download_root=str(models_dir()))
        _cache[key] = model
        return model


def download_model(model: str, status: Optional[Callable[[str], None]] = None) -> None:
    """Download a model's files without loading it: no memory or graphics card is used, and no lock is held, so
    nothing else waits for a download of several GB."""
    try:
        from faster_whisper import download_model as fetch
    except ImportError as e:
        raise RuntimeError("faster-whisper is not installed in this build.") from e
    model = normalize_model_name(model)
    if status:
        status(f"Downloading the {model} model (one time only, up to a few GB)...")
    fetch(model, cache_dir=str(models_dir()))


def clear_cache(blocking: bool = True) -> bool:
    """Forget the loaded model. With ``blocking=False`` it gives up at once (and returns False) while a model is
    being loaded, so the window never waits for that."""
    if not _cache_lock.acquire(blocking=blocking):
        return False
    try:
        _cache.clear()
    finally:
        _cache_lock.release()
    return True


# --- transcription -----------------------------------------------------------
@dataclass
class Segment:
    start: float
    end: float
    text: str
    words: tuple = ()      # ((text as Whisper wrote it, leading space included, start, end), ...) with word timing


WHISPER_RATE = 16000       # Whisper listens at 16 kHz, mono
def batch_size(device: str) -> int:
    """How many 30-second windows are decoded together in the batched mode (files). On the CPU only 2, so that
    progress and Cancel react within a minute or so; on a graphics card as many as its memory comfortably holds."""
    if device != 'cuda':
        return 2
    hardware = cached_hardware()
    vram = hardware.vram_mb if hardware else 0
    return 8 if vram >= 8000 else 4 if vram >= 6000 else 2
NO_SPEECH_LIMIT = 0.6      # Whisper's own estimate that a segment is not speech; above it the text is made up


def is_probably_noise(segment) -> bool:
    """On silence or background noise Whisper invents a phrase ("thank you very much"); it rates that text as
    probably-not-speech itself, so such segments are dropped."""
    return float(getattr(segment, 'no_speech_prob', 0.0) or 0.0) > NO_SPEECH_LIMIT


class AudioFileError(Exception):
    """A file that cannot be transcribed; the text can be shown to the user as is."""


CHUNK_SECONDS = 15 * 60       # a long file is transcribed in pieces of about this length: memory stays the same
CUT_SEARCH_SECONDS = 20       # a piece ends at the quietest moment of its last seconds, never inside a word
QUIET_WINDOW_SECONDS = 0.4


def _open_audio(path):
    """(container, its first audio stream), or AudioFileError with a readable reason."""
    import av
    try:
        container = av.open(str(path))
    except FileNotFoundError:
        raise AudioFileError("The file was not found.")
    except (av.error.FFmpegError, OSError, ValueError) as e:
        logger.warning(f"Cannot open a {Path(str(path)).suffix} file: {type(e).__name__}")   # no path in the log
        raise AudioFileError("SpeTte cannot read this file: it is not audio or video, or it is damaged.")
    if not container.streams.audio:
        container.close()
        raise AudioFileError("The file has no sound track.")
    return container, container.streams.audio[0]


def media_duration(path) -> float:
    """The length of a file's sound in seconds (0.0 when unknown). Recordings saved by a browser (Jitsi's WEBM)
    often state no length: then the packets are counted without decoding them, which is quick."""
    import av
    try:
        container, stream = _open_audio(path)
    except AudioFileError:
        return 0.0
    with container:
        if container.duration:
            return float(container.duration) / av.time_base
        if stream.duration and stream.time_base:
            return float(stream.duration * stream.time_base)
        end = 0.0
        try:
            for packet in container.demux(stream):
                if packet.pts is not None and packet.time_base is not None:
                    end = max(end, float((packet.pts + (packet.duration or 0)) * packet.time_base))
        except av.error.FFmpegError:
            pass
        return end


def _quiet_cut(samples, end: int, search: int) -> int:
    """Where to end a piece: the middle of the quietest short window in the ``search`` samples before ``end``."""
    import numpy as np
    window = int(QUIET_WINDOW_SECONDS * WHISPER_RATE)
    start = max(0, end - search)
    region = samples[start:end].astype(np.float32)
    if len(region) <= window:
        return end
    hop = window // 4
    energy = np.convolve(region * region, np.ones(window, dtype=np.float32), mode='valid')[::hop]
    return start + int(np.argmin(energy)) * hop + window // 2


def iter_file_chunks(path, chunk_seconds: Optional[float] = CHUNK_SECONDS,
                     should_stop: Optional[Callable[[], bool]] = None, report: Optional[dict] = None):
    """The sound of an audio or video file in pieces: yields (start in seconds, 16 kHz mono float32 samples).

    Only one piece is in memory at a time, so a file of ten hours needs no more memory than one of fifteen
    minutes. Each piece ends at the quietest moment of its last CUT_SEARCH_SECONDS; nothing is lost or repeated
    between pieces. ``chunk_seconds=None`` gives the whole file as one piece.

    Anything FFmpeg (bundled with PyAV) reads works: MP3, WAV, M4A, OGG, Opus, FLAC, and the sound of MP4, MKV,
    MOV, AVI and WEBM videos (Jitsi saves WEBM and MP4). Only the sound is decoded, never the picture. Raises
    AudioFileError with a readable reason, or TranscriptionCancelled. When a damaged file could only be read up
    to some point, what was read is given and ``report['cut']`` is set, so the caller can say so.
    """
    import av
    import numpy as np
    from av.audio.resampler import AudioResampler
    container, stream = _open_audio(path)
    size = int(chunk_seconds * WHISPER_RATE) if chunk_seconds else 0
    search = min(int(CUT_SEARCH_SECONDS * WHISPER_RATE), size // 2) if size else 0
    buffered, count, offset, anything = [], 0, 0, False

    def piece(samples):
        out = samples.astype(np.float32)
        out *= 1.0 / 32768.0                    # in place: no second full-size copy
        return offset / WHISPER_RATE, out

    with container:
        stream.thread_type = 'AUTO'
        resampler = AudioResampler(format='s16', layout='mono', rate=WHISPER_RATE)
        try:
            for frame in container.decode(stream):
                if should_stop and should_stop():
                    raise TranscriptionCancelled()
                for out in resampler.resample(frame):
                    data = out.to_ndarray().reshape(-1)
                    buffered.append(data)
                    count += len(data)
                    anything = True
                while size and count >= size:         # (a loop: one decoded block could hold several pieces)
                    samples = np.concatenate(buffered)
                    buffered = None                   # the small blocks go: only the joined copy stays
                    cut = _quiet_cut(samples, size, search)
                    start, part = piece(samples[:cut])
                    rest = samples[cut:].copy()       # not a view: the joined piece can be freed
                    del samples
                    yield start, part
                    del part
                    offset += cut
                    buffered, count = [rest], len(rest)
        except av.error.FFmpegError as e:            # a damaged end: keep what was read so far
            logger.warning(f"Decoding stopped early: {type(e).__name__}")
            if not anything:
                raise AudioFileError("SpeTte cannot read the sound of this file: it seems to be damaged.")
            if report is not None:
                report['cut'] = True
        for out in resampler.resample(None):
            buffered.append(out.to_ndarray().reshape(-1))
    if buffered:
        samples = np.concatenate(buffered)
        if len(samples):
            yield piece(samples)


def decode_file(path, should_stop: Optional[Callable[[], bool]] = None, report: Optional[dict] = None):
    """The whole sound of a file at once (16 kHz mono float32). Long files go through iter_file_chunks instead."""
    import numpy as np
    pieces = [samples for _, samples in iter_file_chunks(path, None, should_stop, report)]
    return pieces[0] if pieces else np.zeros(0, dtype=np.float32)


def _decode_audio_compat(path: str):
    """Decode without faster-whisper's decoder: faster-whisper 1.2.x calls av.open(..., metadata_errors=...),
    which PyAV 19+ rejects with a TypeError."""
    return decode_file(path)


def pcm16_to_whisper(pcm: bytes, rate: int):
    """Mono 16-bit microphone samples -> 16 kHz mono float32, in memory (the recording never touches the disk)."""
    import numpy as np
    samples = np.frombuffer(pcm[:len(pcm) // 2 * 2], dtype=np.int16)
    if not len(samples):
        return np.zeros(0, dtype=np.float32)
    if rate != WHISPER_RATE:
        import av
        from av.audio.resampler import AudioResampler
        frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format='s16', layout='mono')
        frame.sample_rate = rate
        resampler = AudioResampler(format='s16', layout='mono', rate=WHISPER_RATE)
        chunks = [out.to_ndarray().reshape(-1) for out in resampler.resample(frame)]
        chunks += [out.to_ndarray().reshape(-1) for out in resampler.resample(None)]
        samples = np.concatenate(chunks) if chunks else np.zeros(0, dtype=np.int16)
    return samples.astype(np.float32) / 32768.0


def transcribe_file(path, plan: Plan, language: Optional[str] = 'hu',
                    progress: Optional[Callable[[float], None]] = None,
                    status: Optional[Callable[[str], None]] = None,
                    should_stop: Optional[Callable[[], bool]] = None,
                    report: Optional[dict] = None, word_timing: bool = False,
                    batched: bool = False) -> Tuple[List[Segment], Plan]:
    """Transcribe an audio file (a path) or 16 kHz mono samples (a NumPy array). Returns (segments, plan used).
    ``report['language']`` gets the language Whisper used (the detected one when ``language`` is None).

    A failed GPU run is tried again on the CPU; the returned plan tells the caller what happened. The GPU is
    only given up for the session when the CPU then succeeds: an error both share (no internet for the model
    download, a damaged file) is not the graphics card's fault.
    """
    global _cuda_broken
    language = normalize_language(language)
    cpu_plan = Plan(plan.model, 'cpu', 'int8')
    attempts = [plan] if plan.device == 'cpu' else [cpu_plan] if _cuda_broken else [plan, cpu_plan]
    gpu_error: Optional[Exception] = None
    single = False                      # the batched mode ran out of graphics memory: one window at a time
    queue = list(attempts)
    while queue:
        attempt = queue.pop(0)
        try:
            model = load_model(attempt, status)
            segments: List[Segment] = []

            audio = [str(path) if isinstance(path, (str, Path)) else path]

            def start(vad: bool):
                def run():
                    if batched and vad:
                        # the speech is cut into windows at its pauses first, so that no window ends inside a
                        # word (one-window-after-another decoding can split "nehézségek" into "nehézség" + "Gek")
                        from faster_whisper import BatchedInferencePipeline
                        # (its own pause settings: a 160 ms pause is enough for a cut; 500 ms would leave
                        # long stretches without any, and those are then cut hard at 30 s)
                        return BatchedInferencePipeline(model=model).transcribe(
                            audio[0], language=language, beam_size=5, vad_filter=True,
                            word_timestamps=word_timing, batch_size=1 if single else batch_size(attempt.device))
                    return model.transcribe(
                        audio[0], language=language, beam_size=5, vad_filter=vad,
                        vad_parameters={'min_silence_duration_ms': 500} if vad else None,
                        condition_on_previous_text=False,  # avoids repeated-text loops in long recordings
                        word_timestamps=word_timing,       # timecodes from the words themselves (more exact)
                    )
                try:
                    return run()
                except TypeError as e:
                    if 'metadata_errors' not in str(e) or not isinstance(audio[0], str):
                        raise
                    logger.warning("PyAV is too new for faster-whisper's decoder; decoding the audio directly")
                    audio[0] = _decode_audio_compat(path)
                    return run()
            try:
                iterator, info = start(True)
            except Exception as vad_error:
                # the silence filter needs onnxruntime + its bundled model; speech still works without it
                logger.warning(f"Voice-activity filter unavailable ({vad_error}); transcribing without it")
                iterator, info = start(False)
            duration = max(float(getattr(info, 'duration', 0) or 0), 1.0)
            if report is not None:
                report['language'] = getattr(info, 'language', None)
            for seg in iterator:
                if should_stop and should_stop():
                    raise TranscriptionCancelled()
                text = (seg.text or '').strip()
                if text and is_probably_noise(seg):
                    logger.info("Dropped a segment that is probably not speech")
                elif text:
                    words = (getattr(seg, 'words', None) or []) if word_timing else []
                    begin, end = (words[0].start, words[-1].end) if words else (seg.start, seg.end)
                    segments.append(Segment(float(begin), float(end), text,
                                            tuple((str(w.word), float(w.start), float(w.end)) for w in words)))
                if progress:
                    progress(min(float(seg.end) / duration, 1.0))
            if gpu_error is not None:
                _cuda_broken = True             # the CPU did what the GPU could not: stop trying the GPU
                logger.warning(f"The GPU is not used for the rest of this session ({gpu_error})")
            return segments, attempt
        except TranscriptionCancelled:
            raise
        except Exception as e:
            if batched and attempt.device == 'cuda' and not single and 'out of memory' in str(e).lower():
                # several windows at once did not fit: the same card again with one at a time (the card is fine,
                # so it must not be given up for the whole session)
                single = True
                queue.insert(0, attempt)
                logger.warning("The graphics memory was too small for several windows at once; one at a time")
                if status:
                    status("The graphics card's memory was too small for the faster mode; going on more slowly...")
                continue
            if attempt.device == 'cuda' and queue:
                gpu_error = e
                logger.warning(f"GPU transcription failed ({e}); trying the CPU")
                clear_cache()
                if status:
                    status("The GPU run failed. Trying again on the CPU, which is slower...")
                continue
            if gpu_error is not None:
                logger.warning("The CPU failed as well, so the GPU was not the cause; it stays in use")
            raise
    raise RuntimeError("Transcription failed: nothing to try")
