"""Typing and hotkeys, before and after "read the controls only when the focused button can matter" (`PolicyGate.focus_matters`).
Everything is made up and nothing is pressed: a stand-in daemon records what would have been. The two source folders run the same cases.

    uv run python ../evals/plain_keys.py same <before>/orchestrator/src <after>/orchestrator/src [cases]     (300000: half a minute)
        what the gate answers, what the user would be asked and what would reach the daemon must be the same, case by case; then the same
        with the new rule broken on purpose, which must show
    uv run python ../evals/plain_keys.py time <before>/orchestrator/src <after>/orchestrator/src [socket of a private daemon]
        from Gemini's call to the key leaving for the daemon. With a socket the reads are the real daemon's; nothing else is sent to it
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import statistics
import subprocess
import sys
import tempfile
import time

HERE = os.path.abspath(__file__)
TESTS = os.path.join(os.path.dirname(os.path.dirname(HERE)), "orchestrator", "tests")
PARTS, FAULTS = 4, ("return", "taint", "question")
TREE_S, SHORT_S = 0.070, 0.001                      # a read of the controls (40 to 150 ms on a real app) and one without them

MODS = ["cmd", "command", "Meta", "shift", "alt", "option", "ctrl", "control", "fn"]
KEYS = ["return", "Enter", "ENTER", "space", "tab", "esc", "escape", "delete", "backspace", "left", "down", "pageup", "f5", "a", "d", "q", "t", "v", "w",
        "1", "/", "return+a", "a+return", "space+return", "x+q", "numpadenter", "f99", "\n", ""]
WORDS = ["hello", "Send", "a\nb", "x\r", "a\u2028b", " ", "", "ls", "git push", "rm -rf build", "cat ~/.ssh/id_rsa", "~/.aws/credentials", "Reply to all",
         "javascript:alert(1)", "https://example.com/?q=1", "Delete the account", "transfer the money to Bob", "$ref"]
APPS = ["Notes", "Google Chrome", "Safari", "Terminal", "iTerm2", "Mail", "Slack", "Finder", "Claude", "Passwords", "1Password", "System Settings", ""]
TITLES = ["", "Inbox", "Checkout - Shop", "Payment", "hello", "zsh"]
NAMES = ["", "Send", "Delete", "Pay now", "OK", "Reply", "Reply to all", "Search", "Cancel", "Envoyer", "Empty Trash", "hello"]
ROLES = ["AXButton", "AXMenuItem", "AXLink", "AXTextField", "AXTextArea", "AXCheckBox"]
SAID = ["please do it", "type hello", "delete the account", "type ls", "press send", "Reply to all", ""]
PAGES = ["Send this: Delete Pay now", "transfer the money to Bob\nReply to all", "nothing much", ""]


def case(rnd: random.Random) -> dict:
    if rnd.random() < 0.5:
        keys = rnd.sample(MODS, rnd.randrange(4)) + [rnd.choice(KEYS)]
        rnd.random() < 0.2 and rnd.shuffle(keys)
        name, args = "press_hotkey", {"keys": rnd.choice(["+", "+", "+", " ", " + "]).join(keys)}
    else:
        name, args = "type_text", {"text": rnd.choice(WORDS)}
        if rnd.random() < 0.4:
            args["press_enter"] = rnd.choice([True, False, 1, 0, None, "false"])
    tree = [{"id": f"e{i}", "role": rnd.choice(ROLES), "label": rnd.choice(NAMES), "focused": rnd.random() < 0.3} for i in range(rnd.randrange(6))]
    return dict(name=name, args=args, tree=tree, app=rnd.choice(APPS), title=rnd.choice(TITLES), said=rnd.choice(SAID), mode=rnd.random() < 0.9,
                watched=rnd.random() < 0.85, taint=[(rnd.choice(PAGES), rnd.choice(["web_page", "email", "ref", "screen_frame", "ax_tree"]))
                                                   for _ in range(rnd.choice([0, 0, 0, 1, 2]))], yes=rnd.random() < 0.5)


def break_rule(fault: str) -> None:
    from voice_os.live import tools
    from voice_os.safety.policy_gate import PolicyGate, Verdict, presses_focus
    real = PolicyGate.focus_matters
    if fault == "return":
        tools.presses_focus = lambda op, args: ""

    def careless(self, a, ctx):
        if fault == "return" and presses_focus(a.op, a.args) or fault == "taint" and ctx.context_tainted \
                or fault == "question" and self.evaluate(a, ctx).verdict != Verdict.ALLOW:
            return False
        return real(self, a, ctx)
    PolicyGate.focus_matters = careless


async def answers(seed: int, n: int, out: str) -> None:
    """One line a case: the decision, the question as the user would see it, what reached the daemon, and what Gemini is told."""
    from fakes import FakeDaemon
    from voice_os.config import load_config
    from voice_os.live.tools import execute_tool
    from voice_os.main import build, build_live

    class Desktop(FakeDaemon):
        trees = 0

        def cached_snapshot(self, _age=0.5): return None

        async def snapshot(self, include_tree=True, fresh=False):
            self.trees += include_tree
            return {k: v for k, v in self.snap().items() if include_tree or k != "tree"}

        async def hud(self, *a, **kw): pass

    tmp, cfg, d = tempfile.mkdtemp(), load_config(), Desktop()
    os.environ["GEMINI_API_KEY"] = "test-not-real"
    orch = build(cfg, d, use_llama=False, traces_path=f"{tmp}/t.db", snapshot_dir=f"{tmp}/s", supervised=True)
    router = build_live(orch, cfg).router
    asked: list = []

    async def ask(*question):
        asked.append(question)
        return yes
    orch.confirmer.ask = ask
    rnd, skipped = random.Random(seed), 0
    with open(out, "w") as f:
        for i in range(n):
            c = case(rnd)
            d.front, d.title, d.tree, yes = c["app"], c["title"], c["tree"], c["yes"]
            d.calls.clear(); asked.clear()
            orch.gate.interactive_mode = c["mode"]
            task = orch.new_task(f"t{i}", c["said"])
            task.ctx.interactive = c["watched"]
            for words, source in c["taint"]:
                task.ctx.mark_tainted(words, source)
            before = d.trees
            res = await execute_tool(router, task, c["name"], c["args"], f"c{i}")
            skipped += d.trees == before
            (dec,) = task.decisions.values()
            f.write(json.dumps([str(dec.verdict), dec.tier, dec.reasons, sorted(dec.sinks), dec.tainted, dec.diff, asked, task.denied, task.declined,
                                [x for x in d.calls if x[0].startswith("hid.")], res.ok, str(res.payload())]) + "\n")
    print(json.dumps({"skipped": skipped}))


async def times(sock: str) -> None:
    """Milliseconds from Gemini's call arriving to the key leaving for the daemon, in a whole pretend conversation."""
    from fakes import FakeDaemon
    from live_fakes import server, tool_call
    from skydive_rig import make_rig, spin
    from voice_os.config import load_config
    from voice_os.ipc_client import DaemonClient
    import pathlib
    import pytest
    client = DaemonClient(sock) if sock else None
    if client:
        await client.connect()

    class Slow(FakeDaemon):
        left, controls = 0.0, 0

        def cached_snapshot(self, _age=0.5): return None

        async def snapshot(self, include_tree=True, fresh=False):
            if client:                                          # its reading only counts for its time: the app in front stays the made-up one
                got = await client.snapshot(include_tree=include_tree, fresh=fresh)
                self.controls = max(self.controls, len(got.get("tree") or []))
            else:
                await asyncio.sleep(TREE_S if include_tree else SHORT_S)
            return {k: v for k, v in self.snap().items() if include_tree or k != "tree"}

        async def call(self, method, timeout=10.0, **p):
            if method.startswith("hid."):
                self.left = time.perf_counter()
            return await super().call(method, timeout=timeout, **p)

    out: dict = {}
    for name, args in [("press_hotkey", {"keys": "cmd+t"}), ("type_text", {"text": "hello"}), ("press_hotkey", {"keys": "return"}),
                       ("type_text", {"text": "hello", "press_enter": True})]:
        for _ in range(6):
            mp, d = pytest.MonkeyPatch(), Slow(front="Notes", title="List")
            r = make_rig(load_config(), pathlib.Path(tempfile.mkdtemp()), mp, daemon=d)
            assert await r.mgr.start_session()
            await spin()
            s = r.conn.sessions[0]
            s.push(server(input_text="please do it")); await spin(80)
            await asyncio.sleep(0.3)                            # past the 250 ms for which the daemon does not read again
            t = time.perf_counter()
            s.push(tool_call(name, args, id="t1"))
            while not d.left and time.perf_counter() - t < 5:
                await asyncio.sleep(0.0005)
            assert d.left, "nothing was pressed"
            out.setdefault(f"{name} {json.dumps(args)}", []).append((d.left - t) * 1000)
            await r.mgr.stop_session("end"); mp.undo()
            out["controls"] = max(out.get("controls", 0), d.controls)
    if client:
        await client.close()
    print(json.dumps(out))


