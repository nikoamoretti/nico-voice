"""Defects found in the December 2026 audit. Each test failed before its fix."""
import asyncio
import json
import os
import subprocess
import threading
import time
from types import SimpleNamespace as NS

import pytest

from voice_os.brain.tier0_aliases import DAGExecutor
from voice_os.compiler.trace_compiler import CompileRefused, Trace, TraceCompiler, TraceStep, TraceStore
from voice_os.drivers.cdp_driver import CDPDriver
from voice_os.drivers.lsp_driver import LSPDriver
from voice_os.ipc_client import DaemonClient
from voice_os.main import Confirmer, build, run_skydive
from voice_os.plan import Assertion, Step

from fakes import FakeBrowser, FakeDaemon, frame_meta
from live_fakes import DROP, server, tool_call, tool_calls
from skydive_rig import make_rig, spin
from test_ipc_client import fake_server, short_sock


@pytest.fixture()
def rig(cfg, tmp_path, monkeypatch):
    return lambda **kw: make_rig(cfg, tmp_path, monkeypatch, **kw)


async def live(rig, **kw):
    r = rig(**kw)
    assert await r.mgr.start_session()
    await spin()
    return r, r.conn.sessions[-1]


def captures(r):
    return [p for m, p in r.daemon.calls if m == "screen.capture_frame"]


# -- what the model sees after an action ----------------------------------------------------------------
async def test_the_result_of_an_action_is_shown_even_when_the_frame_budget_is_spent(rig):
    r, s = await live(rig)
    r.mgr._frame_times.extend([r.clock()] * r.mgr.s.video_max_frames_per_minute)
    r.daemon.frames = [frame_meta("after-click")]
    before = len(s.realtime("video"))
    await r.mgr._settle_frame()
    assert len(s.realtime("video")) == before + 1
    assert not await r.mgr._send_frame()                    # the cap still holds for the video loop itself
    await r.mgr.stop_session()


async def test_captures_say_which_frame_the_model_saw_last(rig):
    """The desktop agent takes its own screenshots, so "changed since the last capture" is not "changed since the model looked"."""
    r, s = await live(rig, frames=[frame_meta("first"), frame_meta("second")])
    await r.mgr.tick_video()
    await r.mgr.tick_video()
    assert [c.get("since_hash") for c in captures(r)[1:]] == ["first", "second"]
    await r.mgr.stop_session()


async def test_results_a_new_conversation_cannot_place_are_told_as_a_note(rig):
    """Reconnected without a handle: a tool response with an id that conversation never issued is an error to the server."""
    gate = asyncio.Event()

    class Slow(FakeDaemon):
        async def call(self, method, timeout=10.0, **params):
            if method == "app.open":
                self.calls.append((method, params))
                await gate.wait()
                return {"ok": True, "output": "SECRET PAGE TEXT"}
            return await super().call(method, timeout, **params)

    r, s = await live(rig, daemon=Slow())
    s.push(server(input_text="open notes"))
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="old")); await spin()
    s.push(DROP); await spin(200)
    fresh = r.conn.sessions[-1]
    assert fresh is not s
    gate.set(); await spin(200)
    assert fresh.responses() == []
    notes = [kw["turns"].parts[0].text for k, kw in fresh.sent if k == "client_content"]
    assert any("open_app" in n and "done" in n for n in notes) and not any("SECRET" in n for n in notes)
    await r.mgr.stop_session()


async def test_the_activity_log_has_the_real_duration(rig):
    r, s = await live(rig)
    seen = []
    r.orch.note = lambda source, heard, res=None, why="": seen.append(res)
    s.push(server(input_text="open notes")); await spin()
    r.clock.advance(1.5)
    s.push(tool_call("open_app", {"app_name": "Notes"}, id="o")); await spin(200)
    s.push(server(output_text="Opened.", turn_complete=True)); await spin()
    assert seen and seen[-1].ms == pytest.approx(1500, abs=1)
    await r.mgr.stop_session()


async def test_the_microphone_and_gemini_are_opened_together(rig):
    release = asyncio.Event()

    class SlowMic(FakeDaemon):
        async def call(self, method, timeout=10.0, **params):
            if method == "live_audio.start":
                self.calls.append((method, params))
                await release.wait()
                return {"ok": True}
            return await super().call(method, timeout, **params)

    r = rig(daemon=SlowMic())
    starting = asyncio.ensure_future(r.mgr.start_session()); await spin()
    assert len(r.conn.sessions) == 1                        # connecting has not waited for the microphone
    release.set()
    assert await starting and r.mgr.active
    await r.mgr.stop_session()


