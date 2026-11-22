"""SABAH Meetbot STT — self-hosted speech-to-text for Attendee's `custom_async_v2` provider.

Attendee posts each utterance here (multipart: `audio` = MP3 of one participant's speech, plus the
bot's `form_data`) and expects `{"status": "done", "result": {"transcription": …}}` back; see
transcribe.attendee_response. Runs open-source Whisper models through faster-whisper (CTranslate2),
on CPU or an NVIDIA GPU. Only the compose network can reach it.

Environment:
    STT_MODEL            default model: detection, and every language without its own (large-v3)
    STT_MODEL_<LANG>     a model for one language, e.g. STT_MODEL_AZ=/models/ct2/azerbaijani-whisper-turbo
    STT_DEVICE           auto | cpu | cuda                         (auto)
    STT_COMPUTE_TYPE     auto | int8 | int8_float16 | float16 | …  (auto: int8 on CPU, float16 on GPU)
    STT_CPU_THREADS      threads per model on CPU (0 = CTranslate2 default)
    STT_CONCURRENCY      utterances transcribed at the same time (1)
    STT_MAX_WAITING      queued requests beyond which we answer 429 so Attendee retries later (32)
    STT_LANGUAGES        meeting languages when the request names none (az,ru,en)
    STT_PROMPT           mixed-language prompt (transcribe.DEFAULT_PROMPT)
    STT_HOTWORDS         names and jargon to favour ("SABAH, SABAH.OS, …")
    STT_BEAM_SIZE        (5)
    STT_TOKEN            when set, requests need `Authorization: Bearer <STT_TOKEN>`
    HF_HOME              where models are downloaded (/models, a volume)
"""

from __future__ import annotations

import hmac
import io
import logging
import os
import threading
import time
from contextlib import asynccontextmanager

import numpy as np
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile

from transcribe import DEFAULT_PROMPT, SAMPLE_RATE, Options, Prior, attendee_response, transcribe