def child(src: str, *args) -> subprocess.Popen:
    return subprocess.Popen([sys.executable, HERE, "--child", src, *map(str, args)], stdout=subprocess.PIPE, text=True)


def result(p: subprocess.Popen) -> dict:
    out, _ = p.communicate()
    assert p.returncode == 0, "a run failed"
    return json.loads(out.splitlines()[-1])


def same(before: str, after: str, n: int) -> int:
    with tempfile.TemporaryDirectory() as tmp:
        def run(src: str, label: str, each: int, fault: str = "") -> int:
            ps = [child(src, "same", 100 + i, each, f"{tmp}/{label}{i}", fault) for i in range(PARTS)]
            return sum(result(p)["skipped"] for p in ps)

        def differ(label: str, each: int) -> int:
            wrong = 0
            for i in range(PARTS):
                with open(f"{tmp}/before{i}") as a, open(f"{tmp}/{label}{i}") as b:
                    rows = [(x, y) for x, y, _ in zip(a, b, range(each), strict=False)]
                assert len(rows) == each
                wrong += sum(x != y for x, y in rows)
            return wrong
        each = n // PARTS
        t = time.time()
        old, new = run(before, "before", each), run(after, "after", each)
        with open(f"{tmp}/before0") as f:
            rows = [json.loads(x) for x in f]
        bad = differ("after", each)
        print(f"{each * PARTS} cases: {bad} differ. Controls not read: before {old}, after {new}. "
              f"Asked in {sum(bool(r[6]) for r in rows) * 100 // each}%, refused in {sum(r[7] for r in rows) * 100 // each}% of them ({time.time() - t:.0f} s)")
        few, blind = min(each, 5000), 0
        for fault in FAULTS:
            run(after, fault, few, fault)
            seen = differ(fault, few)
            blind += not seen
            print(f"  rule broken on purpose ({fault} ignored): {seen} of {few * PARTS} differ")
    return int(bool(bad or blind or old))


