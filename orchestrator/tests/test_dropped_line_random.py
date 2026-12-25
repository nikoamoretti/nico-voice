"""Thousands of random conversations on a line that drops at random moments, against a stand-in for Gemini that acts on every
whole sentence it hears. Never: a sentence done twice, or in part, or late, or anything said before a stop, the kill switch or a
takeover sent after it. Everything is faked and the clock is ours, so a case takes milliseconds. A seed reproduces its case:
CASES=1 SEED=123 pytest tests/test_dropped_line_random.py
"""
import asyncio
import base64
import os
import random

from live_fakes import DROP, FakeSession, go_away, resumption, server, tool_call
from skydive_rig import make_rig, spin
from test_dropped_line import Daemon

CHUNK = 0.04
ENDS = 13                       # quiet chunks after which the stand-in takes a sentence as over: 0.52 s, the setting is 0.5
LATE_S = 3.0                    # said to done: the 2 s a gap may last, the pause that ends a sentence, and the slack
CASES = int(os.environ.get("CASES", "2000"))
SEED = int(os.environ.get("SEED", "0"))
QUICK_WORDS = "scroll down"


def stamp(pcm, t):
    """When it was said, in the chunk itself: what is sent is a copy of what the microphone gave."""
    return pcm[:8] + int(t * 1000).to_bytes(8, "little") + pcm[16:]


def loud(sid, i, n):
    pcm = bytearray(b"\x10\x27\xf0\xd8" * 320)         # +-10000, which counts as speech
    pcm[0:4] = bytes([sid + 1, i, n, 0x27])
    return bytes(pcm)


def ids(pcm):
    """(sentence, place in it, its length) of a loud chunk; None for quiet."""
    return (pcm[0] - 1, pcm[1], pcm[2]) if pcm[0] else None


class Heard(Daemon):
    """The Mac's own recogniser: it reads the one quick sentence of a case, when the whole of it is in the clip."""
    quick = -1

    async def call(self, method, timeout=10.0, **params):
        if method == "speech.transcribe_pcm":
            pcm = base64.b64decode(params["pcm_b64"])
            got = [ids(pcm[i:i + 1280]) for i in range(0, len(pcm), 1280)]
            got = [g for g in got if g]
            whole = got and got[0][0] == self.quick and len({g[1] for g in got}) == got[0][2]
            return {"text": QUICK_WORDS if whole else ""}
        return await super().call(method, timeout, **params)


class World:
    """One conversation: what was said and when, and what the stand-in did about it."""
    def __init__(self, r, rng):
        self.r, self.rng = r, rng
        self.said: dict[int, float] = {}                # sentence -> when its last sound was made
        self.done: dict[int, list[float]] = {}
        self.ears: dict[int, list] = {}                 # line -> [chunks since the last end, quiet ones in a row]
        self.bad: list[str] = []
        self.never_after = None                         # a stop, the kill switch or a takeover
        self.stalls = rng.random() < 0.15
        self.stalled = 0.0                              # how long sends have hung: bytes already on their way cannot be hurried
        self.step, self.hung = 0, None                  # a send that hangs: (the step it comes back at, what it waits on)

    async def hear(self, session, pcm):
        fed = int.from_bytes(pcm[8:16], "little") / 1000
        if self.never_after is not None and fed < self.never_after - 0.001 and self.never_after < self.r.clock() - 1e-9:
            if ids(pcm):
                self.bad.append(f"sentence {ids(pcm)[0]} said before the stop was sent after it")
        if self.stalls and self.r.mgr._kept and self.rng.random() < 0.1:
            self.hung = (self.step + self.rng.choice([12, 25, 75]), asyncio.Event(), session)    # the microphone goes on
            since = self.r.clock()
            await self.hung[1].wait()
            self.stalled += self.r.clock() - since
        if session.closed:
            return
        ear = self.ears.setdefault(id(session), [[], 0])
        if ids(pcm):
            ear[0].append(ids(pcm))
            ear[1] = 0
            return
        ear[1] += 1
        if ear[1] != ENDS or not ear[0]:
            return
        chunks, ear[0] = ear[0], []
        for sid in dict.fromkeys(c[0] for c in chunks):
            places = [c[1] for c in chunks if c[0] == sid]
            n = next(c[2] for c in chunks if c[0] == sid)
            if places != list(range(n)):
                self.bad.append(f"sentence {sid} acted on in part, or with a piece twice: {places} of {n}")
                continue
            self.done.setdefault(sid, []).append(self.r.clock())
            if sid == self.r.daemon.quick:
                session.push(server(input_text=QUICK_WORDS, status="IN_PROGRESS"))
                session.push(tool_call("scroll_xy", {"x": 500, "y": 500, "dy": -500}, id=f"g{sid}-{len(self.done[sid])}"))
            elif self.rng.random() < 0.8:               # otherwise the line dies before anything comes back
                session.push(server(turn_complete=True))

    def check(self):
        for sid, times in self.done.items():
            if len(times) > 1:
                self.bad.append(f"sentence {sid} done {len(times)} times")
            if times[0] - self.said[sid] > LATE_S + self.stalled:
                self.bad.append(f"sentence {sid} done {times[0] - self.said[sid]:.2f} s after it was said")
        if self.r.daemon.names().count("hid.scroll") > 1:
            self.bad.append("the Mac and Gemini both scrolled for one sentence")
        return self.bad


