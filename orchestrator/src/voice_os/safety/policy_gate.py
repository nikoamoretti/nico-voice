"""Deterministic 3-tier reversibility gate with data-taint tracking.

This module is host code. No model output can change a verdict: a plan may *raise* an action's tier
(declared_tier) but never lower it, unknown things fail closed, and tainted data reaching a sink is
always Tier 2 (hard pause) or an outright deny.

  Tier 0  read-only                          -> ALLOW
  Tier 1  reversible local mutation          -> SNAPSHOT (APFS cp -cR) then run
  Tier 2  irreversible, or tainted -> sink   -> CONFIRM (spoken "confirm" or physical Return)
  DENY    denied paths, denied or disallowed apps, exfil primitives, unknown driver kinds

Two modes. A turn is *interactive* when the config says so AND the session is one the user is watching (`TaskContext.interactive`):
any app but `denied_apps` may be controlled, what is on screen does not taint the turn, and a web address opens. Every other turn is
*strict*: `allowed_apps`, `allowed_domains`, and everything seen is untrusted. Denied paths and apps are denied in both.
"""
from __future__ import annotations

import os
import re
import shlex
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from typing import Any
from urllib.parse import unquote, urlparse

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
    interactive: bool = False           # the user is watching this session (set by the orchestrator, never by a model)
    context_tainted: bool = False
    snippets: list[str] = field(default_factory=list)
    tokens: set[str] = field(default_factory=set)
    sources: list[str] = field(default_factory=list)

    MIN_SNIPPET = 8
    MAX_SNIPPETS = 400

    def mark_tainted(self, data: Any, source: str = "unknown") -> None:
        if self.interactive and source in ON_SCREEN_SOURCES:
            return                      # the user is looking at the same screen; files, pages and mail read by a tool still count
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
             "cherry-pick", "mv", "rm", "init", "revert", "branch", "remote", "apply", "am"}   # not config: it can name programs git runs
GIT_NETWORK = {"push", "pull", "fetch", "clone", "submodule", "ls-remote", "send-email", "request-pull"}
TAINT_SOURCE_PATH_HINTS = ("/Downloads/", "/Mail/", "/Messages/")
TAINT_SOURCE_EXT = (".pdf", ".eml", ".emlx", ".html", ".htm", ".mbox", ".webarchive")

DANGEROUS_LABEL = re.compile(
    r"\b(send|submit|delete|remove|erase|pay|buy|purchase|order|post|publish|share|transfer|confirm|"
    r"empty trash|sign out|log ?out|uninstall|reset|format|wipe|accept|agree|install|allow|authorize|"
    r"grant|subscribe|checkout|check out|place order|wire)\b", re.I)
JS_EXFIL = re.compile(r"fetch\s*\(|XMLHttpRequest|WebSocket|sendBeacon|navigator\.clipboard|document\.cookie|"
                      r"localStorage|sessionStorage|indexedDB|new\s+Image|import\s*\(|eval\s*\(|window\.open|"
                      r"location\s*(\.href)?\s*=", re.I)


ON_SCREEN_SOURCES = {"screen_frame", "ax_tree", "ocr"}
BROWSERS = ("Google Chrome", "Safari", "Brave Browser", "Arc")          # whose tabs can be listed and closed
BUTTON_ROLES = {"AXButton", "AXMenuItem", "AXMenuButton", "AXLink", "AXToolbarButton"}
TERMINAL_APPS = {"terminal", "iterm2", "iterm", "warp", "ghostty", "kitty", "alacritty", "wezterm", "hyper"}
ENTER_KEYS = {"return", "enter"}
FINANCE_CONTEXT = re.compile(r"\b(checkout|check out|payment|pay now|billing|cart|bank|banking|wire transfer|invoice|"
                             r"credit card|paypal|stripe|venmo|brokerage|trade|order summary|place order)\b", re.I)
COMMS_APPS = {"mail", "messages", "slack", "discord", "telegram", "whatsapp", "signal", "microsoft teams", "teams",
              "zoom", "outlook", "google chrome", "safari", "chromium", "arc", "firefox", "microsoft edge", "notes"}
# typing into these can publish or send text; plain editors are local and reversible
SEND_CAPABLE_APPS = COMMS_APPS - {"notes"}
_KEY_ALIASES = {"command": "cmd", "meta": "cmd", "option": "alt", "opt": "alt", "control": "ctrl", "escape": "esc",
                "backspace": "delete", "del": "delete"}
