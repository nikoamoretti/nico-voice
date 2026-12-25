"""Commands that only read, until an option makes them write a file or run a program: those are asked about, like any other."""
import os

import pytest

from voice_os.safety.policy_gate import Action, Verdict, risky_shell_line

WS = os.path.join(os.path.expanduser("~"), ".voice-os", "workspace")


def cli(gate, ctx, *cmd):
    return gate.evaluate(Action(kind="cli", cmd=list(cmd), cwd=WS), ctx)


ASKED = [
    ["sort", "a", "-o", "b"], ["sort", "-ob", "a"], ["sort", "-ruob", "a"], ["sort", "--output=b", "a"], ["sort", "--outp", "b", "a"],
    ["sort", "--compress-program=./x", "a"], ["uniq", "a", "b"], ["uniq", "-c", "a", "b"], ["uniq", "-f", "1", "a", "b"],
    ["tree", "-o", "b"], ["tree", "-ao", "b"], ["tree", "-R", "-L", "1"], ["find", ".", "-fprintf", "b", "%p"], ["find", ".", "-fprint0", "b"],
    ["rg", "--pre", "./x", "a"], ["rg", "--hostname-bin=./x", "a"],
    ["git", "log", "--output=b"], ["git", "diff", "--output", "b"], ["git", "show", "--outpu=b"],
    ["git", "grep", "-O./x", "a"], ["git", "grep", "-nO./x", "a"], ["git", "grep", "--open-files-in-pager=./x", "a"], ["git", "grep", "--open", "a"],
    ["git", "--exec-path=.", "status"], ["git", "--git-dir=./x", "status"], ["git", "reflog", "expire", "--all"],
    ["git", "rebase", "--exec", "./x", "main"], ["git", "rebase", "--exe=./x", "main"], ["git", "rebase", "-x", "./x", "main"], ["git", "rebase", "-ix./x", "main"],
    ["git", "config", "diff.external", "./x"],
]


@pytest.mark.parametrize("cmd", ASKED, ids=" ".join)
def test_an_option_that_writes_or_runs_is_asked(gate, ctx, cmd):
    d = cli(gate, ctx, *cmd)
    assert d.verdict == Verdict.CONFIRM and d.tier == 2, d


@pytest.mark.parametrize("cmd", [c for c in ASKED if c[0] != "uniq" or len(c) < 5], ids=" ".join)
def test_the_same_line_typed_into_a_terminal_is_asked(cmd):
    assert risky_shell_line(" ".join(cmd))


@pytest.mark.parametrize("line", ['sort -"o" b a', "sort --out\\put=b a", "sort $X a", "sort {-o,b} a", "GIT_EXTERNAL_DIFF=./x git diff",
                                  "echo a | sort -ob", "PAGER=./x git log"])
def test_an_option_the_shell_would_put_together_is_asked(line):
    assert risky_shell_line(line)


@pytest.mark.parametrize("cmd", [
    ["sort", "a"], ["sort", "-rn", "-k2,2", "-t:", "a"], ["sort", "-to", "a"], ["sort", "--check", "a"], ["uniq", "-c", "a"], ["uniq", "-f", "1", "a"],
    ["tree", "-L", "2"], ["tree", "--noreport"], ["find", ".", "-name", "*.py"], ["rg", "-n", "a"],
    ["git", "log", "--oneline", "--only-matching"], ["git", "grep", "-n", "-e", "Open", "--or", "-e", "O"], ["git", "grep", "-eO"],
    ["git", "--no-pager", "log"], ["git", "reflog"], ["git", "diff", "--output-indicator-new=>"],
], ids=" ".join)
def test_plain_reading_still_runs_unasked(gate, ctx, cmd):
    d = cli(gate, ctx, *cmd)
    assert d.verdict == Verdict.ALLOW and d.tier == 0, d


@pytest.mark.parametrize("line", ["sort -rn a", "git log --oneline", 'git commit -m "say hello"', "uniq -c a", 'git log --format="%h %s"', "rg -n todo ."])
def test_plain_reading_typed_into_a_terminal_is_not_asked(line):
    assert risky_shell_line(line) is None


@pytest.mark.parametrize("path", ["/etc/hosts", "~/.ssh/config"])
@pytest.mark.parametrize("glued", ["-o{}", "--output={}"])
def test_writing_to_a_denied_path_is_refused_not_asked(gate, ctx, path, glued):
    assert cli(gate, ctx, "sort", "a", glued.format(path)).verdict == Verdict.DENY


SED_ASKED = [
    ["-n", "w b", "a"], ["-e", "p", "-e", "w b", "a"], ["-ne", "1w b", "a"], ["s/a/b/w c", "a"], ["s/a/b/;w c", "a"], ["s/a/b/e", "a"], ["1e ./x", "a"],
    ["--expression=w b", "a"], ["-ew b", "a"], ["-f", "x.sed", "a"], ["-Ei", "", "s/a/b/", "a"], ["--in-place", "s/a/b/", "a"], ["/x/{w b", "a"], ["p\nw b", "a"],
    # one sed ends the pattern at the slash inside the brackets, the other does not, and then "w" is a command
    ["s/[/]/g;s/w b/x/g", "a"], ["s/[[:alpha:]/]/g;s/w b/x/g", "a"], ["-i", "", "s/a/b/w c", "a"],
]


@pytest.mark.parametrize("rest", SED_ASKED, ids=" ".join)
def test_a_sed_script_that_can_write_or_run_is_asked(gate, ctx, rest):
    assert cli(gate, ctx, "sed", *rest).verdict == Verdict.CONFIRM


@pytest.mark.parametrize("rest", [
    ["-n", "1,5p", "a"], ["s/a/b/g", "a"], ["-E", "s|a/(b)|\\1|gI", "a"], ["-n", "/start/,/end/p", "a"], ["-e", "s/w/x/", "-e", "$d", "a"], ["5q", "a"],
    ["/^#/d;s/[a-z]*$//", "a"], ["s/[[:space:]]*$//", "a"], ["-n", "$=", "a"], ["y/abc/xyz/", "a"],
], ids=" ".join)
def test_a_sed_that_only_prints_runs_unasked(gate, ctx, rest):
    d = cli(gate, ctx, "sed", *rest)
    assert d.verdict == Verdict.ALLOW and d.tier == 0, d


def test_every_file_a_sed_reads_is_checked(gate, ctx):
    for rest in (["-ep", "/usr/share/dict/words"], ["-n", "p", "/usr/share/dict/words"], ["-e", "p", "/usr/share/dict/words"]):
        assert cli(gate, ctx, "sed", *rest).verdict == Verdict.DENY


def test_a_plain_sed_in_place_is_still_undoable(gate, ctx, workspace):
    f = os.path.join(workspace, "a.txt")
    open(f, "w").close()
    for rest in (["-i", "", "s/a/b/", f], ["-i.bak", "s/a/b/", f]):
        d = cli(gate, ctx, "sed", *rest)
        assert d.verdict == Verdict.SNAPSHOT and d.snapshot_paths == [os.path.realpath(f)], d
