"""The user's own browsers (Chrome, Safari, Brave, Arc) by Apple Events: close, list and switch tabs, read the page in front,
go back, forward or reload. No second browser, no CDP.

A model that only sees the front window "closes" a tab by clicking it, which selects it. Here the host lists the tabs, picks one by
address or title, and acts on it by id, then looks again to check it worked. close_tab and switch_tab return no titles or
addresses to a model. summarize_tabs and read_page do: that is web content, and the gate marks the turn tainted ("web_page")
for whatever runs after it. An address is only ever shown as host and a short path (_safe_url_label), never its query.
"""
from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Sequence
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
SHORT = {"Google Chrome": "Chrome", "Safari": "Safari", "Brave Browser": "Brave", "Arc": "Arc"}
MAX_LISTED = 25
PAGE_CHARS = 4000
# The page's own text and title, nothing else: no network, storage, cookies or eval (tests hold it to the gate's JS_EXFIL).
PAGE_JS = ("(function(){return JSON.stringify({title:document.title||'',"
           "text:(document.body?document.body.innerText:'').slice(0,4000)})})()")
# One call: the address and title always, the page text when the browser lets Apple Events run JavaScript.
READ_CHROMIUM_JS = ('var w=c.windows[0],t=w.activeTab,r=null,e="";try{r=t.execute({javascript:%s})}catch(x){e=String(x)}'
                    'return JSON.stringify({url:t.url()||"",title:t.title()||"",page:r,err:e})})()')
READ_SAFARI_JS = ('var w=c.windows[0],t=w.currentTab,r=null,e="";try{r=c.doJavaScript(%s,{in:t})}catch(x){e=String(x)}'
                  'return JSON.stringify({url:t.url()||"",title:t.name()||"",page:r,err:e})})()')
FRONT_URL_JS = {"chromium": 'return JSON.stringify(c.windows[0].activeTab.url()||"")})()',
                "safari": 'return JSON.stringify(c.windows[0].currentTab.url()||"")})()'}
NAV = {"back": ("goBack", "history.back()", "cmd+["), "forward": ("goForward", "history.forward()", "cmd+]"),
       "reload": ("reload", "location.reload()", "cmd+r")}
JS_OFF = re.compile(r"JavaScript.*(turned off|not allowed|disabled)|Allow JavaScript from Apple Events", re.I | re.S)
STOPPED = re.compile(r"took over|paused|cancelled|kill switch", re.I)   # the user stopped us: no other route either
TOKENISH = re.compile(r"^(?=.*\d)[A-Za-z0-9_\-=%.]{17,}$")       # long runs with digits: ids, tokens, session keys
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


def _safe_url_label(url: str) -> str:
    """Host and a short path, without userinfo, port, query or fragment, at most 60 characters. Tokens in a path are dropped."""
    try:
        p = urlparse(url or "")
        host = (p.hostname or "").lower()
    except ValueError:
        return ""
    if p.scheme not in ("http", "https"):
        if p.scheme == "file":
            return "local file"
        return f"{p.scheme}:{host or p.path.split('/')[0]}"[:60] if p.scheme else ""
    host = host.removeprefix("www.")
    parts = []
    for seg in [x for x in p.path.split("/") if x][:2]:
        if TOKENISH.match(seg) or len(seg) > 30:
            break
        parts.append(seg)
    label = "/".join([host, *parts])
    if len(label) > 60:
        label = host[:60]
    return label


def _plain(text: str, n: int) -> str:
    """One line of page-supplied text: no newlines or control characters to split a listing with."""
    return re.sub(r"[\x00-\x1f\x7f\u2028\u2029]+", " ", text or "").strip()[:n]


def _browser_named(name: str, browsers: Sequence[str]) -> str:
    key = " ".join(words_of(name))
    full = SAID_AS.get(key) or SAID_AS.get(key.removeprefix("google ").removesuffix(" browser")) or next(
        (b for b in BROWSERS if b.lower() == key), None)
    if not full:
        raise TabError(f"“{name}” is not a browser I can read: Chrome, Safari, Brave or Arc")
    if full not in browsers:
        raise TabError(f"{full} may not be controlled here")
    return full


