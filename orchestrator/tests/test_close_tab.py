"""Closing a tab by name. From a real failure on 15 Dec 2026: "Close the New York Times tab" selected the tab and said Done."""
import shutil
import subprocess
import asyncio
import json

import pytest

from voice_os.brain.hands_free import is_command
from voice_os.brain.tier0_aliases import Tier0
from voice_os.drivers.tabs import TabError, close_tab
from voice_os.live.coord_mapper import DisplayGeometry

from fakes import FakeDaemon, frame_meta
from live_fakes import tool_call
from test_live_session import heard, done, rig, spin, talk  # noqa: F401
from voice_os.drivers import tabs

NYT = ("The New York Times: Digital Subscriptions", "https://www.nytimes.com/subscription")
TABS = [[("Inbox (3) - Gmail", "https://mail.google.com/mail/u/0/"), ("new york times - Google Search", "https://www.google.com/search?q=new+york+times"), NYT],
        [("example/voice-os", "https://github.com/example/voice-os"), ("Issues", "https://github.com/issues"), ("Acme plan - Notion", "https://www.notion.so/x")]]


class Chrome(FakeDaemon):
    def __init__(self, stuck=False, wins=TABS, active=(0, 0), **k):
        super().__init__(**k)
        self.stuck, self.closed, n = stuck, [], 0
        self.wins = []
        for wi, w in enumerate(wins):
            self.wins.append([{"w": 10 + wi, "t": 100 + (n := n + 1), "title": t, "url": u, "active": i == active[wi]} for i, (t, u) in enumerate(w)])

    async def call(self, method, timeout=10.0, **kw):
        if method == "jxa.run":
            self.calls.append((method, kw))
            if 'Application("Google Chrome")' not in kw["script"]:
                return {"ok": True, "output": "null"}
            if "JSON.stringify" in kw["script"]:
                return {"ok": True, "output": json.dumps(self.wins)}
            tid = int(kw["script"].split("tabs.byId(")[1].split(")")[0])
            self.closed += [t["title"] for w in self.wins for t in w if t["t"] == tid]
            if not self.stuck:
                self.wins = [[t for t in w if t["t"] != tid] for w in self.wins]
            return {"ok": True, "output": "ok"}
        return await super().call(method, timeout=timeout, **kw)


@pytest.mark.parametrize("name,front,closed", [
    ("New York Times", "Claude", NYT[0]),                        # the site, not the search page that mentions it; Chrome need not be in front
    ("the New York Times tab", "Google Chrome", NYT[0]),
    ("nytimes.com", "Claude", NYT[0]),
    ("Gmail", "Claude", "Inbox (3) - Gmail"),
    ("Acme plan", "Claude", "Acme plan - Notion"),
    ("GitHub", "Claude", "example/voice-os"),                       # two match: the visible one
    ("", "Google Chrome", "Inbox (3) - Gmail"),
    ("this tab", "Google Chrome", "Inbox (3) - Gmail"),
])
async def test_closes_the_named_tab_and_only_that(cfg, name, front, closed):
    d = Chrome()
    assert (await close_tab(d, name, front, cfg.aliases["sites"]))["ok"] and d.closed == [closed]


@pytest.mark.parametrize("name,front,why", [("", "Claude", "isn't in front"), ("Netflix", "Claude", "no open tab"), ("new york", "Claude", "2 tabs match")])
async def test_never_guesses(cfg, name, front, why):
    d = Chrome()
    with pytest.raises(TabError, match=why):
        await close_tab(d, name, front, cfg.aliases["sites"])
    assert d.closed == []


async def test_a_tab_that_stays_open_is_a_failure(cfg):
    with pytest.raises(TabError, match="still open"):
        await close_tab(Chrome(stuck=True), "Gmail", "Claude", cfg.aliases["sites"])


def test_hands_free_phrases(cfg):
    t0 = Tier0(cfg.aliases, apps=["Google Chrome"])
    for said, name in (("Close the New York Times tab.", "new york times"), ("close YouTube", "youtube"), ("Close the Gmail tab", "gmail")):
        assert is_command(said, t0, cfg.allowed_apps) and t0.match(said).steps[0].args == {"name": name}
    for said in ("close the door", "close your eyes", "close the window", "close it", "close all the tabs", "close to the site"):
        m = t0.match(said)
        assert m is None or m.alias_id != "close_named_tab"
    assert t0.match("close this tab").alias_id == "close_tab"