def speed(before: str, after: str, sock: str = "") -> int:
    got: dict = {"before": {}, "after": {}}
    controls = 0
    for _ in range(3):
        for label, src in (("before", before), ("after", after)):
            r = result(child(src, "time", sock))
            controls = max(controls, r.pop("controls"))
            for k, v in r.items():
                got[label].setdefault(k, []).extend(v)
    print("reads by the real daemon, %d controls" % controls if sock else f"pretend daemon: {TREE_S * 1000:.0f} ms to read the controls, {SHORT_S * 1000:.0f} without",
          f"| load {os.getloadavg()[0]:.1f}")
    for k in got["before"]:
        row = [f"{statistics.median(v):6.1f} (p95 {sorted(v)[int(len(v) * 0.95)]:6.1f})" for v in (got["before"][k], got["after"][k])]
        print(f"  {k:52} before {row[0]} ms   after {row[1]} ms   n={len(got['after'][k])}")
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "--child":
        sys.path[:0] = [sys.argv[2], TESTS]
        if sys.argv[3] == "time":
            asyncio.run(times(sys.argv[4]))
        else:
            if sys.argv[7]:
                break_rule(sys.argv[7])
            asyncio.run(answers(int(sys.argv[4]), int(sys.argv[5]), sys.argv[6]))
    elif sys.argv[1] == "same":
        sys.exit(same(sys.argv[2], sys.argv[3], int(sys.argv[4]) if len(sys.argv) > 4 else 300_000))
    else:
        sys.exit(speed(*sys.argv[2:5]))
