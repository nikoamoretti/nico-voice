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
# Back, forward, reload: the address and the order in one script (each call to the browser is a round trip). A browser that
# refuses the order still says where it was, so the menu key can be checked against it.
NAV_JS = 'var t=c.windows[0].%s,u=null,x="";%stry{%s}catch(e){x=String(e)}return JSON.stringify({url:u,err:x})})()'
READ_URL_JS = 'try{u=t.url()||""}catch(e){}'
NAV_WAITS = (0.03, 0.03, 0.04, 0.1, 0.2, 0.25, 0.25, 0.3, 0.3)          # 1.5 s in all; most pages change at once
# The tab beside the one in front, from the front window alone: its ids (Safari: addresses by position), the switch, and the
# name of where it went, in one script. `to` is the new position. A window that cannot be read is said in the answer; a
# switch that fails is the script's own error.
TO_JS = {"next": "(at+1)%n", "right": "(at+1)%n", "previous": "(at+n-1)%n", "left": "(at+n-1)%n", "first": "0", "last": "n-1"}
STEP_JS = {
    "chromium": ('var w,d,at,n,to,t,got;try{w=c.windows[0];d=w.tabs.id().map(String);at=d.indexOf(String(w.activeTab.id()));'
                 'n=d.length;if(at<0||n<2)return JSON.stringify({n:n,at:at});to=%s;t=w.tabs[to];'
                 'got={n:n,at:at,to:to,id:d[to],title:t.title()||"",url:t.url()||""}}'
                 'catch(e){try{if(!c.windows.length)return "null"}catch(x){}return JSON.stringify({unread:1})}'
                 '%s;return JSON.stringify(got)})()'),
    "safari": ('var w=null,at,u,n,to,t,got;try{var ws=c.windows();for(var i=0;i<ws.length&&!w;i++){'
               'try{at=ws[i].currentTab().index()-1;w=ws[i]}catch(e){}}'                 # its settings window has no tabs
               'if(!w)return "null";u=w.tabs.url();n=u.length;if(n<2)return JSON.stringify({n:n,at:at});'
               'to=%s;t=w.tabs[to];got={n:n,at:at,to:to,url:u[to]||"",title:t.name()||""}}'
               'catch(e){return JSON.stringify({unread:1})}'
               'if((t.url()||"")!==got.url)throw new Error("the tabs moved");w.currentTab=t;w.index=1;return JSON.stringify(got)})()'),
}
SELECT_JS = {"Arc": "w.tabs.byId(d[to]).select()", "chromium": "w.activeTabIndex=to+1"}
FRONT_TAB_JS = {"chromium": 'return JSON.stringify(String(c.windows[0].activeTab.id()))})()',
                "safari": ('var ws=c.windows();for(var i=0;i<ws.length;i++){try{return JSON.stringify(ws[i].currentTab().url()||"")}'
                           'catch(e){}}return "null"})()')}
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


async def _jxa(daemon: Any, script: str, timeout: float = 15) -> Any:
    """One of this file's own scripts. `warm`: the daemon may hand it to the script host it keeps running (8 ms a request,
    against 190 for a new osascript). Scripts a model writes never say so. An older daemon ignores it."""
    return await daemon.call("jxa.run", script=script, isolated=True, warm=True, timeout=timeout)


async def _list_one(daemon: Any, browser: str, front_app: str | None) -> list[Tab]:
    script = HEAD_JS % browser + (SAFARI_JS if browser == "Safari" else CHROMIUM_JS)
    r = await _jxa(daemon, script)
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
        raise _unreadable(failed)
    if not tabs:
        raise TabError("no browser tab is open")
    t = pick(name, tabs, sites)
    await _jxa(daemon, close_script(t))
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


def _unreadable(browsers: Sequence[str]) -> TabError:
    return TabError(f"couldn't read the tabs of {', '.join(browsers)}. Check System Settings > Privacy & Security > Automation")


