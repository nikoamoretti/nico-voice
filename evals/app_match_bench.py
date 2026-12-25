"""Matching a spoken app name, before and after the names were worked out once: same answers, how long, what it holds.

    cd orchestrator && uv run python ../evals/app_match_bench.py            # times, start-up and memory
    cd orchestrator && uv run python ../evals/app_match_bench.py same       # 20,000+ queries, every answer and score compared

"Before" is phonetic.py as it was at c2d4770, read from git. Every app name here is made up.
"""
from __future__ import annotations

import os
import random
import statistics
import subprocess
import sys
import time
import tracemalloc
import types
from dataclasses import astuple

from voice_os.brain import phonetic as now
from voice_os.brain.tier0_aliases import Tier0
from voice_os.config import load_config

W = ("studio note paint desk cloud time board sync mind draw audio video key file path book map chat team web task plan flow data "
     "lab kit box hub deck pad shot clip cast wave light dark fast smart pixel quill lumen orbit fern").split()
ODD = ["", "X", "7", "Q", "Zoë", "Café Notes", "Über Draw", "ÉcranNoir", "Ça Va", "İstanbul Map", "Studio 3D", "PaintPro 11", "A B C", "...", "iPad"]


def old_module() -> types.ModuleType:
    src = subprocess.run(["git", "show", "c2d4770:orchestrator/src/voice_os/brain/phonetic.py"], capture_output=True, text=True, check=True).stdout
    mod = sys.modules["phonetic_c2d4770"] = types.ModuleType("phonetic_c2d4770")
    exec(compile(src, "phonetic_c2d4770", "exec"), mod.__dict__)        # noqa: S102
    return mod


def names(n: int, seed: int) -> list[str]:
    r, out = random.Random(seed), set()
    while len(out) < n:
        name = " ".join(r.choice(W).title() + "".join(r.choice("aeiourstln") for _ in range(r.randint(0, 3))) for _ in range(r.choice((1, 1, 2, 2, 3))))
        if r.random() < 0.08:
            name = name.replace(" ", "")                                # CamelCase
        if r.random() < 0.08:
            name += f" {r.randint(1, 30)}"
        out.add(name)
    return sorted(out)


def near(r: random.Random, s: str) -> str:
    c = list(s.lower())
    for _ in range(r.randint(1, 3)):
        i, op = r.randrange(len(c) + 1), r.randrange(3)
        if op == 0 and i < len(c):
            del c[i]
        elif op == 1 and i < len(c):
            c[i] = r.choice("aeioucktsrmnéh 3")
        else:
            c.insert(i, r.choice("aeioucktsrmnh"))
    return "".join(c)


def query(r: random.Random, apps: list[str], tables: dict[str, str]) -> str:
    kind = r.randrange(10)
    app = r.choice(apps) if apps else r.choice(W)
    if kind == 0:
        return r.choice([app, app.lower(), app.upper(), f"the {app} app please", ""])
    if kind <= 4:
        return near(r, app)
    if kind == 5:
        return r.choice(list(tables) or W)
    if kind == 6:
        return " ".join(r.sample(app.split() + r.sample(W, 2), 2)) if app.split() else app
    if kind == 7:
        return r.choice(ODD)
    return " ".join(r.choice(W + apps[:20]) for _ in range(r.choice((1, 2, 3, 4, 8, 30, 100) if kind == 9 else (1, 2, 3))))


def same() -> None:
    old, cfg = old_module(), load_config()
    conf, syn = dict(cfg.aliases.get("asr_confusions") or {}), dict(cfg.aliases.get("app_synonyms") or {})
    total = bad = 0
    hows: dict[str, int] = {}
    # (apps, queries, synonym tables): few apps get most of the queries, or the old code would take an hour
    for seed, (n, count) in enumerate([(0, 1000), (1, 2000), (3, 3000), (12, 5000), (50, 7000), (288, 2500), (1500, 200)]):
        r = random.Random(seed)
        apps = names(n, seed) + (r.sample(ODD, 6) if n >= 12 else [])
        apps += apps[:3]                                                # duplicates
        tables = {**conf, **syn, **({"writer": r.choice(apps), "Écran": r.choice(apps), "gone": "Not Installed"} if apps else {})}
        a = old.PhoneticAppIndex(apps, conf, tables)
        b = now.PhoneticAppIndex(apps, conf, tables)
        for i in range(count):
            q = query(r, apps, tables)
            x, y = a.resolve(q), b.resolve(q)
            got = (x and astuple(x), y and astuple(y))
            hows[y.how if y else "none"] = hows.get(y.how if y else "none", 0) + 1
            bad += got[0] != got[1]
            bad += a.suggest(q) != b.suggest(q)
            other = r.choice(apps) if apps else q
            bad += old.phonetic_score(q, other) != now.phonetic_score(q, other)
            total += 1
    print(f"{total} queries (resolve, suggest, phonetic_score): {bad} different answers; resolve answered by {hows}")
    sys.exit(1 if bad or total < 20000 else 0)


def timed(fn, budget: float, most: int) -> list[float]:
    out: list[float] = []
    end = time.perf_counter() + budget
    while len(out) < 3 or (len(out) < most and time.perf_counter() < end):
        t = time.perf_counter()
        fn()
        out.append((time.perf_counter() - t) * 1000)
    return out


def speed() -> None:
    old, cfg = old_module(), load_config()
    conf, syn = cfg.aliases.get("asr_confusions"), cfg.aliases.get("app_synonyms")
    print(f"load {os.getloadavg()[0]:.1f}   times in ms: median / p95 (n), before -> after, taken in turns")
    for n in (50, 288, 1500, 5000):
        apps = names(n - 1, n) + ["Safari"]
        ix = {"before": old.PhoneticAppIndex(apps, conf, syn), "after": now.PhoneticAppIndex(apps, conf, syn)}
        t0 = Tier0(cfg.aliases, apps=apps)
        said = {"open Safari (exact)": "open Safari", "open safary (near miss)": "open safary",
                "open + 30 words": "open " + " ".join(random.Random(1).choices(W, k=30)),
                "open + 100 words": "open " + " ".join(random.Random(2).choices(W, k=100)),
                "suggest (not installed)": None}
        for label, q in said.items():
            got: dict[str, list[float]] = {"before": [], "after": []}
            for _ in range(4):                                          # alternate
                for side, index in ix.items():
                    t0.phonetic = index
                    got[side] += timed((lambda: t0.match(q)) if q else (lambda: index.suggest("zorblat maker")), 0.25 if n < 1500 else 0.4, 100)
            show = {k: f"{statistics.median(v):8.3f} / {sorted(v)[max(0, int(len(v) * .95) - 1)]:8.3f} ({len(v)})" for k, v in got.items()}
            print(f"[{n:>4} apps] {label:<26} {show['before']}  ->  {show['after']}")
        for side, mod in (("before", old), ("after", now)):
            builds = []
            for _ in range(5):
                mod.codes.cache_clear()                                 # as at start-up: nothing encoded yet
                builds += timed(lambda: mod.PhoneticAppIndex(apps, conf, syn), 0, 1)[:1]
            mod.codes.cache_clear()
            tracemalloc.start()
            index = mod.PhoneticAppIndex(apps, conf, syn)
            held = tracemalloc.get_traced_memory()[0]
            tracemalloc.stop()
            print(f"[{n:>4} apps] index {side:<6} built in {statistics.median(builds):7.1f} ms, holds {held / 1e6:5.2f} MB"
                  f" (with the word codes it cached), {len(index.variants)} names")


if __name__ == "__main__":
    same() if sys.argv[1:] == ["same"] else speed()