def _family(browser: str) -> str:
    return "safari" if browser == "Safari" else "chromium"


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


def pick(name: str, tabs: list[Tab], sites: Mapping[str, str], verb: str = "close") -> Tab:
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
    if verb == "close":
        raise TabError(f"{len(hits)} tabs match “{said}”. Go to the one you mean and say “close this tab”")
    raise TabError(f"{len(hits)} tabs match “{said}”. Say more of its title, or which browser it is in")


def _check_ids(t: Tab) -> None:
    if not all(re.fullmatch(r"[A-Za-z0-9\-]{1,64}", x) for x in (t.window, t.id)) or (t.browser == "Safari" and not t.id.isdigit()):
        raise TabError(f"{t.browser} gave no usable tab id")


def close_script(t: Tab) -> str:
    _check_ids(t)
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


# -- list -------------------------------------------------------------------------------------------------------------------
async def summarize_tabs(daemon: Any, browser_filter: str | None, query: str | None, front_app: str | None,
                         browsers: Sequence[str] = BROWSERS) -> dict[str, Any]:
    """The open tabs as short lines, the browser in front first. Titles are the pages' own text: the caller taints with it."""
    if not browsers:
        raise TabError("no browser may be read here")
    if browser_filter and browser_filter.strip():
        browsers = [_browser_named(browser_filter, browsers)]
    tabs, failed = await list_tabs(daemon, browsers, front_app)
    q = " ".join((query or "").lower().split())
    if q:
        tabs = [t for t in tabs if q in t.title.lower() or q in (urlparse(t.url).hostname or "").lower()]
    tabs.sort(key=lambda t: t.browser != front_app)                     # stable: windows and tabs keep their order
    lines = [f"{i}. [{SHORT.get(t.browser, t.browser)}] {_plain(t.title, 80) or '(untitled)'} — {_safe_url_label(t.url) or 'blank'}"
             + (" (active)" if t.active else "") for i, t in enumerate(tabs[:MAX_LISTED], 1)]
    if len(tabs) > MAX_LISTED:
        lines.append(f"...and {len(tabs) - MAX_LISTED} more tabs")
    if not lines:
        lines.append(f"no open tab matches “{q}”" if q else "no browser tab is open")
    if failed:
        lines.append(f"(couldn't read {', '.join(failed)})")
    return {"ok": True, "output": "\n".join(lines), "count": len(tabs)}


# -- switch -----------------------------------------------------------------------------------------------------------------
def switch_script(t: Tab) -> str:
    """Select the tab and raise its window. The app itself comes forward through the daemon's app.open (never JXA activate)."""
    _check_ids(t)
    if t.browser == "Safari":                            # positions move: the tab there must still be the one picked
        address = json.dumps(quote(t.url, safe="!*'()"))
        return (f'var w=Application("Safari").windows.byId({t.window}),t=w.tabs[{int(t.id) - 1}];'
                f'if(encodeURIComponent(t.url()||"")!=={address})throw new Error("the tabs moved");'
                'w.currentTab=t;w.index=1;"ok"')
    window, tab_id = (x if x.isdigit() else json.dumps(x) for x in (t.window, t.id))
    if t.browser == "Arc":
        return f'var w=Application("Arc").windows.byId({window});w.tabs.byId({tab_id}).select();w.index=1;"ok"'
    # Chrome's JXA ids are strings ("1714..."), so compare as text: indexOf(1714...) never finds one (seen on the real Chrome)
    return (f'var w=Application("{t.browser}").windows.byId({window}),k=w.tabs.id().map(String).indexOf({json.dumps(t.id)});'
            'if(k<0)throw new Error("the tab is gone");w.activeTabIndex=k+1;w.index=1;"ok"')


DIRECTIONS = {"next": 1, "right": 1, "previous": -1, "left": -1, "first": 0, "last": 0}


