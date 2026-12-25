"""The pretend Chrome of `evals/live_e2e.py` reads the tab scripts as text. When their wording changed, every tab switch of a real
Gemini run failed there and nothing else noticed (25 Dec 2026)."""
import os
import sys
import types

import pytest

from voice_os.drivers import tabs

EVAL = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "evals", "live_e2e.py"))


@pytest.fixture()
def chrome(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["live_e2e.py", "smooth"])
    monkeypatch.setattr(sys, "path", list(sys.path))
    with open(EVAL) as f:
        src = f.read().rstrip()
    start = "asyncio.run(main())"
    assert src.endswith(start)                              # it runs itself: everything but that
    live = types.ModuleType("live_e2e")
    live.__file__ = EVAL
    exec(compile(src[:-len(start)], EVAL, "exec"), live.__dict__)
    live.TOUR.update(tabs=list(live.TOUR_TABS), at=16)
    live.SCENE.clear()
    live.SCENE.update(live.tour_scene("Google Chrome"))

    class Daemon:
        async def call(self, method, timeout=10.0, **kw):
            return live.tour_call(method, kw)
    return live, Daemon()


@pytest.mark.parametrize("where,to", [("next", 17), ("right", 17), ("previous", 15), ("left", 15), ("first", 0), ("last", -1)])
async def test_the_pretend_chrome_understands_the_tab_scripts(chrome, where, to):
    live, daemon = chrome
    await tabs._switch_beside(daemon, where, "Google Chrome")
    assert live.TOUR["at"] == to % len(live.TOUR["tabs"])


async def test_it_can_be_listed_and_a_tab_picked_by_name(chrome):
    live, daemon = chrome
    listed, failed = await tabs.list_tabs(daemon, ["Google Chrome"])
    assert len(listed) == len(live.TOUR_TABS) and not failed
    await tabs.switch_tab(daemon, "gmail", "Google Chrome", {}, ["Google Chrome"])
    assert "mail.google.com" in live.TOUR["tabs"][live.TOUR["at"]][1]
