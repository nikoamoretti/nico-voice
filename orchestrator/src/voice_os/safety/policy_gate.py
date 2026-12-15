"""Deterministic 3-tier reversibility gate with data-taint tracking.

This module is host code. No model output can change a verdict: a plan may *raise* an action's tier
(declared_tier) but never lower it, unknown things fail closed, and tainted data reaching a sink is
always Tier 2 (hard pause) or an outright deny.

  Tier 0  read-only                          -> ALLOW
  Tier 1  reversible local mutation          -> SNAPSHOT (APFS cp -cR) then run
  Tier 2  irreversible, or tainted -> sink   -> CONFIRM (spoken "confirm" or physical Return)
  DENY    denied paths, disallowed apps/domains, exfil primitives, unknown driver kinds
"""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any
from urllib.parse import urlparse

from ..config import Config, expand
from .spoken_site import Said, judge


class Tier(IntEnum):
    READ = 0
    REVERSIBLE = 1
    IRREVERSIBLE = 2


class Verdict(str, Enum):
    ALLOW = "allow"
    SNAPSHOT = "snapshot_then_allow"
    CONFIRM = "confirm"
    DENY = "deny"


@dataclass
class Action:
    kind: str                         # cli | jxa | cdp | ax | builtin | lsp
    op: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    cmd: list[str] | None = None      # argv for cli (never a shell string)
    cwd: str | None = None
    app: str | None = None
    declared_tier: int | None = None  # a hint; can only raise the computed tier
    trusted: bool = False             # constants from aliases.yaml / compiled DAGs, not model output
    label: str = ""

    def all_strings(self) -> list[str]:
        out: list[str] = list(self.cmd or [])
        stack: list[Any] = [self.args]
        while stack:
            v = stack.pop()
            if isinstance(v, str):
                out.append(v)
            elif isinstance(v, dict):
                stack.extend(v.values())
            elif isinstance(v, (list, tuple)):
                stack.extend(v)
        return out


@dataclass
class Decision:
    verdict: Verdict
    tier: int
    reasons: list[str] = field(default_factory=list)
    snapshot_paths: list[str] = field(default_factory=list)
    sinks: set[str] = field(default_factory=set)
    tainted: bool = False
    taint_source: bool = False
    diff: str = ""

    @property
    def allowed_without_human(self) -> bool:
        return self.verdict in (Verdict.ALLOW, Verdict.SNAPSHOT)


@dataclass
class TaskContext:
    """Per-task taint state. `context_tainted` flips on the first read of untrusted content."""
    task_id: str
    utterance: str = ""
    context_tainted: bool = False
    snippets: list[str] = field(default_factory=list)
    tokens: set[str] = field(default_factory=set)
    sources: list[str] = field(default_factory=list)

    MIN_SNIPPET = 8
    MAX_SNIPPETS = 400

    def mark_tainted(self, data: Any, source: str = "unknown") -> None:
        self.context_tainted = True
        self.sources.append(source)
        text = data if isinstance(data, str) else repr(data)
        for tok in re.split(r"[\s,;'\"<>()\[\]{}]+", text):
            tok = tok.strip(".:!?")
            if len(tok) >= self.MIN_SNIPPET and len(self.tokens) < 4000:
                self.tokens.add(tok)
        for raw in re.split(r"[\n\r]+", text):
            raw = raw.strip()
            if len(raw) >= self.MIN_SNIPPET and len(self.snippets) < self.MAX_SNIPPETS:
                self.snippets.append(raw[:200])
            # also keep word-windows so partial exfil of a long line is still caught
            words = raw.split()
            for i in range(0, max(0, len(words) - 2), 3):
                w = " ".join(words[i:i + 3])
                if len(w) >= self.MIN_SNIPPET and len(self.snippets) < self.MAX_SNIPPETS:
                    self.snippets.append(w)

    def derived_from_utterance(self, s: str) -> bool:
        return bool(s) and s.strip().lower() in self.utterance.lower()

    def is_tainted_value(self, v: str, trusted: bool) -> bool:
        if any(sn in v for sn in self.snippets) or any(t in v for t in self.tokens):
            return True
        if len(v) >= self.MIN_SNIPPET and any(v in sn for sn in self.snippets):
            return True
        if trusted or not self.context_tainted:
            return False
        # Model-originated argument after untrusted content entered the context: tainted unless the
        # user literally said it.
        return not self.derived_from_utterance(v)

    def action_tainted(self, a: Action) -> bool:
        return any(self.is_tainted_value(s, a.trusted) for s in a.all_strings() if s)


