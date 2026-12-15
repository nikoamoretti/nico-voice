"""Natively streaming ASR. Batch-trained models are never chunked.

  * offline default: sherpa-onnx streaming Zipformer transducer (CPU), ~260 MB
  * cloud turbo (DEEPGRAM_API_KEY set and not offline): Deepgram Nova-3 over a WebSocket with up to 500 keyterms
    pulled live from the desktop (window titles, filenames, git branch, AX labels)
Interim hypotheses carry a stability score so the orchestrator can decide whether a read-only prefetch is safe.
"""
from __future__ import annotations

import asyncio
import glob
import json
import os
import re
import subprocess
from dataclasses import dataclass
from typing import Any, AsyncIterator, Protocol
from urllib.parse import urlencode

import numpy as np


@dataclass
class ASREvent:
    kind: str            # "interim" | "final"
    text: str
    stability: float = 0.0


class StreamingASR(Protocol):
    async def start(self) -> None: ...
    async def feed(self, pcm16: bytes) -> list[ASREvent]: ...
    async def finalize(self) -> str: ...
    def reset(self) -> None: ...
    async def close(self) -> None: ...


# --------------------------------------------------------------------------------------------------
class StabilityTracker:
    """Stability = how many consecutive decode steps left the hypothesis unchanged (0..1, saturating at 3)."""
    def __init__(self, saturate: int = 3):
        self.last, self.count, self.saturate = "", 0, saturate

    def update(self, text: str) -> float:
        if text and text == self.last:
            self.count += 1
        else:
            self.count = 0
        self.last = text
        return min(1.0, self.count / self.saturate)

    def reset(self) -> None:
        self.last, self.count = "", 0


class SherpaASR:
    def __init__(self, model_dir: str, num_threads: int = 2):
        self.dir = os.path.expanduser(model_dir)
        self.num_threads = num_threads
        self.rec: Any = None
        self.stream: Any = None
        self.tracker = StabilityTracker()

    @staticmethod
    def _pick(d: str, prefix: str) -> str:
        files = sorted(glob.glob(os.path.join(d, f"{prefix}-*.int8.onnx"))) or sorted(glob.glob(os.path.join(d, f"{prefix}-*.onnx")))
        if not files:
            raise FileNotFoundError(f"no {prefix} model in {d}; run scripts/bootstrap.sh")
        return files[0]

    async def start(self) -> None:
        import sherpa_onnx  # imported lazily so unit tests do not need the weights
        self.rec = sherpa_onnx.OnlineRecognizer.from_transducer(
            tokens=os.path.join(self.dir, "tokens.txt"),
            encoder=self._pick(self.dir, "encoder"), decoder=self._pick(self.dir, "decoder"), joiner=self._pick(self.dir, "joiner"),
            num_threads=self.num_threads, sample_rate=16000, feature_dim=80,
            enable_endpoint_detection=False,  # end of utterance is decided by VAD + semantic EOU, not by the ASR
            decoding_method="greedy_search")
        self.stream = self.rec.create_stream()

    def _text(self) -> str:
        r = self.rec.get_result(self.stream)
        return (r if isinstance(r, str) else getattr(r, "text", "")).strip().lower()

    async def feed(self, pcm16: bytes) -> list[ASREvent]:
        x = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        self.stream.accept_waveform(16000, x)
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        t = self._text()
        return [ASREvent("interim", t, self.tracker.update(t))] if t else []

    async def finalize(self) -> str:
        self.stream.accept_waveform(16000, np.zeros(int(16000 * 0.3), dtype=np.float32))  # flush the right context
        self.stream.input_finished()
        while self.rec.is_ready(self.stream):
            self.rec.decode_stream(self.stream)
        t = self._text()
        self.reset()
        return t

    def reset(self) -> None:
        if self.rec is not None:
            self.stream = self.rec.create_stream()
        self.tracker.reset()

    async def close(self) -> None:
        self.stream = self.rec = None


# --------------------------------------------------------------------------------------------------
class KeytermBuilder:
    """Collects up to 500 keyterms from what is on screen right now. Clipboard text is never used."""
    MAX_TERMS = 500

    @staticmethod
    def clean(term: str) -> str | None:
        t = re.sub(r"[^\w .\-+/#@']", " ", term, flags=re.UNICODE)
        t = re.sub(r"\s+", " ", t).strip()
        return t if 2 <= len(t) <= 50 and not t.isdigit() else None

    @classmethod
    def build(cls, snapshot: dict[str, Any] | None, filenames: list[str] | None = None, git_branch: str | None = None,
              max_terms: int = MAX_TERMS) -> list[str]:
        raw: list[str] = []
        tree: list[dict[str, Any]] = []
        if snapshot:  # priority order: app, window, branch, filenames, then the long tail of AX labels
            fm = snapshot.get("frontmost", {})
            raw.append(fm.get("name", ""))
            title = str(snapshot.get("window", {}).get("title", ""))
            raw.append(title)
            raw += re.split(r"[\s\-\u2013\u2014|:/]+", title)
            tree = snapshot.get("tree") or []
        if git_branch:
            raw += [git_branch] + re.split(r"[/_\-]", git_branch)
        raw += filenames or []
        raw += [os.path.splitext(f)[0] for f in filenames or []]
        raw += [str(e.get("label", "")) for e in tree]
        out, seen = [], set()
        for r in raw:
            c = cls.clean(r)
            if c and c.lower() not in seen:
                seen.add(c.lower())
                out.append(c)
            if len(out) >= max_terms:
                break
        return out

    @staticmethod
    def git_branch(cwd: str) -> str | None:
        try:
            r = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, capture_output=True, text=True, timeout=1)
            return r.stdout.strip() or None if r.returncode == 0 else None
        except Exception:  # noqa: BLE001
            return None


