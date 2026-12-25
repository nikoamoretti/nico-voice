"""Does a Chromium or Electron app left unread answer with fewer controls? `python evals/world_sparse.py DAEMON`, about a minute,
screen unlocked. Put the app in front, start this, then keep typing or clicking in it without switching away or changing page:
Chromium only ever turns accessibility off after input events. A private daemon on a temp socket; it only reads, and prints only
counts, never a window title or a label."""
import sys
import time

from world_idle import Daemon


def count(d):
    s = d.call("world.get_snapshot", include_tree=True, fresh=True)
    return len(s["tree"]), s["frontmost"]


if __name__ == "__main__":
    d = Daemon(sys.argv[1])
    try:
        if not d.call("system.status")["ax_trusted"]:
            raise SystemExit("this daemon has no Accessibility permission: it would count nothing")
        time.sleep(3)                                       # the first walk turns accessibility on, and the app builds its tree
        count(d)
        time.sleep(1)
        before, app = count(d)
        if not app["chromium"]:
            raise SystemExit("the app in front is not Chromium or Electron: nothing to learn from it")
        print(f"{before} controls. Now type or click in that app for 45 s.", flush=True)
        time.sleep(45)                                      # no reads: what the daemon does now with nobody asking
        first, after = count(d)
        time.sleep(1)
        second, _ = count(d)
        if after["pid"] != app["pid"]:
            raise SystemExit("another app came to the front: run it again")
        print(f"before {before}, first read after 45 s unread {first}, one second later {second}")
        print("SPARSE: the tree was given up while unread" if first < 0.8 * before else "kept: the first read is as full as before")
    finally:
        d.stop()
