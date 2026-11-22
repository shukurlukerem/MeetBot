"""Unit tests for the language routing and filtering (no model download; run: python -m unittest discover -s tests)."""

import os
import sys
import unittest
from types import SimpleNamespace

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from transcribe import SAMPLE_RATE, Options, Prior, Segment, attendee_response, is_hallucination, pick_language, transcribe  # noqa: E402


def seg(start, end, text, no_speech=0.01, logprob=-0.2, ratio=1.3):
    words = [SimpleNamespace(word=f" {w}", start=start + i * 0.3, end=start + i * 0.3 + 0.25) for i, w in enumerate(text.split())]
    return SimpleNamespace(start=start, end=end, text=f" {text}", words=words, no_speech_prob=no_speech, avg_logprob=logprob, compression_ratio=ratio)


class FakeModel:
    """`detect_language` answers from a list (one per call); `transcribe` from a per-language script."""

    def __init__(self, detections, scripts, name="default"):
        self.detections = list(detections)
        self.scripts = scripts
        self.name = name
        self.calls = []

    def detect_language(self, audio=None, **kwargs):
        probs = self.detections.pop(0)
        best = max(probs, key=lambda p: p[1])
        return best[0], best[1], probs

    def transcribe(self, audio, language=None, **kwargs):
        self.calls.append({"language": language, "seconds": len(audio) / SAMPLE_RATE, **kwargs})
        return iter(self.scripts[language](len(audio) / SAMPLE_RATE)), None


def silence(seconds):
    return np.zeros(int(seconds * SAMPLE_RATE), dtype=np.float32)


class PickLanguageTests(unittest.TestCase):
    def test_turkish_counts_as_azerbaijani(self):
        # Whisper's classic mistake: Azerbaijani speech scored as Turkish.
        lang, prob = pick_language([("tr", 0.55), ("az", 0.25), ("ru", 0.1), ("en", 0.05)], Options())
        self.assertEqual(lang, "az")
        self.assertAlmostEqual(prob, 0.8)

    def test_languages_outside_the_meeting_are_ignored(self):
        lang, _ = pick_language([("kk", 0.7), ("ru", 0.2), ("en", 0.1)], Options())
        self.assertEqual(lang, "ru")

    def test_prior_tips_a_close_call_but_not_the_reported_probability(self):
        probs = [("ru", 0.45), ("az", 0.40), ("en", 0.15)]
        lang, prob = pick_language(probs, Options(), prior={"az": 0.9, "ru": 0.1})
        self.assertEqual(lang, "az")
        self.assertAlmostEqual(prob, 0.40)

    def test_nothing_detected_falls_back_to_the_first_language(self):
        self.assertEqual(pick_language([], Options(languages=["az", "en"]))[0], "az")


