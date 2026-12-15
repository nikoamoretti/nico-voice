"""Close a Chrome tab by the name the user says, in whichever window it is, and check that it is really gone.

A model that only sees the front window "closes" a tab by clicking it, which selects it. Here the host lists the tabs, picks one by
address or title, and closes it by id. Tab titles and addresses stay in this file: none are returned to a model or logged.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Mapping
from urllib.parse import urlparse

from ..safety.spoken_site import ARTICLES, names_host, words_of

BROWSER = "Google Chrome"
# running() first: asking a closed Chrome for its windows would launch it
LIST_JS = ('(function(){var c=Application("Google Chrome");if(!c.running())return "null";'
           'return JSON.stringify(c.windows().map(function(w){var a=w.activeTab.id();'
           'return w.tabs().map(function(t){return {w:w.id(),t:t.id(),title:t.title(),url:t.url(),active:t.id()===a}})}))})()')
CLOSE_JS = 'Application("Google Chrome").windows.byId(%s).tabs.byId(%s).close();"ok"'
NOT_NAMES = {"tab", "tabs", "page", "website", "site", "window", "this", "that", "it", "current", "one", "please", "chrome"}


class TabError(Exception):
    pass


@dataclass
class Tab:
    window: str
    id: str
    title: str
    url: str
    active: bool
    front: bool


async def list_tabs(daemon: Any) -> list[Tab] | None:
    r = await daemon.call("jxa.run", script=LIST_JS, isolated=True, timeout=15)
    wins = json.loads(r.get("output") or "null")
    if wins is None:
        return None
    return [Tab(str(t["w"]), str(t["t"]), str(t.get("title") or ""), str(t.get("url") or ""), bool(t.get("active")), i == 0)
            for i, w in enumerate(wins) for t in w]


def clean_name(name: str) -> list[str]:
    ws = [w for w in words_of(name) if w not in NOT_NAMES]
    while ws and ws[0] in ARTICLES:
        ws = ws[1:]
    return ws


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
    for wanted in ([t for t in hits if t.active and t.front], [t for t in hits if t.active]):
        if len(wanted) == 1:                         # the one being looked at
            return wanted[0]
    if len({t.url for t in hits}) == 1:              # the same page twice: either will do
        return hits[-1]
    raise TabError(f"{len(hits)} tabs match “{said}”. Go to the one you mean and say “close this tab”")


async def close_tab(daemon: Any, name: str, front_app: str | None, sites: Mapping[str, str]) -> dict[str, Any]:
    if not clean_name(name) and (front_app or "") != BROWSER:
        raise TabError("Chrome isn't in front. Say which tab, for example “close the Gmail tab”")
    tabs = await list_tabs(daemon)
    if not tabs:
        raise TabError("no Chrome tab is open")
    t = pick(name, tabs, sites)
    if not (t.window.isdigit() and t.id.isdigit()):
        raise TabError("Chrome gave no usable tab id")
    await daemon.call("jxa.run", script=CLOSE_JS % (t.window, t.id), isolated=True, timeout=15)
    if any(x.id == t.id for x in await list_tabs(daemon) or []):
        raise TabError("the tab is still open. Chrome may be asking about unsaved changes")
    return {"ok": True, "output": "closed"}
