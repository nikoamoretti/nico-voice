"""Close a browser tab by the name the user says, in whichever browser and window it is, and check that it is really gone.

A model that only sees the front window "closes" a tab by clicking it, which selects it. Here the host lists the tabs, picks one by
address or title, and closes it by id. Tab titles and addresses stay in this file: none are returned to a model or logged.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Mapping, Sequence
from urllib.parse import quote, urlparse

from ..safety.policy_gate import BROWSERS
from ..safety.spoken_site import ARTICLES, names_host, words_of

SAID_AS = {"chrome": "Google Chrome", "safari": "Safari", "brave": "Brave Browser", "arc": "Arc"}
# Application() throws for a browser that is not installed; running() first, so a closed one is never launched
HEAD_JS = '(function(){var c;try{c=Application("%s")}catch(e){return "null"}if(!c.running())return "null";'
# One request per window and column: asking tab by tab took 3.3 s for 73 tabs, and closing reads them twice. A tab closed
# or dragged between two columns would put a title beside another tab's id, so the first column is read again to see.
CHROMIUM_JS = ('return JSON.stringify(c.windows().map(function(w){var a=w.activeTab.id(),i=w.id(),d,n,u;'
               'for(var r=0;;r++){d=w.tabs.id();n=w.tabs.title();u=w.tabs.url();'
               'if(JSON.stringify(d)===JSON.stringify(w.tabs.id()))break;if(r===2)throw new Error("the tabs kept moving")}'
               'return d.map(function(t,k){return {w:i,t:t,title:n[k],url:u[k],active:t===a}})}))})()')
SAFARI_JS = ('return JSON.stringify(c.windows().map(function(w){var a,i,n,u;'
             'try{a=w.currentTab().index();i=w.id()}catch(e){return []}'            # its settings window has no tabs
             'for(var r=0;;r++){u=w.tabs.url();n=w.tabs.name();'
             'if(JSON.stringify(u)===JSON.stringify(w.tabs.url()))break;if(r===2)throw new Error("the tabs kept moving")}'
             'return u.map(function(x,k){return {w:i,t:k+1,title:n[k],url:x||"",active:k+1===a}})}))})()')
NOT_NAMES = {"tab", "tabs", "page", "website", "site", "window", "this", "that", "it", "current", "one", "please", "chrome", "browser"}


class TabError(Exception):
    pass


@dataclass
class Tab:
    browser: str
    window: str
    id: str                     # Safari has no tab ids: its position in the window, from 1
    title: str
    url: str
    active: bool
    front: bool


async def _list_one(daemon: Any, browser: str, front_app: str | None) -> list[Tab]:
    script = HEAD_JS % browser + (SAFARI_JS if browser == "Safari" else CHROMIUM_JS)
    r = await daemon.call("jxa.run", script=script, isolated=True, timeout=15)
    wins = [w for w in json.loads(r.get("output") or "null") or [] if w]
    return [Tab(browser, str(t["w"]), str(t["t"]), str(t.get("title") or ""), str(t.get("url") or ""), bool(t.get("active")),
                i == 0 and browser == front_app) for i, w in enumerate(wins) for t in w]


async def list_tabs(daemon: Any, browsers: Sequence[str] = BROWSERS, front_app: str | None = None) -> tuple[list[Tab], list[str]]:
    """The open tabs, and the browsers that could not be asked."""
    got = await asyncio.gather(*(_list_one(daemon, b, front_app) for b in browsers), return_exceptions=True)
    tabs = [t for r in got if isinstance(r, list) for t in r]
    return tabs, [b for b, r in zip(browsers, got) if not isinstance(r, list)]


def clean_name(name: str) -> list[str]:
    ws = [w for w in words_of(name) if w not in NOT_NAMES]
    while ws and ws[0] in ARTICLES:
        ws = ws[1:]
    return ws


def named_browser(name: str) -> tuple[str, str | None]:
    """"the Gmail tab in Safari" -> ("the gmail tab", "Safari")."""
    said = " ".join(words_of(name))
    m = re.search(r"(?:^| )(?:in|on|from) (?:google |the )?(chrome|safari|brave|arc)(?: browser)?$", said)
    return (said[:m.start()], SAID_AS[m.group(1)]) if m else (name, None)


def pick(name: str, tabs: list[Tab], sites: Mapping[str, str]) -> Tab:
    ws = clean_name(name)
    if not ws:
        hit = next((t for t in tabs if t.front and t.active), None)
        if hit:
            return hit
        raise TabError("no tab is open")
    said = " ".join(ws)
    by_site = [t for t in tabs if names_host(urlparse(t.url).hostname or "", said, sites)]
    hits = by_site or [t for t in tabs if f" {said} " in f" {' '.join(words_of(t.title))} "]
    if not hits:
        raise TabError(f"no open tab matches “{said}”")
    hits = [t for t in hits if t.front] or hits          # the browser being looked at wins
    for wanted in ([t for t in hits if t.active and t.front], [t for t in hits if t.active]):
        if len(wanted) == 1:                         # the one being looked at
            return wanted[0]
    if len({(t.browser, t.url) for t in hits}) == 1:     # the same page twice: either will do
        return hits[-1]
    raise TabError(f"{len(hits)} tabs match “{said}”. Go to the one you mean and say “close this tab”")


def close_script(t: Tab) -> str:
    if not all(re.fullmatch(r"[A-Za-z0-9\-]{1,64}", x) for x in (t.window, t.id)) or (t.browser == "Safari" and not t.id.isdigit()):
        raise TabError(f"{t.browser} gave no usable tab id")
    if t.browser == "Safari":                            # positions move, so look again at what sits there before closing it
        address = json.dumps(quote(t.url, safe="!*'()"))     # exactly what encodeURIComponent makes of it
        return (f'var t=Application("Safari").windows.byId({t.window}).tabs[{int(t.id) - 1}];'
                f'if(encodeURIComponent(t.url()||"")!=={address})throw new Error("the tabs moved");t.close();"ok"')
    window, tab_id = (x if x.isdigit() else json.dumps(x) for x in (t.window, t.id))      # Arc's ids are text
    return f'Application("{t.browser}").windows.byId({window}).tabs.byId({tab_id}).close();"ok"'


async def close_tab(daemon: Any, name: str, front_app: str | None, sites: Mapping[str, str],
                    browsers: Sequence[str] = BROWSERS) -> dict[str, Any]:
    name, asked_in = named_browser(name)
    if asked_in:
        if asked_in not in browsers:
            raise TabError(f"{asked_in} may not be controlled here")
        browsers = [asked_in]
    if not clean_name(name) and not asked_in and (front_app or "") not in browsers:
        raise TabError("a browser isn't in front. Say which tab, for example “close the Gmail tab”")
    if asked_in:
        front_app = asked_in
    elif not clean_name(name):
        browsers = [str(front_app)]
    tabs, failed = await list_tabs(daemon, browsers, front_app)
    if front_app in failed or (failed and not tabs):    # never close a look-alike elsewhere because the one in view is unreadable
        raise TabError(f"couldn't read the tabs of {', '.join(failed)}. Check System Settings > Privacy & Security > Automation")
    if not tabs:
        raise TabError("no browser tab is open")
    t = pick(name, tabs, sites)
    await daemon.call("jxa.run", script=close_script(t), isolated=True, timeout=15)
    after = await _list_one(daemon, t.browser, front_app)
    if t.browser == "Safari":                            # no ids to look for: there must be one fewer of that page
        still = sum(x.url == t.url and x.title == t.title for x in after) >= sum(
            x.browser == "Safari" and x.url == t.url and x.title == t.title for x in tabs)
    else:
        still = any(x.id == t.id for x in after)
    if still:
        raise TabError(f"the tab is still open. {t.browser} may be asking about unsaved changes")
    return {"ok": True, "output": "closed"}