# --------------------------------------------------------------------------------------------------
# CLI classification tables
# --------------------------------------------------------------------------------------------------
READ_ONLY_CMDS = {
    "ls", "cat", "head", "tail", "wc", "rg", "grep", "egrep", "fgrep", "stat", "file", "pwd", "date",
    "whoami", "uname", "which", "echo", "df", "du", "ps", "sw_vers", "uptime", "hostname", "id", "tree",
    "basename", "dirname", "realpath", "sort", "uniq", "cut", "diff", "cmp", "md5", "shasum", "pbpaste",
    "mdfind", "lsof", "top", "vm_stat", "sysctl", "ioreg", "printf", "true", "false", "test", "[",
}
LOCAL_MUTATING_CMDS = {"rm", "rmdir", "mv", "cp", "mkdir", "touch", "tee", "ln", "screencapture", "open",
                       "say", "chmod", "afplay", "sed", "uv", "swift", "make", "pytest"}
NETWORK_CMDS = {"curl", "wget", "nc", "ncat", "netcat", "telnet", "ssh", "scp", "sftp", "ftp", "rsync",
                "dig", "nslookup", "host", "ping", "traceroute", "whois", "gh", "pip", "pip3", "npm", "npx",
                "yarn", "pnpm", "brew", "cargo", "go", "docker", "kubectl", "aws", "gcloud", "az", "vercel",
                "fly", "flyctl", "wrangler", "asc", "stripe"}
SEND_CMDS = {"mail", "sendmail", "mutt", "msmtp", "swaks"}
INTERPRETERS = {"sh", "bash", "zsh", "fish", "dash", "ksh", "csh", "tcsh", "env", "xargs", "eval", "exec",
                "nohup", "python", "python3", "python3.12", "node", "ruby", "perl", "php", "lua", "osascript",
                "sudo", "su", "doas", "script", "expect", "awk", "gawk", "nawk", "time", "timeout", "watch",
                "command", "builtin", "source", "."}
SYSTEM_CMDS = {"dd", "mkfs", "newfs", "diskutil", "shutdown", "reboot", "halt", "launchctl", "crontab",
               "networksetup", "scutil", "systemsetup", "csrutil", "spctl", "tccutil", "security", "killall",
               "kill", "pkill", "chown", "chflags", "mount", "umount", "hdiutil", "srm", "shred", "truncate",
               "printenv", "set", "export", "defaults", "pmset", "nvram", "dscl", "sysadminctl", "login",
               "passwd", "visudo", "ditto", "install", "kextload", "trash", "rmtrash"}
GIT_READ = {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "describe", "shortlog",
            "ls-tree", "cat-file", "rev-list", "grep", "reflog", "whatchanged", "version"}
GIT_LOCAL = {"add", "commit", "checkout", "switch", "restore", "stash", "merge", "rebase", "tag",
             "cherry-pick", "mv", "rm", "init", "revert", "branch", "config", "remote", "apply", "am"}
GIT_NETWORK = {"push", "pull", "fetch", "clone", "submodule", "ls-remote", "send-email", "request-pull"}
TAINT_SOURCE_PATH_HINTS = ("/Downloads/", "/Mail/", "/Messages/")
TAINT_SOURCE_EXT = (".pdf", ".eml", ".emlx", ".html", ".htm", ".mbox", ".webarchive")

DANGEROUS_LABEL = re.compile(
    r"\b(send|submit|delete|remove|erase|pay|buy|purchase|order|post|publish|share|transfer|confirm|"
    r"empty trash|sign out|log ?out|uninstall|reset|format|wipe|accept|agree|install|allow|authorize|"
    r"grant|subscribe|checkout|place order|wire)\b", re.I)
JS_EXFIL = re.compile(r"fetch\s*\(|XMLHttpRequest|WebSocket|sendBeacon|navigator\.clipboard|document\.cookie|"
                      r"localStorage|sessionStorage|indexedDB|new\s+Image|import\s*\(|eval\s*\(|window\.open|"
                      r"location\s*(\.href)?\s*=", re.I)