async def _switch_beside(daemon: Any, direction: str, browser: str) -> dict[str, Any]:
    """The tab next to the one in front, in the order the window shows them, going round at the ends like ctrl+tab."""
    if direction not in DIRECTIONS:
        raise TabError("direction must be next, previous, first or last")
    family = _family(browser)
    select = () if family == "safari" else (SELECT_JS.get(browser, SELECT_JS["chromium"]),)
    try:
        r = await _jxa(daemon, HEAD_JS % browser + STEP_JS[family] % (TO_JS[direction], *select))
    except Exception as e:  # noqa: BLE001
        if STOPPED.search(str(e)):
            raise TabError(str(e)) from None
        if "osascript exit 1:" in str(e):                # the switch itself failed: its own words
            raise
        raise _unreadable([browser]) from None          # no answer at all
    got = json.loads(r.get("output") or "null")
    if got and got.get("unread"):
        raise _unreadable([browser])
    if not got or not got["n"]:
        raise TabError("no browser tab is open")
    if got["at"] < 0:
        raise TabError("a browser isn't in front. Say which tab, for example “switch to the Gmail tab”")
    if got["n"] == 1:
        raise TabError("it is the only tab in this window")
    await daemon.call("app.open", name=browser)
    after = json.loads((await _jxa(daemon, HEAD_JS % browser + FRONT_TAB_JS[family])).get("output") or "null")
    if after != got["url" if family == "safari" else "id"]:
        raise TabError(f"{browser} did not bring that tab to the front")
    name = _plain(got["title"], 60) or _safe_url_label(got["url"])
    return {"ok": True, "output": f"switched to {name} in {SHORT.get(browser, browser)} (tab {got['to'] + 1} of {got['n']})"}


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
        return await _switch_beside(daemon, direction, str(asked_in or front_app))
    elif not clean_name(name):
        raise TabError("say which tab, for example “switch to the Gmail tab”")
    tabs, failed = await list_tabs(daemon, browsers, asked_in or front_app)
    if failed and not tabs:
        raise _unreadable(failed)
    if not tabs:
        raise TabError("no browser tab is open")
    t, where = (next_of_site(name, tabs, sites) or (pick(name, tabs, sites, verb="switch"), ""))
    await _jxa(daemon, switch_script(t))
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
            r = await _jxa(daemon, read_script(front))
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
        r = await _jxa(daemon, HEAD_JS % browser + FRONT_URL_JS[_family(browser)], timeout=10)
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
    read = READ_URL_JS if action != "reload" else ""
    if front_app == "Safari":
        script = NAV_JS % ("currentTab", read, f"c.doJavaScript({json.dumps(js)},{{in:t}})")
    else:
        script = NAV_JS % ("activeTab", read, f"t.{method}()")
    before, how = None, "script"
    try:
        got = json.loads((await _jxa(daemon, HEAD_JS % front_app + script)).get("output") or "null")
    except Exception as e:  # noqa: BLE001
        if STOPPED.search(str(e)):
            raise TabError(str(e)) from None
        # The browser may already have acted before we lost the reply.
        raise TabError(f"could not confirm {action} in {front_app}") from None
    if not isinstance(got, dict) or "err" not in got:
        raise TabError("no usable answer from the browser")
    before, why = got.get("url"), got["err"]
    if why:
        if front_app != "Safari" or not JS_OFF.search(str(why)):
            raise TabError(f"could not confirm {action} in {front_app}")
        await daemon.call("hid.hotkey", keys=keys)
        how = "keys"
    if action == "reload":
        return {"ok": True, "output": "reloaded", "via": how}
    for wait in NAV_WAITS:                               # the address changes as soon as the browser starts the navigation
        await sleep(wait)
        after = await _front_url(daemon, front_app)
        if before is None or after is None:              # the address could not be read: say what was done, not more
            return {"ok": True, "output": f"asked the browser to go {action}", "via": how}
        if after != before:
            return {"ok": True, "output": f"went {action}", "via": how}
    raise TabError(f"there was no page to go {action} to")
