"""Phonetic safety net for Tier 0: "open crumb" / "open comb" still resolve to Google Chrome in well under 5 ms.

Local ASR is accurate but not perfect on accented short utterances ("Chrome" -> "crypto", "Cursor" -> "COSA").
Application names are a closed, known set, so a Double-Metaphone + edit-distance match against the installed apps,
guarded by a margin so near-ties are *not* guessed, recovers them deterministically and offline. No model involved.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache

from metaphone import doublemetaphone
from rapidfuzz import fuzz

APP_DIRS = ("/Applications", "/Applications/Utilities", "/System/Applications", "/System/Applications/Utilities",
            "/System/Library/CoreServices", os.path.expanduser("~/Applications"))
OPEN_VERBS = {"open", "launch", "start", "switch", "go", "show", "focus", "activate", "run", "bring", "get"}
_STOP = {"the", "app", "application", "please", "to", "up", "my", "a", "me", "it"}


def installed_apps(dirs: tuple[str, ...] = APP_DIRS) -> list[str]:
    out: set[str] = set()
    for d in dirs:
        try:
            for n in os.listdir(d):
                if n.endswith(".app"):
                    out.add(n[:-4])
        except OSError:
            continue
    return sorted(out)


def _clean(s: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", " ", s.lower()).strip()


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


def phonetic_score(spoken: str, target: str) -> float:
    """0..1. Dominated by the Double-Metaphone code similarity, nudged by plain text similarity."""
    sa, sb = phrase_codes(spoken)
    ta, tb = phrase_codes(target)
    if not (sa and ta):
        return 0.0
    code = max(fuzz.ratio(x, y) for x in {sa, sb} for y in {ta, tb}) / 100.0
    if sa[0] != ta[0] and sb[0] != tb[0] and sa[0] != tb[0] and sb[0] != ta[0]:
        code *= 0.6                      # different first sound: very unlikely to be the same word
    text = fuzz.ratio(_clean(spoken), _clean(target)) / 100.0
    score = 0.75 * code + 0.25 * text
    # one swallowed sound ("comb" for "chrome": K-M for K-R-M): same first sound, one code letter dropped
    for x in {sa, sb}:
        for y in {ta, tb}:
            if len(_clean(spoken).replace(' ', '')) >= 4 and len(x) >= 2 and len(y) == len(x) + 1 and x[0] == y[0] and _is_subseq(x, y):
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
        self.synonyms = {_clean(k): v for k, v in (synonyms or {}).items()}
        self.confusions = {_clean(k): v for k, v in (confusions or {}).items()}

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
        for text, app in self.variants:
            sc = phonetic_score(s, text)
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
        words = set(s.split())
        best: dict[str, float] = {}
        for text, app in self.variants:
            sc = phonetic_score(s, text)
            if words & set(text.split()):
                sc = max(sc, 0.7)
            if sc > best.get(app, 0.0):
                best[app] = sc
        ranked = [a for a, sc in sorted(best.items(), key=lambda kv: (-kv[1], len(kv[0]))) if sc >= 0.48]
        return ranked[:limit]