async def test_a_microphone_that_will_not_open_leaves_no_connection(rig):
    class NoMic(FakeDaemon):
        async def call(self, method, timeout=10.0, **params):
            if method == "live_audio.start":
                raise RuntimeError("microphone permission not granted")
            return await super().call(method, timeout, **params)

    r = rig(daemon=NoMic())
    assert await r.mgr.start_session() is False
    assert not r.mgr.active and not r.mgr.is_open and all(s.closed for s in r.conn.sessions)


async def test_a_scroll_by_nothing_is_an_error(rig):
    r, s = await live(rig)
    s.push(tool_call("scroll_xy", {"x": 500, "y": 500}, id="z")); await spin(150)
    assert s.responses()[-1].response["ok"] is False
    assert not [m for m in r.daemon.names() if m == "hid.scroll"]
    await r.mgr.stop_session()


async def test_looking_an_app_up_does_not_stop_the_audio(rig, monkeypatch):
    import voice_os.brain.phonetic as ph
    where = []
    monkeypatch.setattr(ph, "spotlight_find_app", lambda name, **kw: where.append(threading.current_thread()) or None)
    r = rig()
    r.mgr.router.find_app = type(r.mgr.router).find_app
    await r.mgr.router.to_step("open_app", {"app_name": "Zzyzx Qwerty"}, "c")
    assert where and where[0] is not threading.main_thread()


# -- the orchestrator -----------------------------------------------------------------------------------
@pytest.fixture()
def orch(cfg, tmp_path):
    async def yes(_diff):
        return True
    return build(cfg, FakeDaemon(), confirm_decider=yes, use_llama=False, traces_path=str(tmp_path / "t.db"),
                 snapshot_dir=str(tmp_path / "snaps"), supervised=True)


def touch(sid, path):
    return Step(id=sid, driver="cli", cmd=["touch", str(path)], mutating=True, tier_hint=1)


@pytest.fixture()
def snapshotting(orch, monkeypatch):
    """Every step is one the gate wants a copy of "/x" (and "/y") for; nothing is really run."""
    from voice_os.safety.policy_gate import Decision, Verdict
    paths = {"now": ["/x"]}
    monkeypatch.setattr(orch.gate, "evaluate", lambda a, c: Decision(Verdict.SNAPSHOT, 1, ["r"], snapshot_paths=list(paths["now"])))
    orch.copied = []
    monkeypatch.setattr(orch.snapshots, "snapshot", lambda tid, p: orch.copied.append((threading.current_thread(), p)))

    async def ran(a, step, d):
        return {"ok": True, "output": ""}
    monkeypatch.setattr(orch, "_dispatch", ran)
    orch.paths = paths
    return orch


async def test_two_steps_of_one_task_may_touch_the_same_file(snapshotting):
    o = snapshotting
    task = o.new_task("t", "u")
    res = await asyncio.wait_for(o._run_steps(task, [touch("a", "/x"), touch("b", "/x")]), 2)
    assert res.ok


async def test_a_live_tool_call_gives_its_file_locks_back(snapshotting):
    o = snapshotting
    for n in range(2):                                      # the conversation calls run_step directly, one request after another
        s = touch(f"s{n}", "/x")
        await asyncio.wait_for(o.run_step(o.new_task(f"t{n}", "u"), s, {"cmd": s.cmd, "args": {}}, {}), 2)


async def test_a_task_cancelled_while_waiting_for_a_lock_keeps_none(snapshotting):
    o = snapshotting
    o.paths["now"] = ["/x", "/y"]
    await o._lock_for("/y").acquire()                       # someone else is busy with /y
    waiting = asyncio.ensure_future(o._run_steps(o.new_task("t", "u"), [touch("a", "/x")])); await spin()
    waiting.cancel()
    await asyncio.gather(waiting, return_exceptions=True)
    assert not o._lock_for("/x").locked()


async def test_copying_files_aside_does_not_stop_the_audio(snapshotting):
    o = snapshotting
    await o._run_steps(o.new_task("t", "u"), [touch("a", "/x")])
    assert o.copied and o.copied[0][0] is not threading.main_thread()


async def test_two_questions_are_asked_one_after_the_other():
    d = FakeDaemon()
    c = Confirmer(d, ["confirm"])
    one, two = asyncio.ensure_future(c.ask("first")), asyncio.ensure_future(c.ask("second"))
    await spin()
    assert [h[3].split("\n")[-1] for h in d.huds if h[1] == "confirm"] == ["first"]
    c.offer_transcript("confirm"); await spin()
    assert one.done() and one.result() is True and not two.done() and c.pending
    c.offer_transcript("cancel"); await spin()
    assert two.result() is False


