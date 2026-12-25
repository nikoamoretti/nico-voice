"""Phonetic safety net for Tier 0: "open crumb" / "open comb" still resolve to Google Chrome in well under 5 ms.

Local ASR is accurate but not perfect on accented short utterances ("Chrome" -> "crypto", "Cursor" -> "COSA").
Application names are a closed, known set, so a Double-Metaphone + edit-distance match against the installed apps,
guarded by a margin so near-ties are *not* guessed, recovers them deterministically and offline. No model involved.
"""
from __future__ import annotations

import os
import plistlib
import re
import subprocess
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import unquote, urlparse

from metaphone import doublemetaphone
from rapidfuzz import fuzz

APP_DIRS = ("/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
            "/System/Library/CoreServices", os.path.expanduser("~/Applications"))
OPEN_VERBS = {"open", "launch", "start", "switch", "go", "show", "focus", "activate", "run", "bring", "get"}
_STOP = {"the", "app", "application", "please", "to", "up", "my", "a", "me", "it"}


_IGNORE_APP_PARTS = ("/.Trash/", "/DerivedData/", "/node_modules/", "/.git/", "/Volumes/", ".app/Contents/")


def is_usable_app_path(path: str) -> bool:
    """True for a real top-level macOS .app bundle (not in Trash, build caches, node_modules, or nested inside another .app)."""
    if not path.endswith(".app") or not os.path.isdir(path):
        return False
    return not any(bad in path for bad in _IGNORE_APP_PARTS)


def _rank_app_path(path: str, exact_lower: str) -> tuple[int, int, int]:
    base = os.path.basename(path)[:-4].lower()
    exact = 0 if base == exact_lower else 1
    if path.startswith(("/Applications/", "/System/Applications/")):
        loc = 0
    elif path.startswith(os.path.expanduser("~/Applications/")):
        loc = 1
    elif path.startswith(os.path.expanduser("~/")):
        loc = 2
    else:
        loc = 3
    return (exact, loc, len(base))


def spotlight_find_app(name: str, *, timeout: float = 1.2) -> str | None:
    """Universal macOS Spotlight fallback: finds any .app bundle on disk by exact or prefix name."""
    cleaned = re.sub(r"[^A-Za-z0-9 .\-_]+", "", (name or "").strip())
    if len(cleaned) < 2:
        return None
    # Search exact or prefix match on filesystem name (case/diacritic insensitive) among application bundles.
    query = f'kMDItemContentType == "com.apple.application-bundle" && kMDItemFSName == "{cleaned}*.app"cd'
    try:
        r = subprocess.run(["/usr/bin/mdfind", query], capture_output=True, text=True, timeout=timeout, check=False)
    except Exception:  # noqa: BLE001
        return None
    hits = [line.strip() for line in r.stdout.splitlines() if is_usable_app_path(line.strip())]
    if not hits:
        return None
    exact_lower = cleaned.lower()
    hits.sort(key=lambda p: _rank_app_path(p, exact_lower))
    return os.path.basename(hits[0])[:-4]


def dock_apps(plist_path: str | None = None) -> list[str]:
    """Pinned apps on the macOS Dock (catches local dev builds outside /Applications)."""
    path = plist_path or os.path.expanduser("~/Library/Preferences/com.apple.dock.plist")
    try:
        with open(path, "rb") as f:
            data = plistlib.load(f)
    except Exception:  # noqa: BLE001
        return []
    out: list[str] = []
    for item in data.get("persistent-apps") or []:
        raw = (((item or {}).get("tile-data") or {}).get("file-data") or {}).get("_CFURLString") or ""
        if not raw:
            continue
        p = unquote(urlparse(raw).path).rstrip("/")
        if p.endswith(".app") and os.path.exists(p):
            out.append(os.path.basename(p)[:-4])
    return out


def installed_apps(dirs: tuple[str, ...] = APP_DIRS) -> list[str]:
    out: set[str] = set()
    for d in dirs:
        try:
            for n in os.listdir(d):
                if n.endswith(".app"):
                    out.add(n[:-4])
        except OSError:
            continue
    if dirs == APP_DIRS:
        out.update(dock_apps())
    return sorted(out)


def _split_camel(s: str) -> str:
    return re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", s)