class DeepgramASR:
    def __init__(self, cfg: dict[str, Any], api_key: str, keyterms: list[str] | None = None, connect=None):
        self.cfg = cfg
        self.key = api_key
        self.keyterms = (keyterms or [])[:KeytermBuilder.MAX_TERMS]
        self._pending_terms: list[str] | None = None
        self._connect = connect
        self.ws: Any = None
        self._buf: list[str] = []
        self._interim = ""
        self.tracker = StabilityTracker()
        self._events: asyncio.Queue[ASREvent] = asyncio.Queue()
        self._rx: asyncio.Task[None] | None = None
        self._finalized: asyncio.Future[str] | None = None

    def url(self) -> str:
        params: list[tuple[str, str]] = [
            ("model", self.cfg.get("model", "nova-3")), ("encoding", "linear16"), ("sample_rate", "16000"), ("channels", "1"),
            ("interim_results", "true"), ("punctuate", "false"), ("smart_format", "false"), ("endpointing", "false")]
        params += [("keyterm", k) for k in self.keyterms]
        return f"{self.cfg['url']}?{urlencode(params)}"

    async def start(self) -> None:
        if self._connect:
            self.ws = await self._connect(self.url(), {"Authorization": f"Token {self.key}"})
        else:
            import websockets
            self.ws = await websockets.connect(self.url(), additional_headers={"Authorization": f"Token {self.key}"},
                                               max_size=2**22, ping_interval=10)
        self._rx = asyncio.create_task(self._receive())

    def update_keyterms(self, terms: list[str]) -> bool:
        """Deepgram fixes keyterms when the socket opens, so a change is applied by reconnecting at the next
        utterance boundary (never mid-utterance). Returns True if a reconnect was queued."""
        terms = terms[:KeytermBuilder.MAX_TERMS]
        if set(map(str.lower, terms)) == set(map(str.lower, self.keyterms)):
            return False
        self._pending_terms = terms
        return True

    async def _receive(self) -> None:
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                if msg.get("type") == "Results":
                    alt = (msg.get("channel", {}).get("alternatives") or [{}])[0]
                    text = (alt.get("transcript") or "").strip().lower()
                    if msg.get("is_final"):
                        if text:
                            self._buf.append(text)
                        self._interim = ""
                    else:
                        self._interim = text
                    joined = " ".join(self._buf + ([self._interim] if self._interim else [])).strip()
                    if joined:
                        await self._events.put(ASREvent("interim", joined, self.tracker.update(joined)))
                    if msg.get("from_finalize") and self._finalized and not self._finalized.done():
                        self._finalized.set_result(" ".join(self._buf).strip())
        except Exception:  # noqa: BLE001  socket closed
            if self._finalized and not self._finalized.done():
                self._finalized.set_result(" ".join(self._buf + [self._interim]).strip())

    async def feed(self, pcm16: bytes) -> list[ASREvent]:
        await self.ws.send(pcm16)
        out = []
        while not self._events.empty():
            out.append(self._events.get_nowait())
        return out

    async def finalize(self) -> str:
        self._finalized = asyncio.get_running_loop().create_future()
        await self.ws.send(json.dumps({"type": "Finalize"}))
        try:
            text = await asyncio.wait_for(self._finalized, 1.5)
        except asyncio.TimeoutError:
            text = " ".join(self._buf + ([self._interim] if self._interim else [])).strip()
        self.reset()
        if self._pending_terms is not None:
            self.keyterms, self._pending_terms = self._pending_terms, None
            await self.close()
            await self.start()
        return text

    def reset(self) -> None:
        self._buf, self._interim = [], ""
        self.tracker.reset()

    async def close(self) -> None:
        if self._rx:
            self._rx.cancel()
        if self.ws:
            try:
                await self.ws.send(json.dumps({"type": "CloseStream"}))
                await self.ws.close()
            except Exception:  # noqa: BLE001
                pass
        self.ws = None


def make_asr(cfg_models: dict[str, Any], offline: bool, keyterms: list[str] | None = None) -> StreamingASR:
    cloud = cfg_models["asr"]["cloud"]
    key = os.environ.get(cloud["env_key"])
    if key and not offline:
        return DeepgramASR(cloud, key, keyterms)  # type: ignore[return-value]
    return SherpaASR(cfg_models["asr"]["offline"]["dir"])  # type: ignore[return-value]