async def test_finished_tasks_are_not_kept_forever(orch, monkeypatch):
    async def quick(utterance, source="voice"):
        return utterance
    monkeypatch.setattr(orch, "handle", quick)
    for i in range(300):
        last = orch.submit(f"u{i}")
        await spin(4)
    assert len(orch.tasks) < 100
    assert await orch.wait(last) == "u299"


async def test_the_state_after_an_action_is_never_the_state_before_it():
    """The event proving the action landed may arrive before anyone waits for it, and an unrelated one may arrive first."""
    state, events = {"n": 0}, asyncio.Queue()

    async def run(step, resolved, results):
        return {"ok": True}

    async def read():
        return dict(state)

    async def settle():
        await events.get()
        state["n"] += 1

    events.put_nowait("unrelated"); events.put_nowait("the one")
    ex = DAGExecutor(run, read, settle)
    res = await asyncio.wait_for(ex.run([Step(id="a", driver="ax", op="press", args={}, mutating=True,
                                              post=[Assertion(key="n", op="eq", value=2)])]), 2)
    assert res.ok, res.error


async def test_a_change_on_screen_empties_the_cached_snapshot(orch):
    d = DaemonClient("/nowhere")
    d._latest, d._latest_ts = {"seq": 1}, time.monotonic()
    orch.daemon = d
    orch.on_world_changed({})
    assert d.cached_snapshot(10) is None


async def test_the_program_ends_when_the_daemon_goes_away(cfg, rig):
    path = short_sock("gone.sock")
    writers = []

    async def h(reader, writer):
        writers.append(writer)
        while line := await reader.readline():
            req = json.loads(line)
            writer.write((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"ok": True}}) + "\n").encode())
    srv = await fake_server(path, h)
    r = rig()
    d = DaemonClient(path)
    await d.connect()
    r.orch.daemon = r.mgr.daemon = d
    running = asyncio.ensure_future(run_skydive(r.orch, cfg))
    await asyncio.sleep(0.1)
    assert not running.done()
    writers[0].close(); srv.close()
    await asyncio.wait_for(running, 2)
    await d.close()


