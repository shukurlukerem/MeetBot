"""Speech-to-text for one stretch of one speaker, tuned for Azerbaijani/Russian/English meetings.

Attendee hands us one utterance at a time (a single participant's audio between pauses). Whisper
can transcribe all three languages, but left alone it goes wrong in predictable ways:

- It mistakes Azerbaijani for Turkish (and spells it the Turkish way), or picks any of its 99
  languages for a short clip. So detection is restricted to the meeting's languages, the
  probability of a known look-alike (Turkish → Azerbaijani) counts for the real one, and a short
  clip leans on what the meeting has mostly been spoken in so far (`Prior`).
- It keeps one language for the whole clip, so a speaker who goes from Azerbaijani to Russian
  comes out transliterated or translated. So after the first pass each sentence long enough to
  judge is checked again, and re-transcribed in its own language when it clearly differs.
- Each language can have its own model (`model_for`): e.g. an Azerbaijani fine-tune of Whisper
  for `az`, stock large-v3 for Russian and English and for detection.

Words from another language inside one sentence ("deadline-ı sabaha qədər") are steered by a
mixed-language prompt and optional hotwords rather than split. Finally, the phrases Whisper
invents over silence ("Продолжение следует…", subtitle credits) are dropped.

Everything here only needs objects with faster-whisper's `detect_language()` / `transcribe()`
methods, so the tests run it against fakes.
"""

from __future__ import annotations

import re
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field
from threading import Lock

SAMPLE_RATE = 16_000

# Short business-meeting text that mixes the three languages the way people really speak.
# Whisper continues the style of its prompt: Latin Azerbaijani, Cyrillic Russian, English terms kept English.
DEFAULT_PROMPT = (
    "Salam, toplantıya başlayaq. Bu həftə sprint-in deadline-ı cümə günüdür, "
    "backend və frontend task-ları hazırdır. Окей, давайте обсудим бюджет. "
    "Let's review the action items. Yaxşı, razıyam."
)

# What Whisper tends to output for silence, music or noise (normalised: lower case, no punctuation).
HALLUCINATIONS = {
    "продолжение следует",
    "спасибо за просмотр",
    "субтитры сделал dimatorzok",
    "субтитры создавал dimatorzok",
    "редактор субтитров асинецкая корректор аегорова",
    "thank you for watching",
    "thanks for watching",
    "altyazı mk",
    "abone olmayı unutmayın",
    "izlədiyiniz üçün təşəkkürlər",
    "izlediğiniz için teşekkürler",
}
# Subtitle-credit lines come in endless variants; anything that looks like one goes.
CREDIT_RE = re.compile(r"(субтитр|subtitles? by|altyaz|amara\.org|dimatorzok)", re.IGNORECASE)


@dataclass
class Options:
    languages: list[str] = field(default_factory=lambda: ["az", "ru", "en"])
    # Detected language → the meeting language it really is.
    aliases: dict[str, str] = field(default_factory=lambda: {"tr": "az"})
    prompt: str = DEFAULT_PROMPT
    hotwords: str = ""
    beam_size: int = 5
    # Clips shorter than this lean on the meeting's language so far.
    short_clip_seconds: float = 4.0
    prior_weight: float = 0.5
    # A sentence is re-checked for its own language only when it is at least this long…
    switch_min_seconds: float = 2.5
    # …and re-transcribed only when another meeting language wins by this much.
    switch_min_probability: float = 0.6
    max_switches: int = 8
    # Segment-level guards against invented text.
    no_speech_threshold: float = 0.6
    min_avg_logprob: float = -1.0
    max_compression_ratio: float = 2.4


@dataclass
class Word:
    word: str
    start: float
    end: float


@dataclass
class Segment:
    start: float
    end: float
    text: str
    language: str
    words: list[Word]


class Prior:
    """Seconds of speech per language, per meeting (Attendee's form_data carries the meeting id).

    Bounded LRU: a few hundred meetings of a few floats each.
    """

    def __init__(self, max_sessions=500):
        self._data: OrderedDict[str, dict[str, float]] = OrderedDict()
        self._lock = Lock()
        self.max_sessions = max_sessions

    def get(self, session: str) -> dict[str, float]:
        if not session:
            return {}
        with self._lock:
            seconds = self._data.get(session)
            if seconds is None:
                return {}
            self._data.move_to_end(session)
            total = sum(seconds.values()) or 1.0
            return {code: value / total for code, value in seconds.items()}

    def add(self, session: str, segments: list[Segment]):
        if not session or not segments:
            return
        with self._lock:
            seconds = self._data.setdefault(session, {})
            for seg in segments:
                seconds[seg.language] = seconds.get(seg.language, 0.0) + max(seg.end - seg.start, 0.0)
            self._data.move_to_end(session)
            while len(self._data) > self.max_sessions:
                self._data.popitem(last=False)