def spoken_direction(name: str) -> str:
    """"next tab", "the one on the right" -> a direction, when that is all there is to the name."""
    ws = [w for w in clean_name(name) if w not in {"on", "to", "the", "my", "go", "side"}]
    return ws[0] if len(ws) == 1 and ws[0] in DIRECTIONS else ""


def beside(direction: str, tabs: list[Tab]) -> tuple[Tab, str]:
    """The tab next to the one in front, in the order the window shows them, going round at the ends like ctrl+tab."""
    if direction not in DIRECTIONS:
        raise TabError("direction must be next, previous, first or last")
    row = [t for t in tabs if t.front]
    at = next((i for i, t in enumerate(row) if t.active), None)
    if at is None:
        raise TabError("a browser isn't in front. Say which tab, for example “switch to the Gmail tab”")
    if len(row) == 1:
        raise TabError("it is the only tab in this window")
    to = {"first": 0, "last": len(row) - 1}.get(direction, (at + DIRECTIONS[direction]) % len(row))
    return row[to], f" (tab {to + 1} of {len(row)})"


def next_of_site(name: str, tabs: list[Tab], sites: Mapping[str, str]) -> tuple[Tab, str] | None:
    """Several tabs of the site named: the next of them after the tab in front. Switching harms nothing, so no question."""
    said = " ".join(clean_name(name))
    hits = [t for t in tabs if names_host(urlparse(t.url).hostname or "", said, sites)]
    hits = [t for t in hits if t.front] or hits
    if len(hits) < 2:
        return None
    here = next((i for i, t in enumerate(tabs) if t.front and t.active), -1)
    to = next((t for t in hits if tabs.index(t) > here), hits[0])
    return to, f" ({hits.index(to) + 1} of {len(hits)} tabs of that site; call again with the same name for the next one)"


async def switch_tab(daemon: Any, name: str, front_app: str | None, sites: Mapping[str, str],
                     browsers: Sequence[str] = BROWSERS, direction: str = "") -> dict[str, Any]:
    name, asked_in = named_browser(name)
    direction = direction or spoken_direction(name)
    if asked_in:
        if asked_in not in browsers:
            raise TabError(f"{asked_in} may not be controlled here")
        browsers = [asked_in]
    if direction:
        if (asked_in or front_app or "") not in browsers:
            raise TabError("a browser isn't in front. Say which tab, for example “switch to the Gmail tab”")
        browsers = [str(asked_in or front_app)]
    elif not clean_name(name):
        raise TabError("say which tab, for example “switch to the Gmail tab”")
    tabs, failed = await list_tabs(daemon, browsers, asked_in or front_app)
    if failed and not tabs:
        raise TabError(f"couldn't read the tabs of {', '.join(failed)}. Check System Settings > Privacy & Security > Automation")
    if not tabs:
        raise TabError("no browser tab is open")
    t, where = (beside(direction, tabs) if direction else
                next_of_site(name, tabs, sites) or (pick(name, tabs, sites, verb="switch"), ""))
    await daemon.call("jxa.run", script=switch_script(t), isolated=True, timeout=15)
    await daemon.call("app.open", name=t.browser)
    after = await _list_one(daemon, t.browser, t.browser)
    first = [x for x in after if x.front] or after[:0]
    if t.browser == "Safari":
        there = any(x.active and x.url == t.url for x in first)
    else:
        there = any(x.active and x.id == t.id for x in first)
    if not there:
        raise TabError(f"{t.browser} did not bring that tab to the front")
    return {"ok": True, "output": f"switched to {_plain(t.title, 60) or _safe_url_label(t.url)} in {SHORT.get(t.browser, t.browser)}{where}"}


# -- read -------------------------------------------------------------------------------------------------------------------
def read_script(browser: str) -> str:
    body = READ_SAFARI_JS if browser == "Safari" else READ_CHROMIUM_JS
    return HEAD_JS % browser + body % json.dumps(PAGE_JS)


def _page_text(header: list[str], text: str) -> str:
    head = "\n".join(header) + "\n\n"
    return head + (text or "").strip()[: max(0, PAGE_CHARS - len(head))]