def script(rng):
    """Sentences as chunks of speech and quiet, and the things that happen on the way, by chunk number."""
    stream, sentences = [], rng.randint(1, 4)
    quick = rng.randrange(sentences) if rng.random() < 0.3 else -1
    stream += [None] * rng.randint(3, 30)
    for sid in range(sentences):
        n = rng.randint(8, 30) if sid == quick else rng.randint(3, rng.choice([20, 45, 70]))
        paused = -1
        for i in range(n):
            stream.append((sid, i, n))
            if sid != quick and paused + 1 < i < n - 2 and rng.random() < 0.06:    # speech is two chunks or more at a time
                stream += [None] * rng.randint(1, 6)    # a pause inside the sentence
                paused = i
        stream += [None] * rng.choice([ENDS + 2, rng.randint(ENDS + 2, 40), rng.randint(ENDS + 2, 70)])
    stream += [None] * 60
    events: dict[int, list] = {}
    for _ in range(rng.randint(1, 4)):
        near = rng.choice([i for i, c in enumerate(stream) if c])
        at = max(1, near + rng.randint(-5, 30))
        kind = rng.choice(["drop", "drop", "drop", "go_away", "takeover", "kill", "toggle", "question"]
                          if rng.random() < 0.3 else ["drop", "drop", "go_away"])
        events.setdefault(at, []).append((kind, rng.choice([1, 3, 8, 15, 30, 49, 55, 90])))
    return stream, events, quick


async def conversation(r, seed, monkeypatch_session):
    rng = random.Random(seed)
    stream, events, quick = script(rng)
    w = World(r, rng)
    m, o = r.mgr, r.orch
    monkeypatch_session[0] = w
    r.daemon.quick, r.daemon.log = quick, []
    r.daemon.calls.clear()
    gate = asyncio.Event()

    async def sleep(_):
        await gate.wait()
        await asyncio.sleep(0)
    m._sleep = sleep
    o.paused = False
    r.conn.fail, r.conn.sessions, r.conn.configs = 0, [], []
    assert await m.start_session()
    await spin(2)
    if rng.random() < 0.85:
        r.conn.sessions[0].push(resumption("h"))
    await spin(2)
    back_at = question = None
    asked = None
    for i, c in enumerate(stream):
        r.clock.advance(CHUNK)
        w.step = i
        if w.hung is not None and (i >= w.hung[0] or w.hung[2].closed):    # a closed socket ends the send
            w.hung[1].set()
            w.hung = None
        for kind, length in events.get(i, []):
            if kind in ("drop", "go_away") and m.session is not None:
                gate.clear()
                r.conn.fail, back_at = 1, i + length
                r.conn.sessions[-1].push(DROP if kind == "drop" else go_away())
            elif kind == "takeover":
                o.on_user_takeover({"reason": "mouse-move"})
                w.never_after = r.clock()
                o.paused = False
            elif kind == "kill":
                await o.abort("kill switch")
                w.never_after = r.clock()
            elif kind == "toggle" and m.active:
                w.never_after = r.clock()
                await m.toggle_session()
            elif kind == "question" and asked is None:
                asked, question = asyncio.ensure_future(o.confirmer.ask("rm -r x")), i + length
                w.never_after = r.clock()
            await spin(2)
        if back_at == i:
            gate.set()
        if question == i:
            o.confirmer.on_return()
            await spin(2)
        pcm = stamp(loud(*c), r.clock()) if c else bytes(1280)
        if c:
            w.said[c[0]] = r.clock()
        m.on_mic_chunk({"pcm_b64": base64.b64encode(pcm).decode()})
        await spin(2)
    gate.set()
    if w.hung is not None:
        w.hung[1].set()
    if asked is not None:
        o.confirmer.on_return()
        await asked
    if m.active:
        await m.stop_session()
    await spin(5)
    return w.check(), w


async def test_no_random_drop_does_a_sentence_twice_in_part_late_or_after_a_stop(cfg, tmp_path, monkeypatch):
    r = make_rig(cfg, tmp_path, monkeypatch, daemon=Heard())
    r.orch.confirmer.decider = None
    current: list = [None]
    async def send(self, **kw):
        self.sent.append(("realtime", kw))
        if "audio" in kw and current[0] is not None:
            await current[0].hear(self, kw["audio"].data)
    monkeypatch.setattr(FakeSession, "send_realtime_input", send)
    failed, acted, resent = [], 0, 0
    for seed in range(SEED, SEED + CASES):
        bad, w = await conversation(r, seed, current)
        acted += len(w.done)
        resent = r.mgr.stats.audio_resent
        if bad:
            failed.append((seed, bad[:3]))
            if len(failed) >= 5:
                break
    assert not failed, failed
    assert CASES < 100 or (acted > CASES and resent)   # most cases do something: the stand-in is not deaf