def _clean(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", _split_camel(s).lower()).strip()


@lru_cache(maxsize=4096)
def codes(word: str) -> tuple[str, str]:
    p, s = doublemetaphone(word)
    return p or "", s or p or ""


def phrase_codes(phrase: str) -> tuple[str, str]:
    toks = [t for t in _clean(phrase).split() if t]
    a = "".join(codes(t)[0] for t in toks)
    b = "".join(codes(t)[1] for t in toks)
    return a, b


def _is_subseq(small: str, big: str) -> bool:
    it = iter(big)
    return all(c in it for c in small)


def _forms(text: str) -> tuple[str, str, str]:
    """What a score is worked out from: the cleaned text and its two phrase codes."""
    return (_clean(text), *phrase_codes(text))


def phonetic_score(spoken: str, target: str) -> float:
    """0..1. Dominated by the Double-Metaphone code similarity, nudged by plain text similarity."""
    return _score(_forms(spoken), _forms(target))


def _score(spoken: tuple[str, str, str], target: tuple[str, str, str]) -> float:
    said, sa, sb = spoken
    named, ta, tb = target
    if not (sa and ta):
        return 0.0
    code = max(fuzz.ratio(x, y) for x in {sa, sb} for y in {ta, tb}) / 100.0
    if sa[0] != ta[0] and sb[0] != tb[0] and sa[0] != tb[0] and sb[0] != ta[0]:
        code *= 0.6                      # different first sound: very unlikely to be the same word
    text = fuzz.ratio(said, named) / 100.0
    score = 0.75 * code + 0.25 * text
    # one swallowed sound ("comb" for "chrome": K-M for K-R-M): same first sound, one code letter dropped
    for x in {sa, sb}:
        for y in {ta, tb}:
            if len(said.replace(' ', '')) >= 4 and len(x) >= 2 and len(y) == len(x) + 1 and x[0] == y[0] and _is_subseq(x, y):
                score = max(score, 0.74)
    return score


@dataclass
class PhoneticHit:
    app: str
    score: float
    how: str            # exact | synonym | confusion | phonetic
    runner_up: float = 0.0


class PhoneticAppIndex:
    THRESHOLD = 0.72
    MARGIN = 0.08

    def __init__(self, apps: list[str], confusions: dict[str, str] | None = None, synonyms: dict[str, str] | None = None):
        self.apps = sorted(set(apps))
        self.by_lower = {a.lower(): a for a in self.apps}
        self.variants: list[tuple[str, str]] = []     # (variant text, app name)
        for a in self.apps:
            full = _clean(a)
            self.variants.append((full, a))
            words = [w for w in full.split() if len(w) >= 3 and w not in _STOP]
            if len(words) > 1:
                self.variants.extend((w, a) for w in words)
                # Leading 2-word prefix (e.g. "SuperNicoPrivate" -> "super nico")
                if len(words) >= 3:
                    self.variants.append((" ".join(words[:2]), a))
        # Cleaned and encoded here, not on every request (most of its time). Keyed by the string alone, so never out of date.
        self._made: dict[str, tuple[str, str, str]] = {}
        for text, app in self.variants:
            self._form(text), self._form(app)
        self.synonyms = {_clean(k): v for k, v in (synonyms or {}).items()}
        self.confusions = {_clean(k): v for k, v in (confusions or {}).items()}

    def _form(self, text: str) -> tuple[str, str, str]:
        if (made := self._made.get(text)) is None:
            made = self._made[text] = _forms(text)
        return made

    def _to_app(self, name: str) -> str | None:
        if name.lower() in self.by_lower:
            return self.by_lower[name.lower()]
        return name if not self.apps else None   # with no inventory, trust the configured name

    def resolve(self, spoken: str) -> PhoneticHit | None:
        s = " ".join(t for t in _clean(spoken).split() if t not in _STOP)
        if len(s.replace(" ", "")) < 2:
            return None
        if s in self.by_lower:
            return PhoneticHit(self.by_lower[s], 1.0, "exact")
        for table, how in ((self.synonyms, "synonym"), (self.confusions, "confusion")):
            if s in table and (app := self._to_app(table[s])):
                return PhoneticHit(app, 0.99, how)
        for text, app in self.variants:
            if text == s:
                return PhoneticHit(app, 1.0, "exact")
        best: dict[str, float] = {}
        said, heard = s.split(), _forms(s)
        for text, app in self.variants:
            if text != self._form(app)[0] and text in said and len(said) > 1:
                continue                    # "private key": that word is part of the name, the other one says it is something else
            sc = _score(heard, self._form(text))
            if sc > best.get(app, 0.0):
                best[app] = sc
        if not best:
            return None
        ranked = sorted(best.items(), key=lambda kv: kv[1], reverse=True)
        top_app, top = ranked[0]
        second = ranked[1][1] if len(ranked) > 1 else 0.0
        if top >= self.THRESHOLD and top - second >= self.MARGIN:
            return PhoneticHit(top_app, top, "phonetic", second)
        return None

    def suggest(self, spoken: str, limit: int = 5) -> list[str]:
        """Closest installed apps when resolve() was unsure or missed, so a caller can pick or ask."""
        s = " ".join(t for t in _clean(spoken).split() if t not in _STOP)
        if not s:
            return []
        words, heard = set(s.split()), _forms(s)
        best: dict[str, float] = {}
        for text, app in self.variants:
            sc = _score(heard, self._form(text))
            if words & set(text.split()):
                sc = max(sc, 0.7)
            if sc > best.get(app, 0.0):
                best[app] = sc
        ranked = [a for a, sc in sorted(best.items(), key=lambda kv: (-kv[1], len(kv[0]))) if sc >= 0.58]
        return ranked[:limit]