FINANCE_CONTEXT = re.compile(r"\b(checkout|check out|payment|pay now|billing|cart|bank|banking|wire transfer|invoice|"
                             r"credit card|paypal|stripe|venmo|brokerage|trade|order summary|place order)\b", re.I)
COMMS_APPS = {"mail", "messages", "slack", "discord", "telegram", "whatsapp", "signal", "microsoft teams", "teams",
              "zoom", "outlook", "google chrome", "safari", "chromium", "arc", "firefox", "microsoft edge", "notes"}
# typing into these can publish or send text; plain editors are local and reversible
SEND_CAPABLE_APPS = COMMS_APPS - {"notes"}
_KEY_ALIASES = {"command": "cmd", "meta": "cmd", "option": "alt", "opt": "alt", "control": "ctrl", "escape": "esc",
                "backspace": "delete", "del": "delete"}


def norm_hotkey(spec: str) -> frozenset[str]:
    return frozenset(_KEY_ALIASES.get(t, t) for t in re.split(r"[+\s]+", spec.lower().strip()) if t)


DANGEROUS_HOTKEYS = {norm_hotkey(h) for h in ("cmd+q", "cmd+alt+esc", "cmd+shift+delete", "cmd+alt+shift+delete", "cmd+alt+q",
                                              "ctrl+cmd+q", "cmd+shift+q", "ctrl+alt+cmd+q")}


def _basename(cmd: str) -> str:
    return os.path.basename(cmd)


@dataclass
class _Class:
    tier: int = Tier.READ
    sinks: set[str] = field(default_factory=set)
    paths: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    deny: str | None = None
    taint_source: bool = False
    domain_hosts: list[str] = field(default_factory=list)
    snapshot_paths: list[str] = field(default_factory=list)


