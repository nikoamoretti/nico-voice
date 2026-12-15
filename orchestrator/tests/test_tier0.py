import asyncio
import time

import pytest

from voice_os.brain.tier0_aliases import DAGExecutor, MutationBlocked, Tier0, normalize
from voice_os.plan import Assertion, Step


@pytest.fixture(scope="module")
def t0(cfg):
    return Tier0(cfg.aliases)


def test_at_least_25_aliases(cfg):
    assert len(cfg.aliases["aliases"]) >= 25


def test_exact_and_filler_words(t0):
    assert t0.match("battery").alias_id == "battery"
    assert t0.match("Hey, could you please open Safari?").alias_id == "open_safari"
    assert t0.match("what's open").alias_id == "whats_open"
    assert t0.match("undo last").alias_id == "undo_last"


def test_fuzzy_read_only_but_stricter_for_mutations(t0):
    assert t0.match("git statu").alias_id == "git_status"           # asr typo, read-only
    m = t0.match("volume upp")
    assert m is None or m.alias_id == "volume_up"
    assert t0.match("delete everything") is None
    assert t0.match("open the pod bay doors") is None


def test_lookup_is_fast(t0):
    t = time.perf_counter()
    for _ in range(200):
        t0.match("battery")
        t0.match("gibberish words here")
    per = (time.perf_counter() - t) / 400 * 1000
    assert per < 5, f"{per:.2f} ms per match"


def test_read_only_flag_only_for_pure_reads(t0):
    assert t0.match("battery").read_only
    assert t0.match("git status").read_only
    assert not t0.match("mute").read_only
    assert not t0.match("screenshot").read_only


def test_compiled_template_with_slot(t0):
    steps = [Step(id="a", driver="cli", cmd=["open", "-g", "-a", {"$slot": "app"}], mutating=True, trusted=True, tier_hint=1)]
    t0.add_compiled("open_app_x", "launch {app}", steps, False)
    m = t0.match("launch Notes")
    assert m and m.slots == {"app": "notes"} and m.compiled


async def test_dag_executor_overhead_under_5ms_and_parallel_reads():
    calls = []
    async def runner(step, resolved, results):
        calls.append(step.id)
        await asyncio.sleep(0.05)
        return {"ok": True, "output": step.id}
    steps = [Step(id=f"r{i}", driver="cli", cmd=["date"], mutating=False, tier_hint=0, trusted=True) for i in range(4)]
    res = await DAGExecutor(runner).run(steps)
    assert res.ok and len(calls) == 4
    assert sum(o.ms for o in res.outcomes) / 4 > 40
    assert res.overhead_ms < 5, res.overhead_ms
    # 4 x 50 ms in parallel is ~50 ms, not 200
    t = time.perf_counter()
    await DAGExecutor(runner).run(steps)
    assert time.perf_counter() - t < 0.15


async def test_refs_flow_between_steps():
    seen = {}
    async def runner(step, resolved, results):
        seen[step.id] = resolved
        return {"output": "hello"}
    s1 = Step(id="s1", driver="cli", cmd=["echo"], mutating=False)
    s2 = Step(id="s2", driver="cli", cmd=["echo", {"$ref": "s1.output"}], deps=["s1"], mutating=False)
    await DAGExecutor(runner).run([s1, s2])
    assert seen["s2"]["cmd"] == ["echo", "hello"]


async def test_precondition_failure_stops_before_running():
    ran = []
    async def runner(step, resolved, results):
        ran.append(step.id); return {}
    async def state(): return {"frontmost": {"name": "Finder"}}
    s = Step(id="a", driver="ax", op="press", pre=[Assertion(key="frontmost.name", value="Safari")], mutating=True)
    res = await DAGExecutor(runner, state).run([s])
    assert not res.ok and not ran and "precondition" in res.error


async def test_read_only_mode_blocks_every_mutating_step():
    ran = []
    async def runner(step, resolved, results):
        ran.append(step.id); return {}
    steps = [Step(id="ok", driver="cli", cmd=["date"], mutating=False, tier_hint=0),
             Step(id="bad", driver="cli", cmd=["open", "-a", "Notes"], mutating=True, tier_hint=1)]
    with pytest.raises(MutationBlocked):
        await DAGExecutor(runner).run(steps, allow_mutating=False)
    assert "bad" not in ran