class TranscribeTests(unittest.TestCase):
    def test_single_language_clip(self):
        model = FakeModel([[("az", 0.9), ("ru", 0.05)]], {"az": lambda s: [seg(0.0, 2.0, "Salam, başlayaq")]})
        segments = transcribe(model, silence(2.0))
        self.assertEqual([s.text for s in segments], ["Salam, başlayaq"])
        self.assertEqual(segments[0].language, "az")
        call = model.calls[0]
        self.assertEqual(call["language"], "az")
        self.assertFalse(call["condition_on_previous_text"])
        self.assertTrue(call["word_timestamps"])
        self.assertIn("deadline", call["initial_prompt"])

    def test_a_sentence_in_another_language_is_redone_in_it(self):
        model = FakeModel(
            # whole clip → az; first sentence re-check → az; second → ru (clearly)
            [[("az", 0.7), ("ru", 0.3)], [("az", 0.9)], [("ru", 0.85), ("az", 0.1)]],
            {
                "az": lambda s: [seg(0.0, 3.0, "Bu həftə sprint bitir"), seg(3.5, 7.0, "Davay obsudim byudjet")],
                "ru": lambda s: [seg(0.0, 3.5, "Давай обсудим бюджет")],
            },
        )
        segments = transcribe(model, silence(7.0))
        self.assertEqual([(s.language, s.text) for s in segments], [("az", "Bu həftə sprint bitir"), ("ru", "Давай обсудим бюджет")])
        # Times of the redone sentence are back on the utterance's clock.
        self.assertEqual(segments[1].start, 3.5)
        self.assertGreaterEqual(segments[1].words[0].start, 3.5)
        self.assertEqual(model.calls[-1]["language"], "ru")
        self.assertAlmostEqual(model.calls[-1]["seconds"], 3.5, places=2)

    def test_a_weak_switch_is_not_trusted(self):
        model = FakeModel(
            [[("az", 0.8)], [("ru", 0.5), ("az", 0.45)]],
            {"az": lambda s: [seg(0.0, 3.0, "Yaxşı, razıyam")], "ru": lambda s: [seg(0.0, 3.0, "WRONG")]},
        )
        self.assertEqual([s.text for s in transcribe(model, silence(3.0))], ["Yaxşı, razıyam"])

    def test_short_sentences_are_not_rechecked(self):
        model = FakeModel([[("az", 0.8)]], {"az": lambda s: [seg(0.0, 1.0, "Hə"), seg(1.2, 2.0, "Okey")]})
        self.assertEqual(len(transcribe(model, silence(2.0))), 2)
        self.assertEqual(model.detections, [])  # only the one detection was used

    def test_each_language_uses_its_own_model(self):
        detector = FakeModel([[("az", 0.9)]], {})
        az_model = FakeModel([], {"az": lambda s: [seg(0.0, 1.5, "Sabaha qədər")]}, name="az-finetune")
        segments = transcribe(detector, silence(1.5), model_for=lambda code: az_model if code == "az" else detector)
        self.assertEqual(segments[0].text, "Sabaha qədər")
        self.assertEqual(len(az_model.calls), 1)
        self.assertEqual(detector.calls, [])

    def test_short_clip_leans_on_the_meeting_language(self):
        model = FakeModel([[("ru", 0.5), ("az", 0.45)]], {"az": lambda s: [seg(0.0, 1.0, "Hə, düzdür")], "ru": lambda s: []})
        segments = transcribe(model, silence(1.0), prior={"az": 0.95, "ru": 0.05})
        self.assertEqual(segments[0].language, "az")

    def test_hallucinations_and_junk_segments_are_dropped(self):
        model = FakeModel(
            [[("ru", 0.9)]],
            {
                "ru": lambda s: [
                    seg(0.0, 1.0, "Продолжение следует..."),
                    seg(1.0, 2.0, "Субтитры сделал DimaTorzok"),
                    seg(2.0, 3.0, "ммм", no_speech=0.9, logprob=-1.5),
                    seg(3.0, 4.0, "да да да да да да да да", ratio=3.1),
                    seg(4.0, 5.0, "Хорошо, договорились"),
                ]
            },
        )
        self.assertEqual([s.text for s in transcribe(model, silence(5.0), Options(languages=["ru"]))], ["Хорошо, договорились"])

    def test_tiny_clip_is_skipped(self):
        model = FakeModel([], {})
        self.assertEqual(transcribe(model, silence(0.1)), [])
        self.assertEqual(model.calls, [])

    def test_is_hallucination(self):
        self.assertTrue(is_hallucination("  Спасибо за просмотр!  "))
        self.assertTrue(is_hallucination("..."))
        self.assertFalse(is_hallucination("Thank you, Leyla"))


class PriorTests(unittest.TestCase):
    def test_share_of_speech_per_meeting(self):
        prior = Prior(max_sessions=2)
        prior.add("m1", [Segment(0, 3, "a", "az", []), Segment(3, 4, "b", "ru", [])])
        self.assertEqual(prior.get("m1"), {"az": 0.75, "ru": 0.25})
        self.assertEqual(prior.get(""), {})
        prior.add("m2", [Segment(0, 1, "c", "en", [])])
        prior.add("m3", [Segment(0, 1, "d", "en", [])])
        self.assertEqual(prior.get("m1"), {})  # evicted


class ResponseTests(unittest.TestCase):
    def test_shape_attendee_expects(self):
        body = attendee_response([Segment(0.0, 1.0, "Salam", "az", []), Segment(1.0, 2.0, "Привет", "ru", [])])
        self.assertEqual(body["status"], "done")
        transcription = body["result"]["transcription"]
        self.assertEqual(transcription["full_transcript"], "Salam Привет")
        self.assertEqual([u["language"] for u in transcription["utterances"]], ["az", "ru"])
        self.assertEqual(attendee_response([])["result"]["transcription"]["full_transcript"], "")


if __name__ == "__main__":
    unittest.main()
