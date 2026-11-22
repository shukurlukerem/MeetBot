"""HTTP contract with Attendee's custom_async_v2 provider, against a fake model (needs requirements.txt + httpx)."""

import io
import os
import sys
import unittest
import wave
from types import SimpleNamespace
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ["STT_TOKEN"] = "test-token"
os.environ.pop("STT_MODEL_AZ", None)

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402


class FakeModel:
    def __init__(self):
        self.languages = []

    def detect_language(self, audio=None, **kwargs):
        return "tr", 0.6, [("tr", 0.6), ("az", 0.3), ("ru", 0.1)]

    def transcribe(self, audio, language=None, **kwargs):
        self.languages.append(language)
        words = [SimpleNamespace(word=" Salam", start=0.1, end=0.5), SimpleNamespace(word=" dostlar", start=0.6, end=1.0)]
        return iter([SimpleNamespace(start=0.0, end=1.1, text=" Salam dostlar", words=words, no_speech_prob=0.01, avg_logprob=-0.2, compression_ratio=1.2)]), None


def wav_bytes(seconds=1.2, rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes((np.sin(np.linspace(0, 400, int(seconds * rate))) * 3000).astype("<i2").tobytes())
    return buf.getvalue()


class ServerTests(unittest.TestCase):
    def setUp(self):
        self.model = FakeModel()
        patcher = mock.patch.object(server.Models, "get", lambda _self, name: self.model)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.client = TestClient(server.app)

    def post(self, files=None, data=None, token="test-token"):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.post("/transcribe", files=files or {"audio": ("audio.wav", wav_bytes(), "audio/wav")}, data=data or {}, headers=headers)

    def test_transcribes_with_meeting_languages(self):
        response = self.post(data={"languages": "az,ru,en", "session": "meeting-1"})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["status"], "done")
        self.assertEqual(body["result"]["transcription"]["full_transcript"], "Salam dostlar")
        self.assertEqual(body["result"]["transcription"]["utterances"][0]["words"][0], {"word": "Salam", "start": 0.1, "end": 0.5})
        self.assertEqual(self.model.languages, ["az"])  # Turkish detection routed to Azerbaijani
        self.assertEqual(server.prior.get("meeting-1"), {"az": 1.0})

    def test_raw_pcm_upload(self):
        pcm = (np.zeros(32000 * 2)).astype("<i2").tobytes()  # 2 s at 32 kHz
        response = self.post(files={"audio": ("audio.pcm", pcm, "application/octet-stream")}, data={"sample_rate": "32000"})
        self.assertEqual(response.status_code, 200)

    def test_token_is_required(self):
        self.assertEqual(self.post(token=None).status_code, 401)
        self.assertEqual(self.post(token="wrong").status_code, 401)

    def test_undecodable_audio_is_a_final_error(self):
        response = self.post(files={"audio": ("audio.mp3", b"not audio", "audio/mpeg")})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "error", "error_code": "AUDIO_DECODE_FAILED"})

    def test_busy_server_asks_attendee_to_retry(self):
        with mock.patch.object(server, "waiting", server.CONCURRENCY + server.MAX_WAITING):
            self.assertEqual(self.post().status_code, 429)

    def test_healthz(self):
        body = self.client.get("/healthz").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["models"]["default"], os.environ.get("STT_MODEL", "large-v3"))


if __name__ == "__main__":
    unittest.main()
