"""What a dropped line costs: the real conversation code, a made-up voice in real time, a stand-in for Gemini. No network, no
microphone, nothing done on this Mac, no cost. About a minute for each version measured.

    cd orchestrator && uv run python ../evals/dropped_line.py --compare <older commit>

The rows with fakes run on a clock that jumps to the next timer (`tests/virtual_time.py`): outages are exact, a busy Mac
changes nothing, and they take seconds. The frozen socket is real and runs in real time.

The voice says a 1.2 s sentence every 2 s. A sentence counts as heard when one connection was given all of it, as "in part"
when a connection opened after the drop was given some of it and none was given all: that is the one that can be acted on
wrongly. Modelled: a dial takes 450 ms; while the network is away it either fails at once, or its packets vanish and macOS
sends them again after 1, 2, 3, 4, 5 and 7 s (given up at 10 s). The last rows use the real google-genai client against a
socket on this Mac that stops passing bytes (`tests/test_stalled_line.py`). Faster-than-real-time speech, which is how
what was kept reaches the next line, is not tried against the real service.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import os
import pathlib
import statistics
import subprocess
import sys
import tarfile
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "orchestrator" / "tests"))
CONNECT, CAPTURE, SENTENCE, PERIOD = 0.45, 0.115, 30, 50      # seconds, seconds, then 40 ms chunks
DROPS_AT = (2.2, 2.6, 3.0)                                    # three runs a row: early, middle and late in a sentence


def now() -> float:
    return asyncio.get_running_loop().time()        # the fakes run on a clock that jumps, the real socket on the real one


def pcm(i: int, loud: bool) -> bytes:
    """A chunk that carries its own number: quiet enough in the first two samples not to count as sound."""
    head = bytes([i & 255, 0, i >> 8, 0])
    return head + (bytes([0, 40, 0, 216]) * 319 if loud else bytes(1276))


def number(data: bytes) -> int:
    return data[0] + 256 * data[2]


def build():
    """The imports wait until the code to measure is on the path."""
    import pytest
    from voice_os.config import load_config
    from fakes import FakeDaemon
    from live_fakes import DROP, FakeSession, go_away, resumption, server, tool_call
    from skydive_rig import make_rig

    class Daemon(FakeDaemon):
        slow_app = 0.0

        async def call(self, method, timeout=10.0, **p):
            wait = {"live_audio.start": 0.3, "screen.capture_frame": CAPTURE, "app.open": self.slow_app}.get(method)
            if wait:
                await asyncio.sleep(wait)
            return await super().call(method, timeout, **p)

    class Net:
        def __init__(self):
            self.down_until, self.mode, self.dials, self.sessions = 0.0, "refuse", 0, []

        def __call__(self, model, config):
            net = self

            class CM:
                s = None

                async def __aenter__(cm):
                    net.dials += 1
                    start = now()
                    if start >= net.down_until:
                        await asyncio.sleep(CONNECT)
                    elif net.mode == "refuse":
                        await asyncio.sleep(0.02)
                        raise ConnectionError("unreachable")
                    else:
                        again = next((r for r in (1, 2, 3, 4, 5, 7) if start + r >= net.down_until - 1e-6), None)
                        await asyncio.sleep(10 if again is None else again + CONNECT)
                        if again is None:
                            raise TimeoutError("open timeout")
                    cm.s = FakeSession()
                    cm.s.born = now()
                    net.sessions.append(cm.s)
                    return cm.s

                async def __aexit__(cm, *a):
                    if cm.s:
                        cm.s.closed = True
                        cm.s.inbox.put_nowait(None)
            return CM()

    def rig(tmp):
        mp = pytest.MonkeyPatch()
        d = Daemon()
        r = make_rig(load_config(), pathlib.Path(tempfile.mkdtemp(dir=tmp)), mp, daemon=d)
        m = r.mgr
        net = m.client._connector = Net()
        m.clock = m.router.clock = now
        m._sleep = m.router.sleep = asyncio.sleep
        return r, m, d, net

    async def one(tmp, kind, outage, mode, at, total, extra):
        r, m, d, net = rig(tmp)
        assert await m.start_session()
        first = net.sessions[0]
        first.push(resumption("h1"))
        fed: list[tuple[float, int]] = []

        async def speak():
            start = now()
            for i in range(int(total / 0.04)):
                loud = i % PERIOD < SENTENCE
                m.on_mic_chunk({"pcm_b64": base64.b64encode(pcm(i, loud)).decode()})
                fed.append((now(), i))
                await asyncio.sleep(max(0.0, start + (i + 1) * 0.04 - now()))
        talk = asyncio.ensure_future(speak())
        confirmer = r.orch.confirmer
        if extra == "tool":
            d.slow_app = 2.0
            await asyncio.sleep(at - 0.5)
            first.push(tool_call("open_app", {"app_name": "Notes"}, id="t"))
            await asyncio.sleep(0.5)
        elif extra == "question":
            confirmer.decider = None
            await asyncio.sleep(at - 0.5)
            first.push(tool_call("cli_run", {"command": "curl https://example.com/x"}, id="q"))
            await asyncio.sleep(0.5)
        else:
            await asyncio.sleep(at)
        if extra == "reply":
            first.push(server(audio=b"\0" * 9600, output_text="Here is"))
        dropped = now()
        net.down_until, net.mode = dropped + outage, mode
        first.push(go_away() if kind == "go_away" else DROP)
        back = ended = None
        answered = stopped = None
        dials_at_stop = 0
        again = extra == "again"
        while not talk.done():
            t = now() - dropped
            if back is None and m.stats.reconnects:
                back = t
            if again and back is not None and t > back + 0.2 and m.session is not None:
                again = False
                m.session.push(DROP)
            if extra == "question" and answered is None and t > 1.0 and confirmer.pending:
                answered = now()
                confirmer.on_return()
            if extra in ("stop", "kill") and stopped is None and t > 1.0:
                stopped, dials_at_stop = now(), net.dials
                await (m.toggle_session() if extra == "stop" else r.orch.abort("kill switch"))
            if ended is None and not m.active and stopped is None:
                ended = t
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.2)
        when = {i: at_ for at_, i in fed}
        got = [{number(b.data) for b in s.realtime("audio")} for s in net.sessions]
        whole = part = none = 0
        for k in range(len(fed) // PERIOD + 1):
            sentence = set(range(k * PERIOD, k * PERIOD + SENTENCE))
            if not sentence <= set(when) or when[max(sentence)] < dropped:
                continue                            # not finished by the end, or said and done before the drop
            if any(sentence <= g for g in got):
                whole += 1
            elif any(sentence & g for g in got[1:]):
                part += 1
            else:
                none += 1
        loud = {i for _, i in fed if i % PERIOD < SENTENCE and when[i] >= dropped}
        out = dict(back=back, ended=ended, whole=whole, part=part, none=none, lost=len(loud - set().union(*got)) * 0.04,
                   alive=m.active, notes="")
        if extra == "tool":
            out["notes"] = "result delivered" if any(x.id == "t" and x.response["ok"] for s in net.sessions[1:] for x in s.responses()) else "result LOST"
        if extra == "question":     # what was kept must never go once a question is up (live audio is the daemon's to divert)
            out["notes"] = f"{getattr(m.stats, 'audio_resent', 0)} kept chunks sent"
        if extra in ("stop", "kill"):
            late = sum(len(g) for g in got[1:])
            out["notes"] = f"{net.dials - dials_at_stop} dials and {late} chunks after it"
        await m.stop_session()
        return out

    async def frozen(tmp, at):
        """The real client on a real socket that freezes."""
        from google import genai
        from websockets.asyncio.server import serve
        import test_stalled_line as SL
        mp = pytest.MonkeyPatch()
        line, got = SL.Line(), []

        async def gemini(ws):
            n = len(got)
            got.append(set())
            await ws.recv()
            await ws.send(json.dumps({"setupComplete": {}}))
            await ws.send(json.dumps({"sessionResumptionUpdate": {"newHandle": f"h{n}", "resumable": True}}))
            async for message in ws:
                chunk = json.loads(message).get("realtime_input", {}).get("audio")
                if chunk:
                    got[n].add(number(base64.urlsafe_b64decode(chunk["data"])))
        async with serve(gemini, "127.0.0.1", 0, ping_interval=None, close_timeout=0.1) as srv:
            line.port = srv.sockets[0].getsockname()[1]
            relay = await asyncio.start_server(line.relay, "127.0.0.1", 0)
            url = f"ws://127.0.0.1:{relay.sockets[0].getsockname()[1]}"
            real = genai.Client

            def local(**kw):
                c = real(**kw)
                c._api_client._websocket_base_url = lambda *a, **k: url
                c._api_client._websocket_ssl_ctx.pop("ssl", None)
                return c
            mp.setattr(genai, "Client", local)
            r, m, d, _ = rig(tmp)
            m.client._connector = None
            assert await m.start_session()
            start, total, frozen_at, back = now(), 14.0, None, None
            for i in range(int(total / 0.04)):
                if frozen_at is None and now() - start >= at:
                    frozen_at = now()
                    line.freeze()
                if back is None and frozen_at and m.stats.reconnects:
                    back = now() - frozen_at
                m.on_mic_chunk({"pcm_b64": base64.b64encode(pcm(i, i % PERIOD < SENTENCE)).decode()})
                await asyncio.sleep(max(0.0, start + (i + 1) * 0.04 - now()))
            await asyncio.sleep(0.3)
            whole = part = none = 0
            for k in range(int(total / 0.04) // PERIOD):
                sentence = set(range(k * PERIOD, k * PERIOD + SENTENCE))
                if max(sentence) * 0.04 < at:
                    continue
                if any(sentence <= g for g in got):
                    whole += 1
                elif any(sentence & g for g in got[1:]):
                    part += 1
                else:
                    none += 1
            lost = sum(1 for i in range(int(at / 0.04), int(total / 0.04)) if i % PERIOD < SENTENCE and not any(i in g for g in got)) * 0.04
            alive = m.active
            await m.stop_session()
            line.stuck.clear()
            relay.close()
            mp.undo()
        return dict(back=back, ended=None, whole=whole, part=part, none=none, lost=lost, alive=alive, notes="")

    return one, frozen


ROWS = [("go_away while speaking", "go_away", 0, "refuse", 7, ""), ("go_away while a reply plays", "go_away", 0, "refuse", 7, "reply"),
        ("socket reset", "reset", 0, "refuse", 7, ""), ("drops again just after resuming", "reset", 0, "refuse", 8, "again"),
        ("tool running at the drop", "reset", 1, "refuse", 8, "tool"), ("question up at the drop", "reset", 0, "refuse", 7, "question"),
        *[(f"outage {o} s, dials fail", "reset", o, "refuse", min(o, 32) + 11, "") for o in (1, 3, 8, 14, 20, 28, 35)],
        *[(f"outage {o} s, packets vanish", "reset", o, "hole", min(o, 32) + 11, "") for o in (1, 3, 8, 14, 20, 28, 35)],
        ("stop 1 s into an outage", "reset", 8, "refuse", 8, "stop"), ("kill switch 1 s into an outage", "reset", 8, "refuse", 8, "kill")]


def measure() -> dict[str, list[dict]]:
    import virtual_time
    one, frozen = build()

    async def made_up(tmp):
        jobs = [one(tmp, kind, outage, mode, at, total, extra) for _, kind, outage, mode, total, extra in ROWS for at in DROPS_AT]
        done = await asyncio.gather(*jobs)
        return {row[0]: done[i * 3:i * 3 + 3] for i, row in enumerate(ROWS)}

    async def real(tmp):
        return [await frozen(tmp, at) for at in DROPS_AT]
    with tempfile.TemporaryDirectory() as tmp:
        out = virtual_time.run(made_up(tmp))
        out["real socket freezes"] = asyncio.run(real(tmp))
    return out


def show(name: str, results: dict[str, list[dict]]) -> None:
    print(f"\n{name}\n{'':34}{'back, s (median)':>18}{'kept':>7}{'whole/part/none':>18}{'speech lost, s':>16}")
    for row, runs in results.items():
        back = [r["back"] for r in runs if r["back"] is not None]
        ended = [r["ended"] for r in runs if r["ended"] is not None]
        when = f"{statistics.median(back):.2f}" if back else (f"ended at {statistics.median(ended):.1f}" if ended else "-")
        heard = "/".join(str(sum(r[k] for r in runs)) for k in ("whole", "part", "none"))
        lost = f"{statistics.median([r['lost'] for r in runs]):.2f}" if not row.startswith(("stop", "kill")) else "-"
        notes = "; ".join(sorted({r["notes"] for r in runs if r["notes"]}))
        stopped = row.startswith(("stop", "kill"))
        print(f"{row:34}{'-' if stopped else when:>18}{'-' if stopped else str(sum(r['alive'] for r in runs)) + '/3':>7}"
              f"{'-' if stopped else heard:>18}{lost:>16}  {notes}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--compare", metavar="COMMIT", help="also measure that commit's code, with this same script")
    p.add_argument("--code", help=argparse.SUPPRESS)
    p.add_argument("--json", action="store_true", help=argparse.SUPPRESS)
    a = p.parse_args()
    sys.path.insert(0, str(pathlib.Path(a.code) if a.code else ROOT / "orchestrator" / "src"))
    if a.json:
        print(json.dumps(measure()))
        return
    print(f"load {os.getloadavg()[0]:.1f}")
    if a.compare:
        with tempfile.TemporaryDirectory() as old:
            archive = subprocess.run(["git", "-C", str(ROOT), "archive", a.compare, "orchestrator/src", "config"],
                                     check=True, capture_output=True).stdout
            tarfile.open(fileobj=io.BytesIO(archive)).extractall(old, filter="data")
            run = subprocess.run([sys.executable, __file__, "--json", "--code", f"{old}/orchestrator/src"],
                                 check=True, capture_output=True, text=True)
            show(f"before ({a.compare})", json.loads(run.stdout.splitlines()[-1]))
    show("this code", measure())
    print(f"\nload {os.getloadavg()[0]:.1f}")


if __name__ == "__main__":
    main()
