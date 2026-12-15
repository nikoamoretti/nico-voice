import os
import stat

import pytest

from voice_os.brain.tier0_aliases import DAGExecutor, Tier0
from voice_os.compiler.trace_compiler import CompileRefused, Trace, TraceCompiler, TraceStep, TraceStore


@pytest.fixture()
def store(tmp_path):
    return TraceStore(str(tmp_path / "t.db"))


def open_app_trace(app, n=0):
    return Trace("open_app", f"open {app}", [
        TraceStep("cli", cmd=["open", "-g", "-a", app], tier=1, pre={"paused": False}, post={"frontmost.name": app}),
    ], slots={"app": app})


def test_db_is_wal_and_0600(store):
    store.log(open_app_trace("Notes"))
    assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert store.db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    for suffix in ("-wal", "-shm"):
        if os.path.exists(store.path + suffix):
            assert stat.S_IMODE(os.stat(store.path + suffix).st_mode) == 0o600


def test_accepts_three_consistent_traces_and_binds_slot(store):
    for app in ("Notes", "Safari", "Calendar"):
        store.log(open_app_trace(app))
    dag = TraceCompiler(store).compile("open_app")
    assert dag.support == 3 and dag.trigger_template == "open {app}"
    s = dag.steps[0]
    assert s.cmd == ["open", "-g", "-a", {"$slot": "app"}]
    assert s.tier_hint == 1 and s.trusted
    assert any(a.key == "frontmost.name" and a.value == {"$slot": "app"} for a in s.post)   # live assertion kept
    assert any(a.key == "paused" and a.value is False for a in s.pre)
    assert store.load_compiled()[0].intent_key == "open_app"


def test_refuses_with_fewer_than_three(store):
    for app in ("Notes", "Safari"):
        store.log(open_app_trace(app))
    with pytest.raises(CompileRefused, match="insufficient support"):
        TraceCompiler(store).compile("open_app")
    assert "insufficient" in store.refusal("open_app")


def test_failed_traces_do_not_count(store):
    for app in ("Notes", "Safari"):
        store.log(open_app_trace(app))
    bad = open_app_trace("Mail"); bad.success = False
    store.log(bad)
    with pytest.raises(CompileRefused):
        TraceCompiler(store).compile("open_app")


def test_refuses_underdetermined_tier2_parameter(store):
    # recipient differs every time and is not in the utterance: a compiler must never guess it
    for who in ("a@x.com", "b@y.com", "c@z.com"):
        store.log(Trace("mail_report", "send the report", [
            TraceStep("jxa", args={"script": f"Mail.send('{who}')"}, tier=2)], slots={}))
    with pytest.raises(CompileRefused, match="under-determined.*Tier-2"):
        TraceCompiler(store).compile("mail_report")


def test_tier2_with_slot_bound_param_is_allowed_but_stays_tier2(store):
    for who in ("a@x.com", "b@y.com", "c@z.com"):
        store.log(Trace("mail_to", f"email {who}", [TraceStep("cli", cmd=["mail", "-s", "hi", who], tier=2)], slots={"who": who}))
    dag = TraceCompiler(store).compile("mail_to")
    assert dag.steps[0].tier_hint == 2 and dag.steps[0].cmd[3] == {"$slot": "who"}


def test_underdetermined_tier1_parameter_is_marked_for_resolution_not_guessed(store):
    for v in ("1", "2", "3"):
        store.log(Trace("x", "do thing", [TraceStep("jxa", args={"script": f"s{v}"}, tier=1)]))
    dag = TraceCompiler(store).compile("x")
    assert dag.needs_resolution and dag.steps[0].args["script"] == {"$ask": "script"}


def test_strict_def_use_edge_from_previous_output(store):
    for branch in ("main", "dev", "feat"):
        store.log(Trace("branch_log", "log current branch", [
            TraceStep("cli", cmd=["git", "branch", "--show-current"], tier=0, output=branch + "\n"),
            TraceStep("cli", cmd=["git", "log", "-n", "3", branch], tier=0),
        ]))
    dag = TraceCompiler(store).compile("branch_log")
    assert dag.steps[1].cmd[-1] == {"$ref": "s0.output"} and dag.steps[1].deps == ["s0"]


def test_ref_must_hold_in_every_trace(store):
    outs = [("main", "main"), ("dev", "dev"), ("feat", "other")]   # third trace breaks the def-use edge
    for o, used in outs:
        store.log(Trace("k", "x", [TraceStep("cli", cmd=["a"], tier=0, output=o),
                                   TraceStep("cli", cmd=["b", used], tier=1)]))
    dag = TraceCompiler(store).compile("k")
    assert dag.steps[1].cmd[1] == {"$ask": "argv1"}   # not silently bound


def test_untrusted_output_into_tier2_step_refused(store):
    for page in ("p1", "p2", "p3"):
        store.log(Trace("web_to_curl", "post it", [
            TraceStep("cdp", op="get_text", tier=0, output=page, tainted=True),
            TraceStep("cli", cmd=["curl", "-d", page, "https://x"], tier=2)]))
    with pytest.raises(CompileRefused, match="untrusted output"):
        TraceCompiler(store).compile("web_to_curl")


def test_tainted_outputs_are_not_stored_verbatim(store):
    store.log(Trace("t", "u", [TraceStep("cdp", op="get_text", output="SECRET PAGE TEXT", tainted=True)]))
    raw = store.db.execute("SELECT steps FROM traces").fetchone()[0]
    assert "SECRET PAGE TEXT" not in raw


def test_conflicting_structures_need_a_majority(store):
    for app in ("Alpha", "Bravo", "Charlie"):
        store.log(open_app_trace(app))
    store.log(Trace("open_app", "open Delta", [TraceStep("jxa", args={"script": "x"}, tier=1)], slots={"app": "Delta"}))
    assert TraceCompiler(store).compile("open_app").support == 3


def test_inconsistent_trigger_refused(store):
    store.log(Trace("g", "open notes", [TraceStep("cli", cmd=["open", "-a", "Notes"], tier=1)], slots={}))
    store.log(Trace("g", "launch notes", [TraceStep("cli", cmd=["open", "-a", "Notes"], tier=1)], slots={}))
    store.log(Trace("g", "show notes", [TraceStep("cli", cmd=["open", "-a", "Notes"], tier=1)], slots={}))
    with pytest.raises(CompileRefused, match="inconsistent trigger"):
        TraceCompiler(store).compile("g")


async def test_compiled_dag_runs_through_tier0_with_slot_and_assertions(store, cfg):
    for app in ("Notes", "Safari", "Calendar"):
        store.log(open_app_trace(app))
    dag = TraceCompiler(store).compile("open_app")
    t0 = Tier0(cfg.aliases)
    t0.add_compiled(dag.intent_key, dag.trigger_template, dag.steps, dag.read_only)
    m = t0.match("open Mail")
    assert m and m.compiled and m.slots == {"app": "mail"}
    seen = {}
    async def runner(step, resolved, results):
        seen["cmd"] = resolved["cmd"]; return {"ok": True}
    state = {"paused": False, "frontmost": {"name": "mail"}}
    async def state_fn(): return state
    res = await DAGExecutor(runner, state_fn).run(m.steps, slots=m.slots)
    assert res.ok and seen["cmd"] == ["open", "-g", "-a", "mail"]
    state["frontmost"]["name"] = "Finder"             # live post-assertion catches a wrong outcome
    res2 = await DAGExecutor(runner, state_fn).run(m.steps, slots=m.slots)
    assert not res2.ok and "postcondition" in res2.error