_MODIFIERS = {"cmd", "alt", "ctrl", "shift", "fn"}


def norm_hotkey(spec: str) -> frozenset[str]:
    """As HIDActuator.parseHotkey presses it: every modifier, and only the last other key ("cmd+x+q" quits). fn changes nothing."""
    tokens = [_KEY_ALIASES.get(t, t) for t in re.split(r"[+\s]+", spec.lower().strip()) if t]
    return frozenset([t for t in tokens if t in _MODIFIERS - {"fn"}] + [t for t in tokens if t not in _MODIFIERS][-1:])


# The daemon's other keys (`HIDActuator.keycodes`), as norm_hotkey names them: none of them presses the button that has the focus.
PLAIN_KEYS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789=-[]';\\,/.`") | {
    "tab", "delete", "forwarddelete", "esc", "left", "right", "down", "up", "home", "end", "pageup", "pagedown",
    "f1", "f2", "f3", "f4", "f5", "f6", "f7", "f8", "f9", "f10", "f11", "f12"}


def presses_focus(op: str, args: dict[str, Any]) -> str:
    """The key in this typing or hotkey that presses the button with the keyboard focus: "enter", "space", or "" for none.
    `focused_button` is judged only where this says so, and the host leaves it out only where it says "" (`focus_matters`)."""
    if op == "type":
        text = str(args.get("text", ""))
        return "enter" if args.get("press_enter") or "\n" in text or "\r" in text else ""
    if op == "hotkey":
        keys = norm_hotkey(str(args.get("keys", "")))
        return "enter" if keys & ENTER_KEYS else "space" if keys - {"shift"} == {"space"} else ""
    return ""


DANGEROUS_HOTKEYS = {norm_hotkey(h) for h in ("cmd+q", "cmd+alt+esc", "cmd+shift+delete", "cmd+alt+shift+delete", "cmd+alt+q",
                                              "ctrl+cmd+q", "cmd+shift+q", "ctrl+alt+cmd+q")}


def _basename(cmd: str) -> str:
    return os.path.basename(cmd)


def app_name_key(name: str) -> str:
    """'/System/Applications/Passwords.app' and 'passwords' are the same app."""
    return name.strip().rstrip("/").rsplit("/", 1)[-1].lower().removesuffix(".app").strip()


_QUOTED = re.compile(r"""'([^'\n]{2,120})'|"([^"\n]{2,120})"|`([^`\n]{2,120})`""")
_JS_ESCAPE = re.compile(r"\\u\{([0-9a-fA-F]{1,6})\}|\\u([0-9a-fA-F]{4})|\\x([0-9a-fA-F]{2})")


def unescape_js(s: str) -> str:
    """'Passw\\u006frds' is 'Passwords' to the script engine, so it is to the gate as well."""
    return _JS_ESCAPE.sub(lambda m: chr(min(int(m[1] or m[2] or m[3], 16), 0x10FFFF)), s)


def quoted_strings(s: str) -> list[str]:
    return [a or b or c for a, b, c in _QUOTED.findall(s)]


# A model-written script runs unasked only if every statement has one of these shapes: open, read a name, play, set the volume.
# Scripts are a programming language; listing what is dangerous in one cannot be done, so everything else is asked.
_STR = r"""(?:'[^'\\]*'|"[^"\\]*")"""
_APP = rf"Application(?:\.currentApplication\(\)|\(\s*{_STR}\s*\))"
_TARGET = rf"(?:{_APP}|[A-Za-z_]\w*)"
_STEP = (r"(?:\.(?:windows|documents|tabs|notes|activeTab|currentTab|currentTrack|frontmost|getVolumeSettings\(\))"
         rf"|\[\d+\]|\.byName\(\s*{_STR}\s*\))")
_SAFE_STATEMENTS = [re.compile(p) for p in (
    rf"(?:var|let|const)\s+\w+\s*=\s*{_APP}",
    r"\w+\.includeStandardAdditions\s*=\s*true",
    rf"{_TARGET}{_STEP}*\.(?:name|title|url|length|running|playerState|outputVolume|outputMuted)(?:\(\))?",
    rf"{_TARGET}\.(?:activate|play|pause|playpause|nextTrack|previousTrack)\(\)",
    rf"{_TARGET}\.setVolume\(\s*null\s*,\s*\{{\s*(?:outputVolume\s*:\s*\d{{1,3}}|outputMuted\s*:\s*(?:true|false))\s*\}}\s*\)",
    r"[\d\s+\-*/().]+",
)]