async def read_page(daemon: Any, front_app: str | None, browsers: Sequence[str] = BROWSERS) -> dict[str, Any]:
    """The text of the page in front: the DOM's own text when the browser allows it, else OCR of the front window.
    A browser that may not be controlled is not read at all; denied apps are left out of OCR by the daemon itself."""
    front = front_app or ""
    if front in BROWSERS and front not in browsers:
        raise TabError(f"{front} may not be read here")
    title, label, why = "", "", ""
    if front in browsers:
        try:
            r = await daemon.call("jxa.run", script=read_script(front), isolated=True, timeout=15)
            got = json.loads(r.get("output") or "null")
        except Exception as e:  # noqa: BLE001  e.g. JavaScript from Apple Events is off: read the pixels instead
            if STOPPED.search(str(e)):
                raise TabError(str(e)) from None
            got, why = None, str(e)
        if isinstance(got, dict):
            title, label = _plain(str(got.get("title") or ""), 120), _safe_url_label(str(got.get("url") or ""))
            why = str(got.get("err") or "")
            try:
                page = json.loads(got["page"]) if got.get("page") else None
            except (TypeError, ValueError):
                page = None
            text = str((page or {}).get("text") or "").strip()
            if text:
                title = _plain(str(page.get("title") or ""), 120) or title
                return {"ok": True, "source": "dom", "title": title, "address": label,
                        "output": _page_text(["source: dom", f"title: {title}", f"address: {label}"], text)}
    r = await daemon.call("ocr.scan_window", timeout=15)
    header = ["source: ocr"] + ([f"title: {title}", f"address: {label}"] if front in browsers else [f"app: {_plain(front, 60)}"])
    if why and JS_OFF.search(why):
        header.append("(the browser does not let Apple Events read pages, so this is the text on screen)")
    return {"ok": True, "source": "ocr", "title": title, "address": label, "output": _page_text(header, str(r.get("text") or ""))}


# -- back, forward, reload --------------------------------------------------------------------------------------------------
async def _front_url(daemon: Any, browser: str) -> str | None:
    try:
        r = await daemon.call("jxa.run", script=HEAD_JS % browser + FRONT_URL_JS[_family(browser)], isolated=True, timeout=10)
        return json.loads(r.get("output") or "null")
    except Exception:  # noqa: BLE001
        return None


async def browser_nav(daemon: Any, action: str, front_app: str | None, browsers: Sequence[str] = BROWSERS,
                      sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> dict[str, Any]:
    if action not in NAV:
        raise TabError("action must be back, forward or reload")
    if not front_app or front_app not in browsers:
        raise TabError("no browser is in front")
    method, js, keys = NAV[action]
    before = await _front_url(daemon, front_app) if action != "reload" else None
    if front_app == "Safari":
        script = (HEAD_JS % "Safari" + f'c.doJavaScript({json.dumps(js)},{{in:c.windows[0].currentTab}});return "ok"}})()')
    else:
        script = HEAD_JS % front_app + f'c.windows[0].activeTab.{method}();return "ok"}})()'
    try:
        await daemon.call("jxa.run", script=script, isolated=True, timeout=15)
        how = "script"
    except Exception as e:  # noqa: BLE001  Apple Events JavaScript off (Safari) or a browser without the command: the menu key
        if STOPPED.search(str(e)):
            raise TabError(str(e)) from None
        await daemon.call("hid.hotkey", keys=keys)
        how = "keys"
    if action == "reload":
        return {"ok": True, "output": "reloaded", "via": how}
    for _ in range(6):                                   # the address changes as soon as the browser starts the navigation
        await sleep(0.25)
        after = await _front_url(daemon, front_app)
        if before is None or after is None:              # the address could not be read: say what was done, not more
            return {"ok": True, "output": f"asked the browser to go {action}", "via": how}
        if after != before:
            return {"ok": True, "output": f"went {action}", "via": how}
    raise TabError(f"there was no page to go {action} to")