async def test_a_conversation_closes_it_from_another_app(rig):
    chrome = Chrome(front="Claude", frames=[frame_meta("a")])
    r, s = await talk(rig, daemon=chrome, front="Claude")
    s.push(heard("Close the New York Times tab."))
    s.push(tool_call("close_tab", {"name": "New York Times"})); await spin(150)
    assert chrome.closed == [NYT[0]] and r.asked == []
    s.push(done()); await spin()
    assert chrome.huds[-1][1] == "done"
    assert "Digital" not in str(s.responses())     # tab titles are not handed to the model
    await r.mgr.stop_session()


# -- reading many tabs ---------------------------------------------------------------------------------
# A browser asked about one tab at a time took 3.3 s for 73 tabs, twice per close. The script runs here against
# a stand-in browser that counts how often it is asked anything.
FAKE_BROWSER = """
var asked = 0, moved = %(moved)s;
function ask(v){ asked++; return v }
function win(id, count, safari){
  var list = []; for (var k = 0; k < count; k++) list.push({id: id * 1000 + k, title: "page " + id + "-" + k, url: "https://e" + k + ".test/"});
  function col(key){ return function(){
    var out = list.map(function(t){ return t[key] });
    if (moved > 0 && key !== "id") { moved--; list.shift() }            // a tab closed while the window was being read
    return ask(out) } }
  var tabs = function(){ return ask(list.map(function(t, k){ return {id: function(){return ask(t.id)}, index: function(){return ask(k + 1)},
    title: function(){return ask(t.title)}, name: function(){return ask(t.title)}, url: function(){return ask(t.url)}} })) };
  tabs.id = col("id"); tabs.title = col("title"); tabs.url = col("url");
  Object.defineProperty(tabs, "name", {value: col("title")});          // a function's own "name" cannot be assigned
  return {id: function(){return ask(id)}, tabs: tabs, activeTab: {id: function(){return ask(id * 1000 + 1)}},
          currentTab: function(){ if (!count) throw new Error("no tabs"); return {index: function(){return ask(2)}} }};
}
function Application(){ return {running: function(){return true}, windows: function(){ return ask([win(1, 40), win(2, 40)%(extra)s]) }} }
"""


def listed(browser, moved=0):
    script = tabs.HEAD_JS % browser + (tabs.SAFARI_JS if browser == "Safari" else tabs.CHROMIUM_JS)
    fake = FAKE_BROWSER % {"moved": moved, "extra": ", win(3, 0)" if browser == "Safari" else ""}
    out = subprocess.run([shutil.which("node"), "-e", fake + "var out=" + script + ";console.log(JSON.stringify([out, asked]))"],
                         capture_output=True, text=True, check=True).stdout
    out, asked = json.loads(out)
    return [t for w in json.loads(out) for t in w], asked


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to run the script")
@pytest.mark.parametrize("browser", ["Google Chrome", "Safari"])
def test_the_browser_is_asked_per_window_not_per_tab(browser):
    got, asked = listed(browser)
    assert len(got) == 80 and asked < 20
    second = got[1]
    assert (second["title"], second["url"], second["active"]) == ("page 1-1", "https://e1.test/", True)
    assert second["t"] == (2 if browser == "Safari" else 1001) and second["w"] == 1
    assert [t["active"] for t in got[:3]] == [False, True, False]


@pytest.mark.skipif(not shutil.which("node"), reason="needs node to run the script")
@pytest.mark.parametrize("browser", ["Google Chrome", "Safari"])
def test_tabs_that_move_while_being_read_are_read_again(browser):
    got, _ = listed(browser, moved=1)
    assert all(t["url"].split("//e")[1].split(".")[0] == t["title"].rsplit("-", 1)[1] for t in got)      # no title beside another's address
    if browser != "Safari":
        assert all(t["t"] % 1000 == int(t["title"].rsplit("-", 1)[1]) for t in got)                      # nor beside another's id