def harmless_script(src: str) -> bool:
    statements = [x.strip() for x in re.split(r"[;\n]", src) if x.strip()]
    return all(any(p.fullmatch(x) for p in _SAFE_STATEMENTS) for x in statements)


# What may be typed into a terminal and run without a question. Same rule as for scripts: recognised, or asked.
SHELL_SAFE = READ_ONLY_CMDS | {"cd", "mkdir", "touch", "clear", "history", "find"}
SHELL_SAFE_GIT = {"status", "log", "diff", "show", "rev-parse", "ls-files", "blame", "describe", "shortlog", "branch", "add",
                  "commit", "switch", "stash", "grep"}
_SHELL_SEGMENTS = re.compile(r"&&|\|\||[<>]\(|[;|\n\r]|\$\(|`|(?<![>&])&(?![>&])")
_SECRET_FOLDER = re.compile(r"""(?:^|[\s/='"])(\.ssh|\.aws|\.gnupg|\.kube|\.config/gcloud)(?=$|[/\s'";|&)])""", re.I)


GIT_GLOBAL_SAFE = {"--no-pager", "-P", "--no-optional-locks", "--literal-pathspecs"}


def _long(arg: str, option: str, shortest: int) -> bool:
    """`arg` is this long option or an abbreviation of it: "--outp=x" is "--output=x" to sort and git."""
    name = arg.split("=", 1)[0]
    return len(name) >= shortest and option.startswith(name)


def _short(arg: str, letters: str, valued: str = "") -> bool:
    """One of `letters` is among the short options glued together in `arg`. A `valued` one takes the rest as its value."""
    if arg.startswith("-") and not arg.startswith("--"):
        for x in arg[1:]:
            if x in letters or x in valued:
                return x in letters
    return False


