"""Silero VAD (ONNX, CPU, well under 1 ms/frame) plus a semantic end-of-utterance score.

Silence alone is a bad end-of-turn signal ("open the..." [pause] "calendar"). The semantic score says whether
the text so far *could* be finished: with a SmolLM2-135M server on :8090 it is the probability of the end-of-turn
token after the transcript; without one a deterministic heuristic is used. The EOU fires when
  silence >= silence_ms_min AND score >= 0.5,   or   silence >= silence_ms_max (hard stop).
"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx
import numpy as np

FRAME = 512
CONTEXT = 64
INCOMPLETE_TAIL = {"and", "or", "but", "to", "the", "a", "an", "of", "in", "on", "at", "for", "with", "from", "my", "your",
                   "then", "that", "this", "is", "are", "was", "if", "so", "because", "into", "onto", "by", "as", "than",
                   "open", "close", "go", "send", "find", "set", "make", "turn", "show", "play", "move", "put", "get", "how"}


class SileroVAD:
    """Silero VAD v5 ONNX wrapper: 512-sample frames at 16 kHz with a 64-sample context and a recurrent state."""

    def __init__(self, path: str, threshold: float = 0.5):
        import onnxruntime as ort
        so = ort.SessionOptions()
        so.intra_op_num_threads = 1
        so.inter_op_num_threads = 1
        self.sess = ort.InferenceSession(os.path.expanduser(path), sess_options=so, providers=["CPUExecutionProvider"])
        self.threshold = threshold
        self.reset()

    def reset(self) -> None:
        self.state = np.zeros((2, 1, 128), dtype=np.float32)
        self.context = np.zeros((1, CONTEXT), dtype=np.float32)

    def prob(self, frame_int16: bytes | np.ndarray) -> float:
        x = np.frombuffer(frame_int16, dtype=np.int16) if isinstance(frame_int16, (bytes, bytearray)) else frame_int16
        if len(x) != FRAME:
            raise ValueError(f"VAD needs exactly {FRAME} samples, got {len(x)}")
        f = (x.astype(np.float32) / 32768.0).reshape(1, -1)
        inp = np.concatenate([self.context, f], axis=1)
        out, self.state = self.sess.run(None, {"input": inp, "state": self.state, "sr": np.array(16000, dtype=np.int64)})
        self.context = inp[:, -CONTEXT:]
        return float(out[0][0])


def heuristic_eou_score(text: str, known_phrases: set[str] | None = None) -> float:
    """0..1: how plausible it is that the speaker is finished."""
    t = re.sub(r"[^a-z0-9' ]+", " ", text.lower()).strip()
    if not t:
        return 0.0
    words = t.split()
    if known_phrases and (t in known_phrases):
        return 0.97
    if words[-1] in INCOMPLETE_TAIL:
        return 0.08
    if len(words) == 1:
        return 0.45
    return 0.8


class SemanticScorer:
    """Optional SmolLM2-135M (llama-server --port 8090): P(end-of-turn token | transcript)."""

    def __init__(self, url: str = "http://127.0.0.1:8090/completion", timeout: float = 0.25):
        self.url = url
        self.http = httpx.AsyncClient(timeout=timeout)
        self.available = True

    async def score(self, text: str) -> float | None:
        if not self.available:
            return None
        body = {"prompt": f"<|im_start|>user\n{text.strip()}", "n_predict": 1, "n_probs": 10, "temperature": 0, "cache_prompt": True}
        try:
            r = await self.http.post(self.url, json=body)
            r.raise_for_status()
            d = r.json()
        except (httpx.HTTPError, ValueError):
            self.available = False
            return None
        return self.parse(d)

    @staticmethod
    def parse(d: dict[str, Any]) -> float | None:
        probs = d.get("completion_probabilities") or []
        if not probs:
            return None
        top = probs[0].get("top_logprobs") or probs[0].get("probs") or []
        total = 0.0
        for t in top:
            tok = t.get("token") or t.get("tok_str") or ""
            p = math.exp(t["logprob"]) if "logprob" in t else float(t.get("prob", 0))
            if "<|im_end|>" in tok or tok.strip() in ("<|endoftext|>",):
                total += p
        return min(1.0, total)


@dataclass
class EOUEvent:
    kind: str  # "speech_start" | "eou"
    silence_ms: int = 0
    score: float = 0.0


class EOUDetector:
    def __init__(self, vad: SileroVAD, silence_ms_min: int = 350, silence_ms_max: int = 1200,
                 scorer: SemanticScorer | None = None, known_phrases: set[str] | None = None):
        self.vad, self.min_ms, self.max_ms = vad, silence_ms_min, silence_ms_max
        self.scorer, self.known = scorer, known_phrases or set()
        self.text = ""
        self.in_speech = False
        self.silence_ms = 0
        self.speech_ms = 0
        self._score_cache: dict[str, float] = {}

    def set_text(self, text: str) -> None:
        self.text = text

    def reset(self) -> None:
        self.in_speech, self.silence_ms, self.speech_ms, self.text = False, 0, 0, ""
        self.vad.reset()

    async def push(self, frame: bytes) -> list[EOUEvent]:
        p = self.vad.prob(frame)
        ms = FRAME * 1000 // 16000
        events: list[EOUEvent] = []
        if p >= self.vad.threshold:
            if not self.in_speech:
                self.in_speech = True
                events.append(EOUEvent("speech_start"))
            self.silence_ms = 0
            self.speech_ms += ms
            return events
        if not self.in_speech:
            return events
        self.silence_ms += ms
        if self.silence_ms >= self.min_ms:
            score = await self._score()
            if score >= 0.5 or self.silence_ms >= self.max_ms:
                events.append(EOUEvent("eou", self.silence_ms, score))
                self.in_speech, self.silence_ms, self.speech_ms = False, 0, 0
        return events

    async def _score(self) -> float:
        if self.text in self._score_cache:
            return self._score_cache[self.text]
        s = await self.scorer.score(self.text) if self.scorer else None
        if s is None:
            s = heuristic_eou_score(self.text, self.known)
        elif self.text and heuristic_eou_score(self.text, self.known) >= 0.95:
            s = max(s, 0.9)  # a complete known command is complete, whatever a 135M model thinks
        self._score_cache = {self.text: s}
        return s