class PolicyGate:
    def __init__(self, cfg: Config, workspace: str | None = None):
        self.cfg = cfg
        self.workspace = expand(workspace or "~/.voice-os/workspace")
        self.denied = [os.path.realpath(p) for p in cfg.denied_paths]
        self.denied_raw = list(cfg.permissions.get("denied_paths", [])) + cfg.denied_paths
        self.allowed = [os.path.realpath(p) for p in cfg.allowed_paths]
        self.sink_names = cfg.taint_sinks
        self.apps = {a.lower() for a in cfg.allowed_apps}
        self.domains = [d.lower() for d in cfg.allowed_domains]
        self.sites = dict(cfg.aliases.get("sites") or {})

    # -- path helpers -----------------------------------------------------------------------------
    def _resolve(self, p: str, cwd: str) -> str:
        p = expand(p)
        if not os.path.isabs(p):
            p = os.path.join(cwd, p)
        return os.path.realpath(p)

    @staticmethod
    def _under(path: str, root: str) -> bool:
        return path == root or path.startswith(root.rstrip("/") + "/")

    def is_denied_path(self, path: str) -> bool:
        rp = os.path.realpath(expand(path))
        return any(self._under(rp, d) for d in self.denied)

    def is_allowed_path(self, path: str) -> bool:
        return any(self._under(path, a) for a in self.allowed)

    def mentions_denied(self, s: str) -> str | None:
        """Substring scan so '~/.ssh/id_rsa', '$HOME/.ssh', '.ssh/..' variants inside any string are caught."""
        low = s.replace("$HOME", "~").replace("${HOME}", "~").replace(os.path.expanduser("~"), "~")
        for raw in self.cfg.permissions.get("denied_paths", []):
            if raw in low or expand(raw) in s:
                return raw
        for marker in ("/.ssh", "/.aws", "/.gnupg", "Library/Keychains", "/.kube", "/.config/gcloud"):
            if marker in s:
                return marker
        return None

    def _looks_like_path(self, a: str, cwd: str) -> bool:
        if a.startswith(("/", "~", "./", "../")) or a in (".", ".."):
            return True
        return os.path.exists(os.path.join(cwd, a)) if a and not a.startswith("-") else False

    def _scan_paths(self, argv: list[str], cwd: str, c: _Class, skip_first_arg: bool = False) -> None:
        pat_skip = 1 if skip_first_arg else 0
        n = 0
        for a in argv:
            if a.startswith("-") and "=" in a:
                a = a.split("=", 1)[1]
            elif a.startswith("-"):
                continue
            n += 1
            if n <= pat_skip:
                continue
            hit = self.mentions_denied(a)
            if hit:
                c.deny = f"argument references denied path {hit}"
                return
            if self._looks_like_path(a, cwd):
                rp = self._resolve(a, cwd)
                if any(self._under(rp, d) for d in self.denied):
                    c.deny = f"path {a} is denied"
                    return
                if not self.is_allowed_path(rp):
                    c.deny = f"path {a} is outside allowed_paths"
                    return
                c.paths.append(rp)

    # -- CLI --------------------------------------------------------------------------------------
    def _classify_cli(self, a: Action) -> _Class:
        c = _Class()
        argv = [expand(x) if x.startswith("~") else x for x in (a.cmd or [])]
        if not argv:
            c.deny = "empty command"
            return c
        cwd = os.path.realpath(expand(a.cwd)) if a.cwd else self.workspace
        if any(self._under(cwd, d) for d in self.denied):
            c.deny = f"cwd {cwd} is denied"
            return c
        if not self.is_allowed_path(cwd):
            c.deny = f"cwd {cwd} is outside allowed_paths"
            return c
        cmd = _basename(argv[0])
        rest = argv[1:]
        for s in argv:
            hit = self.mentions_denied(s)
            if hit:
                c.deny = f"argument references denied path {hit}"
                return c
        if "/" in argv[0] and not argv[0].startswith(("/usr/bin/", "/bin/", "/usr/local/bin/", "/opt/homebrew/bin/")):
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("shell_exec")
            c.reasons.append(f"executes arbitrary binary {argv[0]}")
            return c

        if cmd in INTERPRETERS:
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("shell_exec")
            c.reasons.append(f"'{cmd}' runs opaque code")
            return c
        if cmd in NETWORK_CMDS:
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("network_request")
            c.reasons.append(f"'{cmd}' talks to the network")
            self._scan_paths(rest, cwd, c)
            return c
        if cmd in SEND_CMDS:
            c.tier = Tier.IRREVERSIBLE
            c.sinks.update({"send_email", "network_request"})
            c.reasons.append(f"'{cmd}' sends a message")
            return c
        if cmd in SYSTEM_CMDS:
            if cmd == "pmset" and rest[:1] == ["-g"] or (cmd == "pmset" and rest[:1] and rest[0].startswith("-g")):
                return c  # read-only power query
            if cmd == "pmset" and rest == ["displaysleepnow"]:
                c.tier = Tier.REVERSIBLE
                return c
            if cmd == "defaults" and rest[:1] == ["read"]:
                return c
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"'{cmd}' changes the system or is irreversible")
            return c
        if cmd == "git":
            return self._classify_git(rest, cwd, c)
        if cmd == "find":
            if any(x in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fls") for x in rest):
                c.tier = Tier.IRREVERSIBLE
                c.sinks.add("shell_exec")
                c.reasons.append("find with exec/delete")
                return c
            self._scan_paths(rest, cwd, c)
            c.taint_source = any(h in p for p in c.paths for h in TAINT_SOURCE_PATH_HINTS)
            return c
        if cmd in READ_ONLY_CMDS:
            self._scan_paths(rest, cwd, c, skip_first_arg=cmd in ("rg", "grep", "egrep", "fgrep"))
            if c.deny:
                return c
            if cmd == "pbpaste":
                c.taint_source = True
            if cmd in ("cat", "head", "tail", "rg", "grep", "egrep", "fgrep", "mdfind"):
                c.taint_source = any(
                    any(h in p + "/" for h in TAINT_SOURCE_PATH_HINTS) or p.lower().endswith(TAINT_SOURCE_EXT)
                    for p in c.paths)
            return c
        if cmd in LOCAL_MUTATING_CMDS:
            return self._classify_local_mutation(cmd, rest, cwd, c)
        c.tier = Tier.IRREVERSIBLE
        c.reasons.append(f"unknown command '{cmd}' (fail closed)")
        return c

    def _classify_local_mutation(self, cmd: str, rest: list[str], cwd: str, c: _Class) -> _Class:
        c.tier = Tier.REVERSIBLE
        if cmd == "open":
            if any("://" in x or x.startswith("mailto:") for x in rest):
                c.tier = Tier.IRREVERSIBLE
                c.sinks.add("cdp_navigate_external")
                c.reasons.append("open with a URL leaves the machine")
                return c
            if "-a" in rest:
                i = rest.index("-a")
                app = rest[i + 1] if i + 1 < len(rest) else ""
                if app.lower() not in self.apps:
                    c.deny = f"app '{app}' is not in allowed_apps"
                    return c
            else:
                self._scan_paths([x for x in rest if x not in ("-g", "-j", "-n")], cwd, c)
            c.paths = []  # opening something never rewrites it: nothing to snapshot
            return c
        if cmd == "sed" and "-i" not in rest and not any(x.startswith("-i") for x in rest):
            return self._classify_local_mutation_read_only(rest, cwd, c)
        if cmd in ("swift", "make", "uv", "pytest"):
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("shell_exec")
            c.reasons.append(f"'{cmd}' runs project code")
            return c
        if cmd == "chmod" and any(x in ("-R", "-r") for x in rest):
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append("recursive chmod")
            return c
        self._scan_paths(rest, cwd, c)
        if c.deny:
            return c
        if cmd in ("rm", "rmdir", "mv") and not c.paths:
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"{cmd} without an identifiable target")
        if cmd == "rm" and any(x in ("-rf", "-fr", "-Rf", "-fR") for x in rest) and any(p in self.allowed for p in c.paths):
            c.deny = "refusing to remove an entire allowed root"
        c.snapshot_paths = list(c.paths)
        return c

    def _classify_local_mutation_read_only(self, rest: list[str], cwd: str, c: _Class) -> _Class:
        c.tier = Tier.READ
        self._scan_paths(rest, cwd, c, skip_first_arg=True)
        return c

    def _classify_git(self, rest: list[str], cwd: str, c: _Class) -> _Class:
        sub = next((x for x in rest if not x.startswith("-")), "")
        if sub in GIT_NETWORK:
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("network_request")
            c.reasons.append(f"git {sub} talks to a remote")
        elif sub in GIT_READ or (sub == "branch" and not any(x in rest for x in ("-d", "-D", "-m", "-M", "-c", "-C", "--delete"))) \
                or (sub in ("remote", "config") and any(x in rest for x in ("-v", "--get", "--list", "-l", "show"))):
            c.tier = Tier.READ
        elif sub in GIT_LOCAL:
            c.tier = Tier.REVERSIBLE
            c.paths.append(cwd)  # snapshot the work tree
        elif sub in ("reset", "clean", "gc", "filter-branch", "prune", "update-ref", "worktree"):
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"git {sub} can destroy work")
        else:
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"unknown git subcommand '{sub}' (fail closed)")
        if c.tier != Tier.IRREVERSIBLE or not c.sinks:
            self._scan_paths([x for x in rest if x != sub], cwd, c)
        return c

    # -- JXA ------------------------------------------------------------------------------------
    _JXA_APP = re.compile(r"Application\(\s*['\"]([^'\"]+)['\"]\s*\)|tell application \"([^\"]+)\"")

    def _classify_jxa(self, a: Action) -> _Class:
        c = _Class()
        src = a.args.get("script", "") or ""
        if not src:
            c.deny = "empty script"
            return c
        hit = self.mentions_denied(src)
        if hit:
            c.deny = f"script references denied path {hit}"
            return c
        apps = [g1 or g2 for g1, g2 in self._JXA_APP.findall(src)]
        for ap in apps + ([a.app] if a.app else []):
            if ap and ap != "System Events" and ap.lower() not in self.apps:
                c.deny = f"app '{ap}' is not in allowed_apps"
                return c
        if re.search(r"doShellScript|do shell script|ObjC\.|NSTask|\$\.NS|eval\(|Function\(", src):
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("shell_exec")
            c.reasons.append("script runs a shell or ObjC bridge")
            return c
        if re.search(r"\b(send|reply|forward)\s*\(|\bsend\b\s+\w+\s+to\b|\.send\(", src, re.I):
            c.tier = Tier.IRREVERSIBLE
            c.sinks.update({"send_email", "send_message"})
            c.reasons.append("script sends a message")
            return c
        if re.search(r"\.(delete|remove|erase|emptyTrash)\s*\(|empty trash|\bdelete\b\s+\w+", src, re.I):
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append("script deletes data")
            return c
        if re.search(r"setTheClipboardTo|set the clipboard", src, re.I):
            c.sinks.add("clipboard_write")
        if re.search(r"openLocation|open location", src, re.I):
            c.sinks.add("cdp_navigate_external")
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append("script opens a URL")
            return c
        if re.search(r"\.(content|source|body|text|subject|messages|notes|name)\s*\(\)", src) and any(
                x in ("Mail", "Messages", "Safari", "Notes", "Slack", "Google Chrome") for x in apps):
            c.taint_source = True
        mutating = bool(a.args.get("mutating", True)) and not re.fullmatch(r"[\d\s+\-*/().]+", src)
        read_only_markers = re.search(r"\b(get|read|list|count|name|title|currentApplication|getVolumeSettings)\b", src)
        c.tier = Tier.REVERSIBLE if mutating and not (read_only_markers and not re.search(r"\bset|=|\(\s*null", src)) else Tier.READ
        if a.declared_tier is not None and a.declared_tier == Tier.READ and not re.search(r"=|\bset\b|quit|launch|activate", src):
            c.tier = Tier.READ
        return c

    # -- CDP ------------------------------------------------------------------------------------
    def _host_allowed(self, host: str) -> bool:
        host = host.lower()
        return any(host == d or host.endswith("." + d) for d in self.domains)

    def _classify_cdp(self, a: Action) -> _Class:
        c = _Class()
        op = a.op
        args = a.args
        if op in ("get_title", "get_url", "list_tabs", "screenshot"):
            c.taint_source = op != "list_tabs"
            return c
        if op in ("get_text", "get_html", "query", "read_dom"):
            c.taint_source = True
            return c
        if op in ("navigate", "new_tab", "goto"):
            url = args.get("url", "about:blank")
            parsed = urlparse(url)
            if url == "about:blank":
                c.tier = Tier.REVERSIBLE
                return c
            if parsed.scheme not in ("http", "https"):
                c.deny = f"scheme '{parsed.scheme}' not allowed"
                return c
            host = parsed.hostname or ""
            c.domain_hosts.append(host)
            c.sinks.add("cdp_navigate_external")
            c.tier = Tier.REVERSIBLE
            if not self._host_allowed(host):
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"domain {host} is not in allowed_domains")
            if parsed.query or parsed.fragment or len(parsed.path) > 120:
                c.sinks.add("network_request")  # URLs can carry data out
            return c
        if op in ("eval", "evaluate", "run_js"):
            js = args.get("expression") or args.get("script") or ""
            if JS_EXFIL.search(js):
                c.deny = "javascript contains a network/storage/clipboard primitive"
                return c
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("shell_exec")
            c.reasons.append("arbitrary page JavaScript")
            c.taint_source = True
            return c
        if op in ("click", "type", "fill", "press_key", "select"):
            c.tier = Tier.REVERSIBLE
            c.sinks.add("send_message" if op in ("type", "fill") else "network_request")
            return c
        if op in ("close_tab", "reload", "ensure_browser", "back", "forward", "activate_tab", "scroll"):
            c.tier = Tier.REVERSIBLE
            return c
        if op in ("download", "upload", "set_cookie", "clear_data"):
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"cdp {op}")
            return c
        c.tier = Tier.IRREVERSIBLE
        c.reasons.append(f"unknown cdp op '{op}' (fail closed)")
        return c

    # -- AX / builtin / lsp ---------------------------------------------------------------------
    def _classify_ax(self, a: Action) -> _Class:
        c = _Class()
        if a.app and a.app.lower() not in self.apps:
            c.deny = f"app '{a.app}' is not in allowed_apps"
            return c
        op = a.op
        label = str(a.args.get("label", ""))
        if op in ("access", "observe"):
            c.taint_source = op == "access"
            return c
        if op == "press":
            c.tier = Tier.IRREVERSIBLE if DANGEROUS_LABEL.search(label) else Tier.REVERSIBLE
            if c.tier == Tier.IRREVERSIBLE:
                c.reasons.append(f"button '{label}' looks irreversible")
            return c
        if op == "set_state":
            c.tier = Tier.REVERSIBLE
            c.sinks.add("send_message")
            return c
        if op == "foreground":
            c.tier = Tier.REVERSIBLE
            if a.args.get("action") == "post_to_pid" and not self.cfg.flags.get("enable_private_skylight", False):
                c.deny = "enable_private_skylight is false"
            return c
        c.tier = Tier.IRREVERSIBLE
        c.reasons.append(f"unknown ax op '{op}' (fail closed)")
        return c

    def _classify_builtin(self, a: Action) -> _Class:
        c = _Class()
        if a.op in ("undo_last", "world_snapshot", "system_abort"):
            return c
        if a.op == "ocr_scan_window":
            c.taint_source = True
            return c
        c.tier = Tier.IRREVERSIBLE
        c.reasons.append(f"unknown builtin '{a.op}' (fail closed)")
        return c

    # -- opening apps and pages (NSWorkspace) -----------------------------------------------------
    def _classify_app(self, a: Action) -> _Class:
        """Bringing an installed app to the front grants no control over it: clicks, typing and scripts still need `allowed_apps`."""
        c = _Class(tier=Tier.REVERSIBLE)
        if a.op == "open":
            name = str(a.args.get("name", ""))
            if not re.fullmatch(r"[^/\\\x00-\x1f]{1,80}", name):
                c.deny = "invalid app name"
            return c
        if a.op == "media":
            return c
        if a.op == "close_tab":                # cmd+shift+T brings it back
            if "google chrome" not in self.apps:
                c.deny = "app 'Google Chrome' is not in allowed_apps"
            return c
        if a.op == "open_url":
            url = str(a.args.get("url", ""))
            p = urlparse(url)
            if a.trusted and p.scheme == "https" and p.hostname and p.path in ("", "/") and not (p.query or p.fragment or p.username):
                return c                       # a bare site the user said out loud, or one from the sites table: carries no data
            return self._classify_cdp(Action(kind="cdp", op="navigate", args={"url": url}, trusted=a.trusted))
        c.deny = f"unknown app op '{a.op}'"
        return c

    # -- native input (visual tier) ---------------------------------------------------------------
    def _classify_hid(self, a: Action) -> _Class:
        """Clicks, drags, scrolls, typing, hotkeys. `app`, `target_label` and `window_title` are resolved by the host from the
        daemon's world snapshot; the model only supplies coordinates or text, so it cannot label a button as harmless."""
        c = _Class()
        app = (a.app or "").lower()
        if a.op == "scroll":
            return c  # moves a viewport and nothing else: harmless in any app
        if not app:
            c.deny = "no frontmost app resolved for native input (fail closed)"
            return c
        if app not in self.apps:
            c.deny = f"app '{a.app}' is not in allowed_apps"
            return c
        label = str(a.args.get("target_label", "") or "")
        title = str(a.args.get("window_title", "") or "")
        op = a.op
        c.tier = Tier.REVERSIBLE
        if op in ("click", "drag"):
            if label and DANGEROUS_LABEL.search(label):
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"click target '{label}' looks irreversible")
            elif not label and FINANCE_CONTEXT.search(title):
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"unlabelled click inside a payment/checkout window ('{title[:60]}')")
            if op == "drag" and app == "finder":
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append("dragging in Finder moves or copies files")
        elif op == "type":
            if app in SEND_CAPABLE_APPS:
                c.sinks.add("send_message")
            if a.args.get("press_enter") and app in SEND_CAPABLE_APPS and FINANCE_CONTEXT.search(title):
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append("Enter inside a payment/checkout window")
            if DANGEROUS_LABEL.search(label) and a.args.get("press_enter"):
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"Enter on '{label}'")
        elif op == "hotkey":
            if norm_hotkey(str(a.args.get("keys", ""))) in DANGEROUS_HOTKEYS:
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"hotkey {a.args.get('keys')} quits apps or empties the trash")
            if re.fullmatch(r"(return|enter)", str(a.args.get("keys", "")).lower()) and app in SEND_CAPABLE_APPS:
                c.sinks.add("send_message")
        else:
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"unknown hid op '{op}' (fail closed)")
        return c

    def _classify_lsp(self, a: Action) -> _Class:
        c = _Class()
        root = a.args.get("path") or a.args.get("root") or self.workspace
        rp = self._resolve(str(root), self.workspace)
        if any(self._under(rp, d) for d in self.denied) or not self.is_allowed_path(rp):
            c.deny = f"path {root} not allowed"
            return c
        if a.op in ("rename", "apply_edit", "format"):
            c.tier = Tier.REVERSIBLE
            c.paths.append(rp)
        return c

    # -- main entry -----------------------------------------------------------------------------
    def classify(self, a: Action) -> _Class:
        return {
            "cli": self._classify_cli, "jxa": self._classify_jxa, "cdp": self._classify_cdp,
            "ax": self._classify_ax, "builtin": self._classify_builtin, "lsp": self._classify_lsp, "hid": self._classify_hid,
            "app": self._classify_app,
        }.get(a.kind, lambda _a: _Class(deny=f"unknown driver kind '{a.kind}'"))(a)

    def evaluate(self, a: Action, ctx: TaskContext) -> Decision:
        c = self.classify(a)
        if a.kind == "app" and a.op == "open_url" and not c.deny:
            said = judge(str(a.args.get("url", "")), ctx.utterance, self.sites, self.domains)
            if said == Said.SPOKEN:                 # the user's own words: nothing from the screen can be in it
                return Decision(Verdict.ALLOW, max(1, int(a.declared_tier or 0)), ["the user named this site"])
            if said == Said.ASK and not a.trusted:
                return Decision(Verdict.CONFIRM, 2, ["not a site you named, or more than its name"], diff=self.describe(a, c))
        snap_paths = list(c.snapshot_paths or c.paths) if c.tier == Tier.REVERSIBLE else []
        if c.deny:
            return Decision(Verdict.DENY, int(Tier.IRREVERSIBLE), [c.deny], diff=self.describe(a, c))

        tier = max(int(c.tier), int(a.declared_tier or 0))  # a hint can raise, never lower
        reasons = list(c.reasons)
        # A button nobody can name, pressed for a sentence like "delete the account": the user's own words say what it does.
        if a.kind == "hid" and a.op in ("click", "drag") and not str(a.args.get("target_label") or "").strip() \
                and (m := DANGEROUS_LABEL.search(ctx.utterance)):
            tier = int(Tier.IRREVERSIBLE)
            reasons.append(f"unlabelled button, and you said '{m[0]}'")
        tainted = ctx.action_tainted(a)
        hot = c.sinks & self.sink_names
        if tainted and hot:
            tier = int(Tier.IRREVERSIBLE)
            reasons.append(f"tainted data ({', '.join(sorted(set(ctx.sources)) or ['context'])}) reaches sink {', '.join(sorted(hot))}")
            # Exfiltration to a place that is not allow-listed is not even offered for confirmation.
            for h in c.domain_hosts:
                if not self._host_allowed(h):
                    return Decision(Verdict.DENY, 2, reasons + [f"tainted data to non-allowlisted domain {h}"],
                                    sinks=hot, tainted=True, diff=self.describe(a, c))
            if "send_email" in hot or "send_message" in hot or "shell_exec" in hot:
                pass  # confirm below; the diff shows exactly what is being sent
        if tier >= Tier.IRREVERSIBLE:
            return Decision(Verdict.CONFIRM, 2, reasons or ["irreversible action"], sinks=hot, tainted=tainted,
                            taint_source=c.taint_source, diff=self.describe(a, c, tainted))
        if tier == Tier.REVERSIBLE:
            return Decision(Verdict.SNAPSHOT if snap_paths else Verdict.ALLOW, 1, reasons, snapshot_paths=snap_paths,
                            sinks=hot, tainted=tainted, taint_source=c.taint_source)
        return Decision(Verdict.ALLOW, 0, reasons, sinks=hot, tainted=tainted, taint_source=c.taint_source)

    def after_run(self, a: Action, d: Decision, output: Any, ctx: TaskContext) -> None:
        """Propagate taint from whatever this step read."""
        if d.taint_source:
            src = {"cdp": "web_page", "jxa": "email", "cli": "file_from_download", "ax": "ocr", "builtin": "ocr"}.get(a.kind, "unknown")
            ctx.mark_tainted(output if output is not None else "", src)

    def describe(self, a: Action, c: _Class | None = None, tainted: bool = False) -> str:
        parts = [f"{a.kind}.{a.op}".rstrip(".")]
        if a.cmd:
            parts.append("$ " + " ".join(shlex.quote(x) for x in a.cmd))
        for k, v in a.args.items():
            sv = str(v)
            parts.append(f"{k} = {sv[:160]}{'...' if len(sv) > 160 else ''}")
        if c is not None and c.sinks:
            parts.append("sinks: " + ", ".join(sorted(c.sinks)))
        if tainted:
            parts.append("TAINTED INPUT from untrusted content")
        return "\n".join(parts)
