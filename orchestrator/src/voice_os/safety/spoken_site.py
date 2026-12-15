"""Did the user name this web site out loud? Host code: compares the address a model proposes with the user's own transcribed words.

  SPOKEN  the site was named, and the address carries nothing the user did not say  -> open it
  ASK     the site was named but the address says more, or it is a plain home page nobody named  -> one question
  None    anything else: the ordinary navigation rules apply (screen data in an address is refused)
"""
from __future__ import annotations

import re
import unicodedata
from enum import Enum
from typing import Iterable, Mapping
from urllib.parse import unquote_plus, urlparse


class Said(str, Enum):
    SPOKEN = "spoken"
    ASK = "ask"


ENDINGS = {"com", "org", "net", "fr", "co", "io", "dev", "app", "ai", "gov", "edu", "eu", "tv", "uk", "us", "ca", "de", "es", "it", "ch", "be", "so", "me", "gg", "sh"}
SECOND_LEVEL = {"co", "com", "org", "gov", "ac", "gouv", "net"}
PLAIN_SUBDOMAINS = {"www", "m"}
ARTICLES = {"the", "my", "a", "an", "le", "la", "les", "l", "un", "une"}
# words that may follow a site's name without being part of it
AFTER = {"in", "on", "for", "and", "to", "website", "site", "page", "homepage", "dot", "please", "now", "dans", "sur", "pour", "et"} | ENDINGS
# words an address uses by itself, for a search or a home page
STRUCTURE = {"search", "results", "q", "query", "s", "k", "watch", "www", "html", "index", "recherche"}
_VERB = re.compile(r"\b(?:open(?: up)?|launch|visit|load|search|check|browse(?: to)?|go(?: on)? to|take me to|pull up|bring up|show me|navigate to|"
                   r"switch to|ouvre|ouvrir|lance|va sur|aller sur|montre moi|cherche sur)\s+")
_PREPOSITION = re.compile(r"\b(?:on|from|sur)\s+")


def words_of(s: str) -> list[str]:
    s = unicodedata.normalize("NFKD", s.lower())
    return re.findall(r"[a-z0-9]+", "".join(c for c in s if not unicodedata.combining(c)))


def _split_host(host: str) -> tuple[list[str], str] | None:
    """'www.bbc.co.uk' -> (['www'], 'bbc'); None for an ending or shape we do not vouch for."""
    labels = host.lower().split(".")
    if len(labels) < 2 or labels[-1] not in ENDINGS or not all(re.fullmatch(r"[a-z0-9-]+", x) for x in labels) or "xn--" in host.lower():
        return None
    cut = 2 if len(labels) >= 3 and labels[-2] in SECOND_LEVEL else 1
    return labels[:-cut - 1], labels[-cut - 1].replace("-", "")


def _spells(label: str, words: list[str], loose: bool) -> bool:
    """'nytimes' from 'new york times', 'wsj' from 'wall street journal': each word in turn gives its first letters, or all of them.
    `loose` also accepts initials only, which is enough after "open", not after "on"."""
    def walk(rest: str, i: int, full: bool) -> bool:
        if not rest:
            return full or (loose and i >= 1 and (i == len(words) or words[i] in AFTER) and (i > 1 or words[0] == label))
        if i == len(words):
            return False
        w = words[i]
        return any(rest.startswith(w[:n]) and walk(rest[n:], i + 1, full or (n == len(w) >= 3 and w not in ARTICLES))
                   for n in range(len(w), 0, -1))
    return bool(words) and walk(label, 0, False)


def _named(host: str, utterance: str, sites: Mapping[str, str]) -> bool:
    said = " ".join(words_of(utterance))
    bare = host.lower().removeprefix("www.")
    for name, target in sites.items():
        if target.lower().removeprefix("www.") == bare and f" {' '.join(words_of(name))} " in f" {said} ":
            return True
    if f" {' '.join(words_of(bare))} " in f" {said} ":          # said in full: "bolt dot new" is written "bolt.new"
        return True
    if f" {' dot '.join(words_of(bare))} " in f" {said} ":
        return True
    parts = _split_host(host)
    if not parts or not set(parts[0]) <= PLAIN_SUBDOMAINS:
        return False
    for pattern, loose in ((_VERB, True), (_PREPOSITION, False)):
        for m in pattern.finditer(said):
            target_words = said[m.end():].split()
            while target_words:
                if _spells(parts[1], target_words, loose):
                    return True
                if target_words[0] not in ARTICLES:
                    break
                target_words = target_words[1:]
    return False


def names_host(host: str, name: str, sites: Mapping[str, str]) -> bool:
    """Is `host` the site called `name`? For finding an open tab, so any ordinary subdomain counts (mail.google.com is not "google")."""
    return bool(host) and _named(host, f"open {name}", sites)


def judge(url: str, utterance: str, sites: Mapping[str, str], allowed_hosts: Iterable[str] = ()) -> Said | None:
    try:
        p = urlparse(url)
        if p.scheme != "https" or not p.hostname or p.port is not None or "@" in p.netloc:
            return None
    except ValueError:
        return None
    extra = words_of(unquote_plus(f"{p.path} {p.query} {p.fragment}"))
    spoken_only = set(extra) <= set(words_of(utterance)) | STRUCTURE
    if _named(p.hostname, utterance, sites):
        return Said.SPOKEN if spoken_only else Said.ASK
    if extra:                                     # e.g. a Google search for exactly what the user said
        return Said.SPOKEN if spoken_only and p.hostname.lower().removeprefix("www.") in set(allowed_hosts) else None
    # A home page nobody named: ask. Only without extra labels in front, because that is where data could be hidden.
    parts = _split_host(p.hostname)
    plain = set(parts[0]) <= PLAIN_SUBDOMAINS if parts else bool(re.fullmatch(r"(?:www\.)?(?!xn--)[a-z0-9-]+\.[a-z]{2,}", p.hostname.lower()))
    return Said.ASK if plain else None
