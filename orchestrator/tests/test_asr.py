import asyncio
import json
import os
import subprocess
import wave

import numpy as np
import pytest

from voice_os.asr.eou_detector import EOUDetector, SemanticScorer, SileroVAD, heuristic_eou_score
from voice_os.asr.streaming_asr import DeepgramASR, KeytermBuilder, SherpaASR, StabilityTracker, make_asr
from voice_os.config import expand


def test_keyterms_from_desktop_state_capped_deduped_and_clipboard_free(cfg):
    snap = {"frontmost": {"name": "Xcode"}, "window": {"title": "VoiceOS.swift - macos-daemon"}, "clipboard": {"preview": "SECRET-CLIP"},
            "tree": [{"id": f"e{i}", "role": "AXButton", "label": f"Build Target {i}"} for i in range(1, 700)]}
    terms = KeytermBuilder.build(snap, ["Package.swift", "README.md"], "feat/kill-switch")
    assert len(terms) <= 500 and len(set(t.lower() for t in terms)) == len(terms)
    low = [t.lower() for t in terms]
    assert "xcode" in low and "package" in low and "kill" in low and "feat/kill-switch" in low
    assert not any("secret" in t for t in low)


def test_deepgram_url_has_nova3_keyterms_and_no_endpointing(cfg):
    asr = DeepgramASR(cfg.models["asr"]["cloud"], "k", ["Xcode", "kill switch"])
    url = asr.url()
    assert "model=nova-3" in url and "keyterm=Xcode" in url and "keyterm=kill+switch" in url and "endpointing=false" in url


async def test_deepgram_stream_and_keyterm_refresh_reconnects_at_utterance_boundary(cfg):
    sent, opened = [], []
    class WS:
        def __init__(self, url): self.url, self.q = url, asyncio.Queue(); opened.append(url)
        async def send(self, m):
            sent.append(m)
            if "Finalize" in str(m):       # Deepgram answers it at once; without a reply the test sat out the 1.5 s timeout
                self.q.put_nowait(json.dumps({"type": "Results", "is_final": True, "from_finalize": True, "channel": {"alternatives": [{}]}}))
        async def close(self): pass
        def __aiter__(self): return self
        async def __anext__(self):
            m = await self.q.get()
            if m is None: raise StopAsyncIteration
            return m
    async def connect(url, headers):
        assert headers["Authorization"].startswith("Token ")
        return WS(url)
    asr = DeepgramASR(cfg.models["asr"]["cloud"], "k", ["a"], connect=connect)
    await asr.start()
    asr.ws.q.put_nowait(json.dumps({"type": "Results", "is_final": False, "channel": {"alternatives": [{"transcript": "open safa"}]}}))
    asr.ws.q.put_nowait(json.dumps({"type": "Results", "is_final": True, "channel": {"alternatives": [{"transcript": "open safari"}]}}))
    await asyncio.sleep(0.05)
    evs = await asr.feed(b"\0\0" * 512)
    assert evs and evs[-1].text == "open safari"
    assert asr.update_keyterms(["Xcode"]) is True
    fin = asyncio.create_task(asr.finalize())
    await asyncio.sleep(0.05)
    await asyncio.wait_for(fin, 3)
    assert len(opened) == 2 and "keyterm=Xcode" in opened[1] and "keyterm=a" not in opened[1]   # swapped between utterances


def test_make_asr_prefers_offline_without_key_or_when_offline(cfg, monkeypatch):
    monkeypatch.delenv("DEEPGRAM_API_KEY", raising=False)
    assert isinstance(make_asr(cfg.models, False), SherpaASR)
    monkeypatch.setenv("DEEPGRAM_API_KEY", "k")
    assert isinstance(make_asr(cfg.models, False), DeepgramASR)
    assert isinstance(make_asr(cfg.models, True), SherpaASR)       # offline wins


def test_stability_tracker():
    t = StabilityTracker()
    assert [t.update(x) for x in ["a", "a b", "a b", "a b", "a b"]] == [0, 0, pytest.approx(1/3), pytest.approx(2/3), 1.0]


def test_eou_heuristic():
    assert heuristic_eou_score("open the") < 0.2 and heuristic_eou_score("what is the battery level") >= 0.8
    assert heuristic_eou_score("battery", {"battery"}) > 0.9 and heuristic_eou_score("") == 0


def test_semantic_scorer_parses_end_of_turn_probability():
    d = {"completion_probabilities": [{"top_logprobs": [{"token": "<|im_end|>", "logprob": -0.1}, {"token": " the", "logprob": -3.0}]}]}
    assert SemanticScorer.parse(d) == pytest.approx(0.905, abs=0.01)


# ---- real models, real synthesized speech (macOS `say`), no microphone --------------------------------------
def _speech(tmp_path, text):
    p = str(tmp_path / "s.wav")
    subprocess.run(["say", "-v", "Samantha", "-o", p, "--data-format=LEI16@16000", text], check=True, capture_output=True)
    w = wave.open(p)
    return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)


needs_models = pytest.mark.skipif(not os.path.exists(expand("~/.voice-os/models/silero_vad.onnx")), reason="run scripts/bootstrap.sh")


@pytest.fixture(scope="module")
def recognizer(cfg):
    """The offline model takes over a second to load: once for the file, with a fresh stream per test."""
    asr = SherpaASR(cfg.models["asr"]["offline"]["dir"])
    asyncio.run(asr.start())
    return asr


@needs_models
async def test_vad_and_streaming_asr_on_real_speech(cfg, tmp_path, recognizer):
    x = np.concatenate([np.zeros(8000, np.int16), _speech(tmp_path, "what is the battery level"), np.zeros(16000 * 2, np.int16)])
    vad = SileroVAD(cfg.model_path("vad"))
    asr = recognizer; asr.reset()
    eou = EOUDetector(vad, 350, 1200)
    probs, final, kinds = [], "", []
    for i in range(0, len(x) - 511, 512):
        fr = x[i:i + 512].tobytes()
        for e in await asr.feed(fr):
            eou.set_text(e.text)
        for ev in await eou.push(fr):
            kinds.append(ev.kind)
            if ev.kind == "eou":
                final = await asr.finalize(); break
        if final: break
    assert kinds[0] == "speech_start" and "eou" in kinds
    assert "battery" in final and "level" in final


@needs_models
async def test_eou_waits_through_an_unfinished_sentence(cfg, tmp_path, recognizer):
    x = np.concatenate([np.zeros(8000, np.int16), _speech(tmp_path, "open the"), np.zeros(16000 * 3, np.int16)])
    vad = SileroVAD(cfg.model_path("vad"))
    asr = recognizer; asr.reset()
    eou = EOUDetector(vad, 350, 1200)
    when = None
    for i in range(0, len(x) - 511, 512):
        fr = x[i:i + 512].tobytes()
        for e in await asr.feed(fr): eou.set_text(e.text)
        evs = await eou.push(fr)
        if any(e.kind == "eou" for e in evs):
            when = [e for e in evs if e.kind == "eou"][0]; break
    assert when and when.silence_ms >= 1200      # incomplete -> held until the hard cap, not cut at 350 ms


@needs_models
def test_vad_is_sub_millisecond_per_frame(cfg):
    import time
    vad = SileroVAD(cfg.model_path("vad"))
    fr = (np.random.randn(512) * 800).astype(np.int16).tobytes()
    vad.prob(fr)
    t = time.perf_counter()
    for _ in range(300): vad.prob(fr)
    assert (time.perf_counter() - t) / 300 * 1000 < 1.0
    assert vad.prob(np.zeros(512, np.int16).tobytes()) < 0.1