# -- the socket to the daemon --------------------------------------------------------------------------
async def test_one_bad_listener_does_not_end_the_connection():
    path = short_sock("h.sock")

    async def h(reader, writer):
        while line := await reader.readline():
            req = json.loads(line)
            writer.write((json.dumps({"jsonrpc": "2.0", "method": "world.changed", "params": {}}) + "\n").encode())
            writer.write((json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": 1}) + "\n").encode())
    srv = await fake_server(path, h)
    c = DaemonClient(path)
    c.on("world.changed", lambda p: p["missing"])
    await c.connect()
    assert await c.call("a", timeout=1) == 1
    assert await c.call("b", timeout=1) == 1
    await c.close(); srv.close()


async def test_a_call_after_the_daemon_left_fails_at_once():
    path = short_sock("l.sock")

    async def h(reader, writer):
        writer.close()
    srv = await fake_server(path, h)
    c = DaemonClient(path)
    await c.connect()
    await asyncio.sleep(0.05)
    t0 = time.monotonic()
    with pytest.raises(ConnectionError):
        await c.call("x", timeout=3)
    assert time.monotonic() - t0 < 0.5 and not c._pending
    await c.close(); srv.close()


# -- learning, browser, language servers ---------------------------------------------------------------
def test_an_element_number_is_never_learned(tmp_path):
    """e5 is whatever happened to be fifth on that screen: a compiled "press e5" would later press something else."""
    store = TraceStore(str(tmp_path / "t.db"))
    for _ in range(3):
        store.log(Trace("t1:ax_press", "press send", [TraceStep("ax", "press", {"element": "e5"}, None, 1)], {}, True, 1))
    with pytest.raises(CompileRefused):
        TraceCompiler(store).compile("t1:ax_press")


async def test_a_browser_that_died_is_started_again():
    made = []

    async def factory():
        made.append(FakeBrowser())
        return made[-1]
    d = CDPDriver(transport_factory=factory)
    await d.new_tab("https://example.com")
    await made[0].inbox.put(None); await spin()             # the browser process is gone
    r = await asyncio.wait_for(d.new_tab("https://example.com"), 2)
    assert r["ok"] and len(made) == 2
    await d.close()


async def test_waiting_for_a_page_change_leaves_no_listener():
    b = FakeBrowser()

    async def factory():
        return b
    d = CDPDriver(transport_factory=factory)
    await d.wait_for_mutation(timeout=0.01)
    assert d.client._events == []
    await d.close()


async def test_a_language_server_still_starting_is_stopped_on_the_way_out(tmp_path):
    d = LSPDriver(servers={"python": ["/bin/cat"]})         # never answers "initialize"
    d.warm(str(tmp_path))
    await asyncio.sleep(0.2)

    def mine():
        return subprocess.run(["pgrep", "-P", str(os.getpid()), "-x", "cat"], capture_output=True, text=True).stdout.split()
    assert mine()
    await d.close()
    await asyncio.sleep(0.1)
    assert not mine()


async def test_a_cancelled_command_does_not_keep_running():
    """A spoken "stop" or a hand on the mouse cancels the task: its process must go too, or not even the kill switch knows it."""
    from voice_os.drivers.cli_driver import CLIDriver
    d = CLIDriver(sandbox=False)
    t = asyncio.ensure_future(d.run(["/bin/sh", "-c", "/bin/sleep 30 & /bin/sleep 30 & wait"]))
    while not d._live:
        await asyncio.sleep(0.01)
    group = next(iter(d._live)).pid
    await asyncio.sleep(0.2)

    def left():
        return subprocess.run(["pgrep", "-g", str(group), "sleep"], capture_output=True, text=True).stdout.split()
    assert len(left()) == 2
    t.cancel()
    await asyncio.gather(t, return_exceptions=True)
    await asyncio.sleep(0.1)
    survivors = left()
    subprocess.run(["pkill", "-KILL", "-g", str(group)])
    assert not survivors


# -- controls are what they are now, not what they were ------------------------------------------------
async def test_a_click_is_judged_by_labels_read_now_and_other_tools_read_none(rig):
    r = rig()
    asked = []

    async def world(tree=False, fresh=False):
        asked.append((tree, fresh))
        return r.daemon.snap()
    r.orch.world = world
    for name, args in (("click_xy", {"x": 500, "y": 500}), ("type_text", {"text": "a"}), ("open_url", {"url": "example.com"}),
                       ("scroll_xy", {"x": 5, "y": 5, "dy": -3})):
        await r.mgr.router.to_step(name, args, name)
    assert asked == [(True, True), (True, True), (False, False), (False, False)]


async def test_setting_a_value_uses_the_name_the_daemon_knows_and_checks_the_control(rig):
    r = rig()
    step = await r.mgr.router.to_step("ax_action", {"element_id": "e3", "action": "set_value", "value": "x"}, "c")
    task = r.orch.new_task("t", "type x in search")
    await r.orch.run_step(task, step, {"cmd": None, "args": step.args}, {})
    sent = next(p for m, p in r.daemon.calls if m == "ax.perform")
    assert sent["attribute"] == "value" and sent["expect_label"] == "Search"


def test_part_of_an_app_name_plus_another_word_is_not_that_app():
    """ "show me my private key" opened SuperNicoPrivate: "key" was simply ignored."""
    from voice_os.brain.phonetic import PhoneticAppIndex
    idx = PhoneticAppIndex(["SuperNicoPrivate", "Google Chrome", "Notes", "Visual Studio Code"])
    assert idx.resolve("my private key") is None and idx.resolve("the studio lights") is None
    for said, app in (("private", "SuperNicoPrivate"), ("super nico private", "SuperNicoPrivate"), ("super nico", "SuperNicoPrivate"),
                      ("chrome", "Google Chrome"), ("google chrome", "Google Chrome"), ("crumb", "Google Chrome"), ("notes", "Notes"),
                      ("visual studio", "Visual Studio Code")):
        hit = idx.resolve(said)
        assert hit and hit.app == app, said


async def test_the_log_says_whether_talk_was_answered_and_what_a_mouse_move_stopped(rig, tmp_path):
    """22 Dec 2026: seven lines said only "ignored (talk)" and one only "takeover", so nothing could be learned from them."""
    r = rig()
    notes = []
    r.orch.note = lambda source, heard, res=None, why="": notes.append((heard, why, res.message if res else ""))
    m = r.mgr
    m._new_task("tell me a private thing")
    m._reply = ["Sure, ", "here it is."]
    m._log_turn()
    m._new_task("murmur")
    m._log_turn()
    assert [n[1] for n in notes] == ["talk, answered in 4 words", "talk, no answer"]
    assert "here it is" not in str(notes)
    m._new_task("open the thread")
    m.active, m._current = True, NS(id="c1", name="run_desktop_task", args={"goal": "open the thread"})
    m._exec = asyncio.ensure_future(asyncio.sleep(30))
    m.on_user_takeover()
    assert m._did == ["mouse moved, stopped run_desktop_task(goal=open the thread)"]
    await asyncio.sleep(0)