logging.basicConfig(level=os.environ.get("STT_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("stt")


def env(name, default=""):
    return os.environ.get(name, default).strip()


def env_int(name, default):
    raw = env(name)
    return int(raw) if raw else default


def parse_languages(raw, default=("az", "ru", "en")):
    codes = [code.strip().lower() for code in (raw or "").replace(";", ",").split(",") if code.strip()]
    return codes or list(default)


DEFAULT_LANGUAGES = parse_languages(env("STT_LANGUAGES"))
CONCURRENCY = max(1, env_int("STT_CONCURRENCY", 1))
MAX_WAITING = max(0, env_int("STT_MAX_WAITING", 32))
TOKEN = env("STT_TOKEN")
MAX_UPLOAD_BYTES = 64 * 1024 * 1024


class Models:
    """Loads each Whisper model once, on first use; a per-language model that fails falls back to the default."""

    def __init__(self):
        self.default_name = env("STT_MODEL", "large-v3")
        self.per_language = {
            key[len("STT_MODEL_") :].lower(): value.strip()
            for key, value in os.environ.items()
            if key.startswith("STT_MODEL_") and value.strip()
        }
        self._loaded = {}
        self._failed = set()
        self._lock = threading.Lock()
        self.device, self.compute_type = self._device()

    @staticmethod
    def _device():
        device = env("STT_DEVICE", "auto").lower()
        if device == "auto":
            try:
                import ctranslate2

                device = "cuda" if ctranslate2.get_cuda_device_count() > 0 else "cpu"
            except Exception:  # noqa: BLE001
                device = "cpu"
        compute_type = env("STT_COMPUTE_TYPE", "auto").lower()
        if compute_type == "auto":
            compute_type = "float16" if device == "cuda" else "int8"
        return device, compute_type

    def get(self, name):
        with self._lock:
            model = self._loaded.get(name)
            if model is not None:
                return model
            from faster_whisper import WhisperModel

            started = time.monotonic()
            logger.info("Loading %s on %s (%s)…", name, self.device, self.compute_type)
            model = WhisperModel(
                name,
                device=self.device,
                compute_type=self.compute_type,
                cpu_threads=env_int("STT_CPU_THREADS", 0),
                num_workers=CONCURRENCY,
                download_root=env("STT_DOWNLOAD_ROOT") or None,
            )
            logger.info("Loaded %s in %.1fs", name, time.monotonic() - started)
            self._loaded[name] = model
            return model

    def detector(self):
        return self.get(self.default_name)

    def for_language(self, code):
        name = self.per_language.get(code)
        if not name or name in self._failed:
            return self.detector()
        try:
            return self.get(name)
        except Exception:  # noqa: BLE001 — a missing/broken fine-tune must not stop transcription
            logger.exception("Model %s for '%s' could not be loaded; using %s", name, code, self.default_name)
            self._failed.add(name)
            return self.detector()

    def status(self):
        return {
            "default": self.default_name,
            "per_language": self.per_language,
            "loaded": sorted(self._loaded),
            "failed": sorted(self._failed),
            "device": self.device,
            "compute_type": self.compute_type,
        }


models = Models()
prior = Prior()
slots = threading.Semaphore(CONCURRENCY)
waiting = 0
waiting_lock = threading.Lock()


@asynccontextmanager
async def lifespan(app):
    # Download/load the default model in the background, so the first meeting does not wait for it.
    threading.Thread(target=_warm_up, daemon=True).start()
    yield


def _warm_up():
    try:
        models.detector()
        for code in models.per_language:
            models.for_language(code)
    except Exception:  # noqa: BLE001
        logger.exception("Warm-up failed; models will load on the first request")


app = FastAPI(title="SABAH Meetbot STT", docs_url=None, redoc_url=None, lifespan=lifespan)


def decode(data: bytes, filename: str, sample_rate: int | None):
    """MP3/WAV/… through PyAV; raw 16-bit PCM when the upload says so (Attendee's docs mention both)."""
    if filename.lower().endswith((".pcm", ".raw")):
        pcm = np.frombuffer(data[: len(data) // 2 * 2], dtype="<i2").astype(np.float32) / 32768.0
        rate = sample_rate or SAMPLE_RATE
        if rate != SAMPLE_RATE and len(pcm):
            positions = np.arange(0, len(pcm), rate / SAMPLE_RATE)
            pcm = np.interp(positions, np.arange(len(pcm)), pcm).astype(np.float32)
        return pcm
    from faster_whisper import decode_audio

    return decode_audio(io.BytesIO(data), sampling_rate=SAMPLE_RATE)


def options_from(languages: str | None, prompt: str | None, hotwords: str | None) -> Options:
    return Options(
        languages=parse_languages(languages, DEFAULT_LANGUAGES),
        prompt=prompt if prompt is not None else (env("STT_PROMPT") or DEFAULT_PROMPT),
        hotwords=hotwords if hotwords is not None else env("STT_HOTWORDS"),
        beam_size=env_int("STT_BEAM_SIZE", 5),
    )


def check_token(authorization: str | None):
    if not TOKEN:
        return
    given = (authorization or "")[7:] if (authorization or "").startswith("Bearer ") else ""
    if not given or not hmac.compare_digest(given.encode(), TOKEN.encode()):
        raise HTTPException(status_code=401, detail="unauthorized")


@app.get("/healthz")
def healthz():
    return {"ok": True, "models": models.status(), "concurrency": CONCURRENCY, "waiting": waiting}


@app.post("/transcribe")
def transcribe_endpoint(
    audio: UploadFile = File(...),
    sample_rate: int | None = Form(None),
    languages: str | None = Form(None),
    prompt: str | None = Form(None),
    hotwords: str | None = Form(None),
    session: str | None = Form(None),
    authorization: str | None = Header(None),
):
    """Synchronous on purpose: FastAPI runs it in its thread pool, the semaphore bounds the model."""
    global waiting
    check_token(authorization)
    data = audio.file.read(MAX_UPLOAD_BYTES + 1)
    if len(data) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="audio too large")
    try:
        samples = decode(data, audio.filename or "", sample_rate)
    except Exception as exc:  # noqa: BLE001 — undecodable audio will not get better on retry
        logger.warning("Could not decode %s (%d bytes): %s", audio.filename, len(data), exc)
        return {"status": "error", "error_code": "AUDIO_DECODE_FAILED"}

    with waiting_lock:
        if waiting >= CONCURRENCY + MAX_WAITING:
            # Attendee treats 429 as "rate limited" and retries with backoff.
            raise HTTPException(status_code=429, detail="busy")
        waiting += 1
    try:
        with slots:
            options = options_from(languages, prompt, hotwords)
            session = (session or "")[:100]
            started = time.monotonic()
            segments = transcribe(
                models.detector(),
                samples,
                options,
                model_for=models.for_language,
                prior=prior.get(session),
            )
            prior.add(session, segments)
    except HTTPException:
        raise
    except Exception:  # noqa: BLE001 — a 500 makes Attendee retry
        logger.exception("Transcription failed")
        raise HTTPException(status_code=500, detail="transcription failed") from None
    finally:
        with waiting_lock:
            waiting -= 1

    seconds = len(samples) / SAMPLE_RATE
    took = time.monotonic() - started
    logger.info(
        "%.1fs audio → %d segment(s) [%s] in %.1fs (%.2fx real time)",
        seconds,
        len(segments),
        ",".join(sorted({s.language for s in segments})) or "-",
        took,
        took / seconds if seconds else 0.0,
    )
    return attendee_response(segments)
