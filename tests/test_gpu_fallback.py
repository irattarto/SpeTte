"""The GPU -> CPU fallback, model memory, downloads and the in-memory recording (no real model is loaded)."""

import threading
from types import SimpleNamespace

import numpy as np
import pytest

from spette import local_stt
from spette.local_stt import Plan


class FakeModel:
    """Stands in for WhisperModel: raises the given error, or yields the given texts."""

    def __init__(self, error=None, texts=("hello",)):
        self.error, self.texts = error, texts

    def transcribe(self, audio, **kwargs):
        if self.error:
            raise self.error
        segments = [SimpleNamespace(start=i, end=i + 1, text=t, no_speech_prob=0.0) for i, t in enumerate(self.texts)]
        return iter(segments), SimpleNamespace(duration=len(segments))


@pytest.fixture
def gpu_plan(monkeypatch):
    monkeypatch.setattr(local_stt, "_cuda_broken", False)
    return Plan("small", "cuda", "int8_float16")


def _models(monkeypatch, by_device):
    loaded = []

    def load(plan, status=None):
        loaded.append(plan.device)
        return by_device[plan.device]
    monkeypatch.setattr(local_stt, "load_model", load)
    return loaded


def _silence():
    return np.zeros(16000, np.float32)


def test_a_gpu_failure_falls_back_to_the_cpu_and_gives_up_the_gpu(monkeypatch, gpu_plan):
    loaded = _models(monkeypatch, {"cuda": FakeModel(RuntimeError("CUDA failed: cublas64_12.dll not found")),
                                   "cpu": FakeModel()})
    segments, used = local_stt.transcribe_file(_silence(), gpu_plan, "en")
    assert [s.text for s in segments] == ["hello"] and used.device == "cpu" and loaded == ["cuda", "cpu"]
    assert local_stt._cuda_broken                          # the next recording goes straight to the CPU
    local_stt.transcribe_file(_silence(), gpu_plan, "en")
    assert loaded == ["cuda", "cpu", "cpu"]


def test_an_error_the_cpu_shares_keeps_the_gpu(monkeypatch, gpu_plan):
    offline = OSError("connection to huggingface.co failed")
    loaded = _models(monkeypatch, {"cuda": FakeModel(offline), "cpu": FakeModel(offline)})
    with pytest.raises(OSError):
        local_stt.transcribe_file(_silence(), gpu_plan, "en")
    assert loaded == ["cuda", "cpu"] and not local_stt._cuda_broken   # back online, the GPU is used again


def test_a_cpu_plan_is_not_retried(monkeypatch):
    loaded = _models(monkeypatch, {"cpu": FakeModel(ValueError("bad audio"))})
    with pytest.raises(ValueError):
        local_stt.transcribe_file(_silence(), Plan("small", "cpu", "int8"), "en")
    assert loaded == ["cpu"]


def test_cancelling_is_not_taken_for_a_gpu_failure(monkeypatch, gpu_plan):
    loaded = _models(monkeypatch, {"cuda": FakeModel(texts=("a", "b")), "cpu": FakeModel()})
    with pytest.raises(local_stt.TranscriptionCancelled):
        local_stt.transcribe_file(_silence(), gpu_plan, "en", should_stop=lambda: True)
    assert loaded == ["cuda"] and not local_stt._cuda_broken


def test_the_old_model_is_released_before_a_new_one_loads(monkeypatch):
    import faster_whisper
    seen = []

    class Whisper:
        def __init__(self, name, **kwargs):
            seen.append((name, dict(local_stt._cache)))
    monkeypatch.setattr(faster_whisper, "WhisperModel", Whisper)
    local_stt.clear_cache()
    try:
        local_stt.load_model(Plan("small", "cpu", "int8"))
        local_stt.load_model(Plan("medium", "cpu", "int8"))
        assert seen[1] == ("medium", {})                   # never two models in memory at once
        assert list(local_stt._cache) == [("medium", "cpu", "int8")]
    finally:
        local_stt.clear_cache()


def test_clear_cache_can_refuse_to_wait():
    local_stt._cache_lock.acquire()                        # a model is being loaded
    try:
        result = []
        thread = threading.Thread(target=lambda: result.append(local_stt.clear_cache(blocking=False)))
        thread.start()
        thread.join(2)
        assert result == [False]
    finally:
        local_stt._cache_lock.release()
    assert local_stt.clear_cache(blocking=False) is True


def test_download_only_fetches_the_files(monkeypatch, data_dir):
    import faster_whisper
    calls = []
    monkeypatch.setattr(faster_whisper, "download_model", lambda name, **kw: calls.append((name, kw)))
    monkeypatch.setattr(local_stt, "load_model", lambda *a, **k: pytest.fail("a download must not load the model"))
    statuses = []
    local_stt.download_model("large", statuses.append)
    assert calls == [("large-v3", {"cache_dir": str(local_stt.models_dir())})] and "large-v3" in statuses[0]