def not_just_reading(cmd: str, rest: list[str]) -> str | None:
    """Why a command that normally only reads (or, for git, only changes the work tree) does more with these arguments."""
    if cmd == "find" and any(x in ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fls") or x.startswith("-fprint") for x in rest):
        return "find deletes, writes or runs things"
    if cmd == "rg" and any(_long(x, "--pre", 5) or _long(x, "--hostname-bin", 14) for x in rest):
        return "rg runs a program"
    if cmd == "sort" and any(_short(x, "o", "ktST") or _long(x, "--output", 3) or _long(x, "--compress-program", 4) for x in rest):
        return "sort writes a file or runs a program"
    if cmd == "uniq":
        words = [x for before, x in zip([""] + rest, rest)
                 if (x == "-" or not x.startswith("-")) and before not in ("-f", "-s", "-w", "--skip-fields", "--skip-chars", "--check-chars")]
        if len(words) > 1:
            return "uniq writes its second file"
    if cmd == "tree" and any(_short(x, "oR") for x in rest):
        return "tree writes a file"
    if cmd == "git":
        at = next((i for i, x in enumerate(rest) if not x.startswith("-")), len(rest))
        sub, args = rest[at] if at < len(rest) else "", rest[at + 1:]
        if not set(rest[:at]) <= GIT_GLOBAL_SAFE:
            return "a git option before the subcommand can run programs"
        if any(_long(x, "--output", 5) for x in args):
            return f"git {sub} writes a file"
        if sub == "grep" and any(_short(x, "O", "efmABC") or _long(x, "--open-files-in-pager", 4) for x in args):
            return "git grep opens the files in a program"
        if sub == "rebase" and any(_short(x, "x", "sXCS") or _long(x, "--exec", 4) for x in args):
            return "git rebase runs a program"
        if sub == "reflog" and {"expire", "delete"} & set(args):
            return "git reflog discards history"
    return None


# sed is a language that can write files ("w") and run programs ("e"): as for scripts, only recognised shapes go unasked.
def _sed_pattern(end: str) -> str:
    # The two seds disagree on whether a delimiter inside [...] ends the pattern, so a pattern with one there is not recognised.
    return rf"(?:\\[^\n]|\[\^?\]?(?:\[:\w+:\]|(?!{end})[^\]\[\n])*\]|(?!{end})[^\\\[\n])*"


_SED_ADDRESS = rf"(?:\d+|\$|/{_sed_pattern('/')}/)"
_SED_STATEMENT = re.compile(
    rf"\s*(?:{_SED_ADDRESS}\s*(?:,\s*{_SED_ADDRESS}\s*)?!?\s*)?"
    rf"(?:[pdPDgGhHxnN=]|q\d*|s(?P<s>[^\w\s\\\[\]]){_sed_pattern('(?P=s)')}(?P=s)(?:\\[^\n]|(?!(?P=s))[^\\\n])*(?P=s)[gpIi\d]*"
    r"|y/[^/\\\n]*/[^/\\\n]*/)[ \t]*(?:[;\n]|$)")


def _harmless_sed(script: str) -> bool:
    at = 0
    while at < len(script):
        m = _SED_STATEMENT.match(script, at)
        if not m:
            return False
        at = m.end()
    return True


def sed_call(rest: list[str]) -> tuple[bool, list[str]] | None:
    """(edits in place, its files), or None when an option or the script is not a recognised harmless one."""
    in_place, scripts, words, args = False, [], [], list(rest)
    while args:
        x = args.pop(0)
        if x == "-" or not x.startswith("-"):
            words.append(x)
        elif re.fullmatch(r"-[nErsu]+|--(?:quiet|silent|regexp-extended|posix)", x):
            continue
        elif m := re.fullmatch(r"(?:-[nErsu]*e|--expression=?)(.*)", x, re.S):
            if not m[1] and "=" not in x and not args:
                return None
            scripts.append(m[1] if m[1] or "=" in x else args.pop(0))
        elif re.fullmatch(r"-i[\w.]*", x):
            in_place = True
            if x == "-i" and args and re.fullmatch(r"(?:\.\w+)?", args[0]):     # the Mac's sed takes the backup's ending as a word
                args.pop(0)
        else:
            return None
    if not scripts:
        scripts, words = words[:1], words[1:]
    return (in_place, words) if scripts and all(map(_harmless_sed, scripts)) else None


def risky_shell_line(line: str) -> str | None:
    """Why a line typed into a terminal needs a yes. None only if the command word of every part of it is a known safe one."""
    if re.search(r"(?<![>\d&])>(?![>&])", line):
        return "overwrites a file"
    if re.search(r"(?:^|[\s/=])\.[^/\s]*[*?\[{$]", line):
        return "uses a wildcard on a hidden folder"
    for seg in _SHELL_SEGMENTS.split(line):
        words = [w.strip("'\"()") for w in seg.split()]
        assigned = 0
        while assigned < len(words) and re.fullmatch(r"\w+=.*", words[assigned]):
            assigned += 1
        words = words[assigned:]
        if not words or not words[0]:
            continue
        if assigned:
            return "sets a variable for a command"                  # PAGER, GIT_EXTERNAL_DIFF, PATH: which program it runs
        cmd, rest = os.path.basename(words[0]), words[1:]
        if "/" in words[0] and not words[0].startswith(("/usr/bin/", "/bin/")):
            return f"runs {words[0]}"
        if cmd == "git":
            sub = rest[0] if rest else ""
            if sub not in SHELL_SAFE_GIT or {"-D", "-d", "--delete", "drop", "clear", "--force", "-f"} & set(rest) \
                    or not_just_reading(cmd, rest):
                return "is a git command that can leave the machine, run code or discard work"
        elif cmd not in SHELL_SAFE:
            return f"runs '{cmd}'"
        elif why := not_just_reading(cmd, rest):
            return f"is more than reading: {why}"
        if cmd in ("git", "sort", "uniq", "tree", "find", "rg") and any(
                "$" in x or x.startswith(("{", "\\")) or re.match(r"-[^=]*[\\'\"{]", x) for x in rest):
            return f"gives '{cmd}' an option only the shell can read"
    return None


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
        self.denied_apps = [app_name_key(a) for a in cfg.denied_apps]
        self.denied_bundles = [b.lower() for b in cfg.denied_bundle_ids]
        self.interactive_mode = cfg.policy_mode == "interactive"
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
        rp = os.path.realpath(expand(path)).lower()                 # the Mac's file system ignores case
        return any(self._under(rp, d.lower()) for d in self.denied)

    def is_allowed_path(self, path: str) -> bool:
        return any(self._under(path, a) for a in self.allowed)

    def mentions_denied(self, s: str) -> str | None:
        """Substring scan so '~/.ssh/id_rsa', '$HOME/.ssh', '.ssh/..' variants inside any string are caught."""
        text = s.lower()
        low = text.replace("${home}", "~").replace("$home", "~").replace(os.path.expanduser("~").lower(), "~")
        for raw in self.cfg.permissions.get("denied_paths", []):
            if self._names_root(raw.lower(), low) or self._names_root(expand(raw).lower(), text):
                return raw
        for marker in ("/.ssh", "/.aws", "/.gnupg", "Library/Keychains", "/.kube", "/.config/gcloud"):
            if re.search(re.escape(marker.lower()) + r"(?![\w-])", text):
                return marker
        return None

    @staticmethod
    def _names_root(root: str, text: str) -> bool:
        """An absolute root ("/etc", "/System") has to start a path of its own: "src/system/" is a project folder."""
        before = r"(?<![\w.~-])" if root.startswith("/") else ""
        return re.search(before + re.escape(root) + r"(?![\w-])", text) is not None

    def points_at_denied(self, text: str) -> str | None:
        """Text that *is* a path or file address (not a sentence mentioning one) and leads somewhere denied."""
        t = text.strip().strip("'\"")
        if not re.match(r"(file:|~|/|\$HOME|\$\{HOME\})", t, re.I) or "\n" in t:
            return None
        p = re.sub(r"^file:(//(localhost)?)?", "", t, flags=re.I)
        p = unquote(p.replace("${HOME}", "~").replace("$HOME", "~"))
        return p if self.is_denied_path(p) or self.mentions_denied(p) else None

    # -- apps ---------------------------------------------------------------------------------------
    def is_denied_app(self, name: str) -> bool:
        key = app_name_key(name)
        return any(key == d or key.startswith(d + " ") for d in self.denied_apps) or any(key.startswith(b) for b in self.denied_bundles)

    def _app_refusal(self, name: str, interactive: bool) -> str | None:
        if self.is_denied_app(name):
            return f"app '{name}' is in denied_apps"
        if not interactive and app_name_key(name) not in self.apps:
            return f"app '{name}' is not in allowed_apps"
        return None

    def browsers(self, interactive: bool) -> list[str]:
        """The browsers whose tabs may be listed and closed."""
        return [b for b in BROWSERS if not self._app_refusal(b, interactive)]

    def _denied_app_in(self, text: str) -> str | None:
        """A quoted string in a script or command that is a password store: its name or bundle id, not a note about it."""
        for q in quoted_strings(text):
            key = app_name_key(q)
            if any(key == d or re.fullmatch(re.escape(d) + r" \d.*", key) for d in self.denied_apps) \
                    or ("." in key and " " not in key and any(key.startswith(b) for b in self.denied_bundles)):
                return q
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
    def _classify_cli(self, a: Action, interactive: bool = False) -> _Class:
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
        if cmd == "key" or cmd == "security":                        # both hand out stored passwords and API keys
            c.deny = f"'{cmd}' reads stored secrets"
            return c
        if cmd in INTERPRETERS and (hit := next((h for s in rest if (h := self._denied_app_in(s))), None)):
            c.deny = f"app '{hit}' is in denied_apps"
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
            if why := not_just_reading(cmd, rest):
                return self._more_than_reading(why, rest, cwd, c)
            self._scan_paths(rest, cwd, c)
            c.taint_source = any(h in p for p in c.paths for h in TAINT_SOURCE_PATH_HINTS)
            return c
        if cmd in READ_ONLY_CMDS:
            if why := not_just_reading(cmd, rest):
                return self._more_than_reading(why, rest, cwd, c)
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
            c = self._classify_local_mutation(cmd, rest, cwd, c, interactive)
            if interactive and cmd in ("rm", "rmdir") and not c.deny:  # snapshotted all the same, but the user is there to be asked
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"'{cmd}' deletes files")
            return c
        c.tier = Tier.IRREVERSIBLE
        c.reasons.append(f"unknown command '{cmd}' (fail closed)")
        return c

    def _more_than_reading(self, why: str, rest: list[str], cwd: str, c: _Class) -> _Class:
        self._scan_paths([re.sub(r"^-\w*o(?=[/~.])", "", x) for x in rest], cwd, c)       # "-o/etc/x" names a file as well
        c.tier = Tier.IRREVERSIBLE
        c.sinks.add("shell_exec")
        c.reasons.append(why)
        return c

    def _classify_local_mutation(self, cmd: str, rest: list[str], cwd: str, c: _Class, interactive: bool = False) -> _Class:
        c.tier = Tier.REVERSIBLE
        if cmd == "open":
            named: list[tuple[str, str]] = []                          # -a App, -b id, also bundled: -na App, -gaApp
            for i, x in enumerate(rest):
                if m := re.fullmatch(r"-[efgjntFWR]*([ab])(.*)", x):
                    named.append((m[1], m[2] or (rest[i + 1] if i + 1 < len(rest) else "")))
            if hit := next((v for v in [v for _, v in named] + [x for x in rest if x.endswith(".app")] if self.is_denied_app(v)), None):
                c.deny = f"app '{hit}' is in denied_apps"
                return c
            schemes = [m[1].lower() for x in rest if (m := re.match(r"([A-Za-z][A-Za-z0-9+.\-]+):", x))]
            secrets = tuple(d.replace(" ", "") for d in self.denied_apps) + ("onepassword", "otpauth")
            if bad := next((x for x in schemes if x in ("javascript", "data", "file", "vbscript") or x.startswith(secrets)), None):
                c.deny = f"scheme '{bad}' not allowed"
                return c
            if any(flag == "b" for flag, _ in named) and not interactive:
                c.deny = "opening by bundle id is not in allowed_apps"
                return c
            if schemes:
                c.tier = Tier.IRREVERSIBLE
                c.sinks.add("cdp_navigate_external")
                c.reasons.append("open with a URL leaves the machine")
                return c
            for flag, app in named:
                if flag == "a" and (reason := self._app_refusal(app, interactive)):
                    c.deny = reason
                    return c
            if not named:
                self._scan_paths([x for x in rest if x not in ("-g", "-j", "-n")], cwd, c)
            c.paths = []  # opening something never rewrites it: nothing to snapshot
            return c
        if cmd == "sed":
            if (call := sed_call(rest)) is None:
                return self._more_than_reading("sed script or option that may write a file or run a program", [], cwd, c)
            in_place, rest = call
            if not in_place:
                c.tier = Tier.READ
                self._scan_paths(rest, cwd, c)
                return c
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

    def _classify_git(self, rest: list[str], cwd: str, c: _Class) -> _Class:
        sub = next((x for x in rest if not x.startswith("-")), "")
        if sub in GIT_NETWORK:
            c.tier = Tier.IRREVERSIBLE
            c.sinks.add("network_request")
            c.reasons.append(f"git {sub} talks to a remote")
        elif why := not_just_reading("git", rest):
            return self._more_than_reading(why, rest, cwd, c)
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

    def _classify_jxa(self, a: Action, interactive: bool = False) -> _Class:
        c = _Class()
        written = a.args.get("script", "") or ""
        src = unescape_js(written)
        if not src:
            c.deny = "empty script"
            return c
        hit = self.mentions_denied(src)
        if hit:
            c.deny = f"script references denied path {hit}"
            return c
        apps = [g1 or g2 for g1, g2 in self._JXA_APP.findall(src)]
        for ap in apps + ([a.app] if a.app else []):
            if ap and ap != "System Events" and (reason := self._app_refusal(ap, interactive)):
                c.deny = reason
                return c
        if hit := self._denied_app_in(src):                          # processes['1Password'], byName(...), a bundle id
            c.deny = f"app '{hit}' is in denied_apps"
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
        if not a.trusted and not harmless_script(written):       # aliases.yaml constants are trusted; the model's are not
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append("script does more than open, read a name, play or set the volume")
            return c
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
    def _classify_ax(self, a: Action, interactive: bool = False) -> _Class:
        c = _Class()
        if a.app and (reason := self._app_refusal(a.app, interactive)):
            c.deny = reason
            return c
        op = a.op
        label = str(a.args.get("label", ""))
        if op in ("access", "observe"):
            c.taint_source = op == "access"
            return c
        if op == "press":
            c.tier = Tier.IRREVERSIBLE if DANGEROUS_LABEL.search(label) else Tier.REVERSIBLE
            title = str(a.args.get("window_title", "") or "")
            if c.tier == Tier.IRREVERSIBLE:
                c.reasons.append(f"button '{label}' looks irreversible")
            elif not label.strip() and FINANCE_CONTEXT.search(title):
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"unlabelled button inside a payment/checkout window ('{title[:60]}')")
            return c
        if op == "set_state":
            c.tier = Tier.REVERSIBLE
            c.sinks.add("send_message")
            self._judge_entry(str(a.args.get("value", "")), (a.app or "").lower(), c)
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
    def _classify_app(self, a: Action, interactive: bool = False) -> _Class:
        """Bringing an installed app to the front grants no control over it: clicks, typing and scripts are judged on their own."""
        c = _Class(tier=Tier.REVERSIBLE)
        if a.op == "open":
            name = str(a.args.get("name", ""))
            if not re.fullmatch(r"[^/\\\x00-\x1f]{1,80}", name):
                c.deny = "invalid app name"
            elif self.is_denied_app(name):
                c.deny = f"app '{name}' is in denied_apps"
            return c
        if a.op == "media":
            return c
        if a.op == "close_tab":                # cmd+shift+T brings it back
            if not self.browsers(interactive):
                c.deny = "no browser may be controlled here"
            return c
        if a.op in ("list_tabs", "read_page", "switch_tab", "browser_nav"):
            allowed = self.browsers(interactive)
            front = str(a.app or "")
            if not allowed and a.op != "read_page":
                c.deny = "no browser may be controlled here"
            elif front and (reason := self._app_refusal(front, interactive)) and (front in BROWSERS or a.op == "read_page"):
                c.deny = reason                # a password store's window, or a browser this mode does not allow, is never read
            elif a.op == "browser_nav" and front not in allowed:
                c.deny = "no browser is in front"
            if a.op in ("list_tabs", "read_page"):
                c.tier, c.taint_source = Tier.READ, True     # tab titles and page text are web content, whoever is watching
            return c
        if a.op == "open_url":
            url = str(a.args.get("url", ""))
            p = urlparse(url)
            if a.trusted and p.scheme == "https" and p.hostname and p.path in ("", "/") and not (p.query or p.fragment or p.username):
                return c                       # a bare site the user said out loud, or one from the sites table: carries no data
            c = self._classify_cdp(Action(kind="cdp", op="navigate", args={"url": url}, trusted=a.trusted))
            if interactive and not c.deny:     # it opens in the user's own browser, in front of them: no domain list
                c.tier, c.reasons = Tier.REVERSIBLE, []
            return c
        c.deny = f"unknown app op '{a.op}'"
        return c

    # -- native input (visual tier) ---------------------------------------------------------------
    def _judge_entry(self, text: str, app: str, c: _Class) -> None:
        """Text about to be put into `app`: never a way to a denied path, and a risky line in a terminal is asked first."""
        if re.match(r"\s*javascript:.*[(=]", text, re.I | re.S):
            c.deny = "javascript typed at an address bar"
            return
        hit = self.points_at_denied(text)
        if not hit and app in TERMINAL_APPS:
            hit = self.mentions_denied(text) or (m[1] if (m := _SECRET_FOLDER.search(text)) else None)
        if hit:
            c.deny = f"text leads to denied path {hit}"
        elif app in TERMINAL_APPS:
            why = next((w for line in text.splitlines() if (w := risky_shell_line(line))), None)
            if why:
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"shell line {why}")

    def _classify_hid(self, a: Action, interactive: bool = False) -> _Class:
        """Clicks, drags, scrolls, typing, hotkeys. `app`, `target_label` and `window_title` are resolved by the host from the
        daemon's world snapshot; the model only supplies coordinates or text, so it cannot label a button as harmless."""
        c = _Class()
        if not self.cfg.flags.get("enable_hid_actuation", True):
            c.deny = "enable_hid_actuation is false in config/permissions.yaml"
            return c
        app = (a.app or "").lower()
        if app and self.is_denied_app(app):
            c.deny = f"app '{a.app}' is in denied_apps"
            return c
        if a.op == "scroll":
            return c  # moves a viewport and nothing else: harmless in any app
        if not app:
            c.deny = "no frontmost app resolved for native input (fail closed)"
            return c
        if reason := self._app_refusal(a.app or "", interactive):
            c.deny = reason
            return c
        label = str(a.args.get("target_label", "") or "")
        title = str(a.args.get("window_title", "") or "")
        op = a.op
        press = presses_focus(op, a.args)
        focused = str(a.args.get("focused_button", "") or "") if press else ""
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
            text = str(a.args.get("text", ""))
            if app in SEND_CAPABLE_APPS or (interactive and app not in self.apps):
                c.sinks.add("send_message")
            self._judge_entry(text, app, c)
            if press:
                self._judge_enter(title, focused or label, c)
        elif op == "hotkey":
            keys = norm_hotkey(str(a.args.get("keys", "")))
            if keys in DANGEROUS_HOTKEYS:
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append(f"hotkey {a.args.get('keys')} quits apps or empties the trash")
            if press == "enter":
                if app in SEND_CAPABLE_APPS or (interactive and app not in self.apps):
                    c.sinks.add("send_message")
                self._judge_enter(title, focused, c)
            elif press == "space":
                self._judge_enter("", focused, c)
            if app in TERMINAL_APPS and {"cmd", "v"} <= keys:
                c.tier = Tier.IRREVERSIBLE
                c.reasons.append("pastes text nobody can see into a terminal")
        else:
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"unknown hid op '{op}' (fail closed)")
        return c

    @staticmethod
    def _judge_enter(title: str, button: str, c: _Class) -> None:
        """Return (or space on a button) presses something: a payment form, or the button that has the focus."""
        if FINANCE_CONTEXT.search(title):
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append("Enter inside a payment/checkout window")
        if DANGEROUS_LABEL.search(button):
            c.tier = Tier.IRREVERSIBLE
            c.reasons.append(f"key press on '{button}'")

    def focus_matters(self, a: Action, ctx: TaskContext) -> bool:
        """Whether the host has to find out which button has the keyboard focus before `a`, typing or a hotkey, is judged. `a` is
        complete but for that name. No only if the name can change neither the answer nor what the user is shown: a key we know
        that presses no button, in a turn the user is watching with nothing untrusted in it, which then runs without a question."""
        if a.kind != "hid" or a.op not in ("type", "hotkey") or presses_focus(a.op, a.args):
            return True
        if a.op == "hotkey" and not norm_hotkey(str(a.args.get("keys", ""))) & PLAIN_KEYS:
            return True
        if not (self.interactive_mode and ctx.interactive) or ctx.context_tainted:
            return True
        return self.evaluate(a, ctx).verdict != Verdict.ALLOW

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
    def classify(self, a: Action, interactive: bool = False) -> _Class:
        if app_aware := {"cli": self._classify_cli, "jxa": self._classify_jxa, "ax": self._classify_ax, "hid": self._classify_hid,
                         "app": self._classify_app}.get(a.kind):
            return app_aware(a, interactive)
        return {"cdp": self._classify_cdp, "builtin": self._classify_builtin, "lsp": self._classify_lsp,
                }.get(a.kind, lambda _a: _Class(deny=f"unknown driver kind '{a.kind}'"))(a)

    def evaluate(self, a: Action, ctx: TaskContext) -> Decision:
        interactive = self.interactive_mode and ctx.interactive
        c = self.classify(a, interactive)
        if a.kind == "app" and a.op == "open_url" and not c.deny:
            said = judge(str(a.args.get("url", "")), ctx.utterance, self.sites, self.domains)
            if said == Said.SPOKEN:                 # the user's own words: nothing from the screen can be in it
                return Decision(Verdict.ALLOW, max(1, int(a.declared_tier or 0)), ["the user named this site"])
            if said == Said.ASK and not a.trusted and not interactive:
                return Decision(Verdict.CONFIRM, 2, ["not a site you named, or more than its name"], diff=self.describe(a, c))
        snap_paths = list(c.snapshot_paths or c.paths) if c.tier == Tier.REVERSIBLE else []
        approved_snapshot = list(c.snapshot_paths) if interactive else []   # a confirmed delete stays undoable
        if c.deny:
            return Decision(Verdict.DENY, int(Tier.IRREVERSIBLE), [c.deny], diff=self.describe(a, c))

        tier = max(int(c.tier), int(a.declared_tier or 0))  # a hint can raise, never lower
        reasons = list(c.reasons)
        # A button nobody can name, pressed for a sentence like "delete the account": the user's own words say what it does.
        pressed = str(a.args.get("target_label" if a.kind == "hid" else "label") or "").strip()
        if (a.kind == "hid" and a.op in ("click", "drag") or a.kind == "ax" and a.op == "press") and not pressed \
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
                            snapshot_paths=approved_snapshot, taint_source=c.taint_source, diff=self.describe(a, c, tainted))
        if tier == Tier.REVERSIBLE:
            return Decision(Verdict.SNAPSHOT if snap_paths else Verdict.ALLOW, 1, reasons, snapshot_paths=snap_paths,
                            sinks=hot, tainted=tainted, taint_source=c.taint_source)
        return Decision(Verdict.ALLOW, 0, reasons, sinks=hot, tainted=tainted, taint_source=c.taint_source)

    def after_run(self, a: Action, d: Decision, output: Any, ctx: TaskContext) -> None:
        """Propagate taint from whatever this step read."""
        if d.taint_source:
            src = {"cdp": "web_page", "app": "web_page", "jxa": "email", "cli": "file_from_download", "ax": "ocr",
                   "builtin": "ocr"}.get(a.kind, "unknown")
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
