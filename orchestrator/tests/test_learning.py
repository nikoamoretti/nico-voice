"""When a learnt command is compiled: counted in the database, never by loading its whole history (typed and offline mode only)."""
import json
import random
from types import SimpleNamespace

import pytest

from voice_os.brain.tier0_aliases import DAGResult, StepOutcome, Tier0
from voice_os.compiler.trace_compiler import CompileRefused, Trace, TraceCompiler, TraceStep, TraceStore
from voice_os.main import Orchestrator, TaskRun
from voice_os.plan import Step

APPS = ("Notes", "Safari", "Mail", "Maps")
CORRUPT = ("{not json", "null", '[{"driver":"cli","no_such_field":1}]', "[1]", "")


class Learner:
    """`Orchestrator._learn` on a store of its own, without the rest of the assistant."""
    def __init__(self, path, aliases):
        self.traces = TraceStore(str(path))
        self.compiler = TraceCompiler(self.traces)
        self.tier0, self.metrics = Tier0(aliases), {"compiled": 0}
        self.loads = 0
        load = self.traces.traces_for

        def counted(*a, **kw):
            self.loads += 1
            return load(*a, **kw)
        self.traces.traces_for = counted

    learn = Orchestrator._learn

    def learnt(self):
        """Everything learning leaves behind."""
        return (self.traces.db.execute("SELECT intent_key,dag,refused FROM compiled ORDER BY intent_key").fetchall(), self.metrics["compiled"],
                [(p.pattern, s, a) for p, s, a in self.tier0.templates],
                {k: (v.phrase, [s.model_dump() for s in v.steps], v.read_only) for k, v in self.tier0.aliases.items() if v.compiled})


class LoadsToCount(Learner):
    """The rule as it was until 25 Dec 2026, to compare with: every trace loaded to know how many there are."""
    def learn(self, intent_key, utterance, dag, task, slots, source_tier):
        steps = []
        for o in dag.outcomes:
            d = task.decisions.get(o.step.id)
            out = o.result.get("output") if isinstance(o.result, dict) else None
            steps.append(TraceStep(o.step.driver, o.step.op, dict(o.step.args), [str(c) for c in o.step.cmd] if o.step.cmd else None,
                                   d.tier if d else 0, out, bool(d and d.taint_source), {"paused": False}, {}))
        self.traces.log(Trace(intent_key, utterance, steps, slots, True, source_tier))
        n = len(self.traces.traces_for(intent_key))
        if n >= 3 and (n == 3 or n % 5 == 0):
            try:
                dag_c = self.compiler.compile(intent_key)
                if not dag_c.needs_resolution:
                    self.tier0.add_compiled(dag_c.intent_key, dag_c.trigger_template, dag_c.steps, dag_c.read_only)
                    self.metrics["compiled"] += 1
            except CompileRefused:
                pass


def command(rnd, shapes):
    """One command that worked: (utterance, outcomes, gate decisions, slots)."""
    app, shape = rnd.choice(APPS), rnd.choice(shapes)
    say = rnd.choice(("open", "open", "open", "launch")) if shape == "loose" else "open"
    tier, taint = rnd.choice((0, 1, 1, 2)), rnd.choice(("", "", "web_page"))
    if shape == "app":
        steps = [Step(id="s0", driver="cli", cmd=["open", "-a", app])]
    elif shape == "loose":
        steps = [Step(id="s0", driver="cli", cmd=["open", "-a", app, str(rnd.randrange(3))])]
    elif shape == "asks":                               # the same words, another value each time: never guessed
        return "note it", [StepOutcome(Step(id="s0", driver="cli", cmd=["note", str(rnd.random())]), True)], {}, {}
    elif shape == "ref":
        steps = [Step(id="s0", driver="cli", cmd=["which", "x"]), Step(id="s1", driver="cli", cmd=["show", app], deps=["s0"])]
    elif shape == "number":
        steps = [Step(id="s0", driver="ax", op="press", args={"element": "e5"})]
    else:
        steps = []
    outs = [StepOutcome(s, True, {"output": app + "\n"} if rnd.random() < 0.8 else None) for s in steps]
    decisions = {s.id: SimpleNamespace(tier=tier, taint_source=taint) for s in steps if rnd.random() < 0.95}
    return f"{say} {app}", outs, decisions, {"app": app} if shape != "loose" or rnd.random() < 0.8 else {}