def test_microphone_audio_is_resampled_in_memory():
    one_second_48k = (np.sin(np.arange(48000) / 10) * 8000).astype(np.int16).tobytes()
    samples = local_stt.pcm16_to_whisper(one_second_48k, 48000)
    assert samples.dtype == np.float32 and abs(len(samples) - 16000) < 200 and 0.1 < np.abs(samples).max() < 0.3
    assert len(local_stt.pcm16_to_whisper(b"\0\0" * 1600, 16000)) == 1600
    assert len(local_stt.pcm16_to_whisper(b"", 44100)) == 0 and len(local_stt.pcm16_to_whisper(b"\0", 16000)) == 0


def test_the_recording_reaches_whisper_in_memory_at_16_khz(app, monkeypatch):
    import speech_recognition as sr
    from spette.workers import TranscriptionWorker
    seen = {}
    monkeypatch.setattr(local_stt, "resolve_plan", lambda model, device: Plan("small", "cpu", "int8"))

    def transcribe(audio, plan, **kwargs):
        seen["audio"] = audio
        return [local_stt.Segment(0, 1, "ok")], plan
    monkeypatch.setattr(local_stt, "transcribe_file", transcribe)
    worker = TranscriptionWorker(sr.AudioData(b"\0\0" * 88200, 44100, 2), "whisper", "en-US")
    results = []
    worker.result_ready.connect(results.append)
    worker.run()
    assert results == ["ok"] and isinstance(seen["audio"], np.ndarray)       # no temporary file
    assert abs(len(seen["audio"]) - 32000) < 300                                # 2 s, resampled to 16 kHz


def test_download_now_does_not_load_the_model(app, monkeypatch):
    from spette.workers import ModelDownloadWorker
    fetched = []
    monkeypatch.setattr(local_stt, "resolve_plan", lambda model, device: Plan(model, "cuda", "float16"))
    monkeypatch.setattr(local_stt, "download_model", lambda model, status=None: fetched.append(model))
    monkeypatch.setattr(local_stt, "load_model", lambda *a, **k: pytest.fail("must not load"))
    worker = ModelDownloadWorker("medium", "auto")
    done = []
    worker.done.connect(lambda: done.append(True))
    worker.run()
    assert fetched == ["medium"] and done == [True]


def test_the_language_whisper_used_is_reported(monkeypatch):
    class Detecting(FakeModel):
        def transcribe(self, audio, **kwargs):
            segments, info = super().transcribe(audio, **kwargs)
            info.language = kwargs.get("language") or "de"
            return segments, info
    _models(monkeypatch, {"cpu": Detecting()})
    report = {}
    local_stt.transcribe_file(_silence(), Plan("small", "cpu", "int8"), None, report=report)
    assert report["language"] == "de"


def test_word_timing_gives_each_line_the_time_of_its_first_word(monkeypatch):
    seen = {}

    class Timed(FakeModel):
        def transcribe(self, audio, **kwargs):
            seen["word_timestamps"] = kwargs.get("word_timestamps")
            words = [SimpleNamespace(word=" hello", start=2.4, end=2.9), SimpleNamespace(word=" there", start=3.0, end=3.6)]
            segment = SimpleNamespace(start=1.0, end=4.0, text="hello there", no_speech_prob=0.0, words=words)
            return iter([segment]), SimpleNamespace(duration=5)
    _models(monkeypatch, {"cpu": Timed()})
    segments, _ = local_stt.transcribe_file(_silence(), Plan("small", "cpu", "int8"), "en", word_timing=True)
    assert seen["word_timestamps"] is True and (segments[0].start, segments[0].end) == (2.4, 3.6)
    segments, _ = local_stt.transcribe_file(_silence(), Plan("small", "cpu", "int8"), "en")   # dictation
    assert seen["word_timestamps"] is False and (segments[0].start, segments[0].end) == (1.0, 4.0)


def test_too_little_graphics_memory_for_batches_retries_on_the_card_one_at_a_time(monkeypatch, gpu_plan):
    sizes = []

    class Batched:
        def __init__(self, model):
            pass

        def transcribe(self, audio, batch_size=8, **kwargs):
            sizes.append(batch_size)
            if batch_size > 1:
                def boom():
                    raise RuntimeError("CUDA failed with error out of memory")
                    yield
                return boom(), SimpleNamespace(duration=1, language="en")
            return iter([SimpleNamespace(start=0, end=1, text="ok", no_speech_prob=0.0, words=[])]), \
                SimpleNamespace(duration=1, language="en")
    import faster_whisper
    monkeypatch.setattr(faster_whisper, "BatchedInferencePipeline", Batched)
    loaded = _models(monkeypatch, {"cuda": FakeModel(), "cpu": FakeModel()})
    segments, used = local_stt.transcribe_file(_silence(), gpu_plan, "en", batched=True)
    assert used.device == "cuda" and sizes[-1] == 1 and sizes[0] > 1        # stayed on the card
    assert not local_stt._cuda_broken and loaded == ["cuda", "cuda"]


def test_batch_sizes_follow_the_graphics_memory(monkeypatch):
    for vram, expected in ((12000, 8), (6144, 4), (4096, 2)):
        monkeypatch.setattr(local_stt, "cached_hardware", lambda v=vram: local_stt.Hardware(vram_mb=v))
        assert local_stt.batch_size("cuda") == expected
    assert local_stt.batch_size("cpu") == 2                                  # progress and Cancel stay quick