def normalise(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).lower()
    text = re.sub(r"[^\w\s]", "", text)
    return " ".join(text.split())


def is_hallucination(text: str) -> bool:
    norm = normalise(text)
    if not norm:
        return True
    return norm in HALLUCINATIONS or bool(CREDIT_RE.search(text))


def pick_language(all_probs, options: Options, prior: dict | None = None) -> tuple[str, float]:
    """The most likely meeting language and its probability (look-alikes folded in).

    `prior` (language → share of the meeting so far) is added with `prior_weight`; the returned
    probability is the clip's own, so a switch is only ever trusted on the clip's evidence.
    """
    allowed = options.languages
    own = {code: 0.0 for code in allowed}
    for code, prob in all_probs or []:
        code = options.aliases.get(code, code)
        if code in own:
            own[code] += float(prob)
    scores = {code: own[code] + options.prior_weight * (prior or {}).get(code, 0.0) for code in allowed}
    best = max(allowed, key=lambda code: scores[code])  # ties: the first listed language
    return best, own[best]


def detect(model, audio, options: Options, prior: dict | None = None) -> tuple[str, float]:
    """Language of a stretch of audio, restricted to the meeting languages."""
    if len(options.languages) == 1:
        return options.languages[0], 1.0
    _, _, all_probs = model.detect_language(audio=audio)
    return pick_language(all_probs, options, prior)


def _keep(segment, options: Options) -> bool:
    if is_hallucination(segment.text):
        return False
    if segment.no_speech_prob > options.no_speech_threshold and segment.avg_logprob < options.min_avg_logprob:
        return False
    return segment.compression_ratio <= options.max_compression_ratio


def _run(model, audio, language: str, options: Options, offset: float = 0.0) -> list[Segment]:
    segments, _ = model.transcribe(
        audio,
        language=language,
        task="transcribe",
        beam_size=options.beam_size,
        initial_prompt=options.prompt or None,
        hotwords=options.hotwords or None,
        word_timestamps=True,
        vad_filter=True,
        # A wrong earlier sentence must not drag the next one along (and it stops repetition loops).
        condition_on_previous_text=False,
        no_speech_threshold=options.no_speech_threshold,
        compression_ratio_threshold=options.max_compression_ratio,
    )
    result = []
    for seg in segments:  # a generator: decoding happens here
        if not _keep(seg, options):
            continue
        words = [Word(w.word, round(w.start + offset, 3), round(w.end + offset, 3)) for w in (seg.words or [])]
        result.append(Segment(round(seg.start + offset, 3), round(seg.end + offset, 3), seg.text.strip(), language, words))
    return result


def transcribe(detector, audio, options: Options | None = None, model_for=None, prior: dict | None = None) -> list[Segment]:
    """`audio` is 16 kHz mono float32 (numpy). Returns the kept segments, in order.

    `detector` decides languages (and transcribes any language `model_for` has no model for);
    `prior` is the meeting's language mix so far (`Prior.get`).
    """
    options = options or Options()
    model_for = model_for or (lambda code: detector)
    if len(audio) < SAMPLE_RATE // 4:  # under 250 ms: nothing worth sending to the model
        return []
    duration = len(audio) / SAMPLE_RATE
    language, _ = detect(detector, audio, options, prior if duration < options.short_clip_seconds else None)
    segments = _run(model_for(language), audio, language, options)
    if len(options.languages) == 1:
        return segments

    refined, switches = [], 0
    for seg in segments:
        if switches < options.max_switches and seg.end - seg.start >= options.switch_min_seconds:
            clip = audio[int(seg.start * SAMPLE_RATE) : int(seg.end * SAMPLE_RATE)]
            own, prob = detect(detector, clip, options)
            if own != seg.language and prob >= options.switch_min_probability:
                redone = _run(model_for(own), clip, own, options, offset=seg.start)
                if redone:
                    refined.extend(redone)
                    switches += 1
                    continue
        refined.append(seg)
    return refined


def attendee_response(segments: list[Segment]) -> dict:
    """The JSON Attendee's `custom_async_v2` provider expects back."""
    text = " ".join(seg.text for seg in segments if seg.text).strip()
    return {
        "status": "done",
        "result": {
            "transcription": {
                "full_transcript": text,
                "utterances": [
                    {
                        "language": seg.language,
                        "words": [{"word": w.word.strip(), "start": w.start, "end": w.end} for w in seg.words if w.word.strip()],
                    }
                    for seg in segments
                ],
            }
        },
    }