def history(seed, tmp_path, aliases):
    """The same made-up past learnt by both rules. Says what happened, for the test to know it met every kind of case."""
    rnd = random.Random(seed)
    sides = [cls(tmp_path / f"{cls.__name__}{seed}.db", aliases) for cls in (LoadsToCount, Learner)]
    old, new = sides
    keys = [f"t{i}" for i in range(rnd.choice((1, 1, 2, 3)))]
    shapes = {k: rnd.choice((["app"], ["app"], ["app", "app", "app", "loose"], ["loose"], ["ref"], ["number"], ["asks"], ["app", "ref"], ["none"])) for k in keys}
    with_corrupt, seen, broken = rnd.random() < 0.2, {"commands": 0, "raised_old": 0, "raised_new": 0}, set()
    if rnd.random() < 0.3:                              # compiled in an earlier session
        for s in sides:
            for app in APPS[:3]:
                s.traces.log(Trace(keys[0], f"start {app}", [TraceStep("cli", cmd=["open", app], tier=1)], {"app": app}))
            s.compiler.compile(keys[0])
    last = None
    for _ in range(rnd.randrange(1, 32)):
        key, what = rnd.choice(keys), rnd.random()
        if what < 0.12:                                 # a failed one, or one with a success nobody writes today
            ok = rnd.choice((0, 0, None, 2))
            for s in sides:
                s.traces.db.execute("INSERT INTO traces(ts,intent_key,utterance,slots,steps,success,source_tier) VALUES(0,?,'open x','{}','[]',?,1)", (key, ok))
        elif what < 0.2 and with_corrupt:
            slots, steps = rnd.choice((("{}", rnd.choice(CORRUPT)), (rnd.choice(CORRUPT), "[]")))
            ok = rnd.choice((0, 1, 1))
            for s in sides:
                s.traces.db.execute("INSERT INTO traces(ts,intent_key,utterance,slots,steps,success,source_tier) VALUES(0,?,'open x',?,?,?,1)", (key, slots, steps, ok))
            broken |= {key} if ok else set()
        else:
            last = last if last and rnd.random() < 0.3 else command(rnd, shapes[key])       # said again, word for word
            utterance, outs, decisions, slots = last
            task = TaskRun("t", utterance)
            task.decisions = decisions
            raised = []
            for s in sides:
                try:
                    s.learn(key, utterance, DAGResult(True, outs), task, dict(slots), 1)
                    raised.append(None)
                except Exception as e:  # noqa: BLE001
                    raised.append((type(e), str(e)))
            assert raised[1] in (raised[0], None), f"seed {seed}: {raised}"
            assert raised[0] == raised[1] or key in broken, f"seed {seed}: {raised}"
            seen["commands"] += 1
            seen["raised_old"] += raised[0] is not None
            seen["raised_new"] += raised[1] is not None
        assert old.learnt() == new.learnt(), f"seed {seed}"
    rows = [s.traces.db.execute("SELECT intent_key,utterance,slots,steps,success,source_tier FROM traces ORDER BY id").fetchall() for s in sides]
    assert rows[0] == rows[1]
    done = new.learnt()[0]
    seen |= {"compiled": sum(d is not None for _, d, _ in done), "refused": sum(r is not None for *_, r in done), "corrupt": int(bool(broken)),
             "asks": sum('"needs_resolution": true' in (d or "") for _, d, _ in done), "loads_old": old.loads, "loads_new": new.loads}
    for s in sides:
        s.traces.db.close()
    return seen


def compare(seeds, tmp_path, aliases):
    total: dict = {}
    for seed in seeds:
        for k, v in history(seed, tmp_path, aliases).items():
            total[k] = total.get(k, 0) + v
    return total


def test_the_same_commands_are_compiled_as_when_every_trace_was_loaded(cfg, tmp_path):
    total = compare(range(60), tmp_path, cfg.aliases)
    assert all(total[k] for k in ("compiled", "refused", "asks", "corrupt", "raised_old")), total
    assert total["loads_new"] < total["loads_old"] / 2, total


def test_a_history_is_loaded_only_when_the_command_is_due_to_be_compiled(cfg, tmp_path):
    ln = Learner(tmp_path / "t.db", cfg.aliases)
    due = []
    for i in range(1, 21):
        before = ln.loads
        ln.learn("k", f"do {i}", DAGResult(True, [StepOutcome(Step(id="s0", driver="cli", cmd=["x"]), True)]), TaskRun("t", "u"), {}, 1)
        due += [i] * (ln.loads - before)
    assert due == [3, 5, 10, 15, 20]                    # once each: it was 25 loads for these 20 commands


@pytest.mark.parametrize("bad", CORRUPT)
def test_counting_reads_no_trace(tmp_path, bad):
    store = TraceStore(str(tmp_path / "t.db"))
    for ok in (1, 1, 0):
        store.db.execute("INSERT INTO traces(ts,intent_key,utterance,slots,steps,success,source_tier) VALUES(0,'k','u','{}',?,?,1)", (bad, ok))
    assert store.count("k") == 2 and store.count("other") == 0
    assert "COVERING INDEX" in json.dumps(store.db.execute("EXPLAIN QUERY PLAN SELECT COUNT(*) FROM traces WHERE intent_key='k' AND success=1").fetchall())
