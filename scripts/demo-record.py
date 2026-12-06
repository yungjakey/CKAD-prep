"""Record a scripted terminal session through a pty as an asciinema v2 cast.

usage: python3 -I scripts/demo-record.py <out.cast> <cwd>
The steps below type into an interactive bash like a person would.
"""
import json
import os
import pty
import re
import select
import struct
import sys
import time

COLS, ROWS = 104, 30
ANSI = re.compile(rb"\x1b\[[0-9;?]*[A-Za-z]")
PROMPT = r"\] \S+ \$ $"          # the ckad terminal prompt
OUTER = r"^\$ $"                 # the plain shell the demo starts in

STEPS = [
    ("wait", OUTER, 10),
    ("type", "uv run ckad run --ids pod_design-29\n"),
    ("wait", PROMPT, 120),
    ("pause", 1.2),
    ("type", "k get deploy\n"), ("wait", PROMPT, 30), ("pause", 0.8),
    ("type", "check\n"), ("wait", PROMPT, 90), ("pause", 1.5),
    ("type", "k scale deploy nginx --replicas=5\n"), ("wait", PROMPT, 30), ("pause", 0.6),
    ("type", "check\n"), ("wait", PROMPT, 90), ("pause", 1.2),
    ("type", "submit\n"), ("wait", r"pass rate", 120), ("wait", OUTER, 30), ("pause", 1.5),
    ("type", "uv run ckad mock -n 3 --duration 30 --seed 11 --no-review\n"),
    ("wait", r"press enter to start", 60), ("pause", 1.5), ("type", "\n"),
    ("wait", PROMPT, 180), ("pause", 1.5),
    ("type", "tasks\n"), ("wait", PROMPT, 10), ("pause", 1.5),
    ("type", "flag\n"), ("wait", PROMPT, 180), ("pause", 1.2),
    ("type", "goto 1\n"), ("wait", PROMPT, 60), ("pause", 1.0),
    ("type", "quit\n"), ("wait", r"session mock-", 400), ("pause", 0.5),
]


def main(out_path: str, cwd: str) -> None:
    env = dict(os.environ, PS1="$ ", TERM="xterm-256color", COLUMNS=str(COLS), LINES=str(ROWS),
               BASH_SILENCE_DEPRECATION_WARNING="1")
    env.pop("KUBECONFIG", None)
    pid, fd = pty.fork()
    if pid == 0:
        import fcntl
        import termios
        fcntl.ioctl(0, termios.TIOCSWINSZ, struct.pack("HHHH", ROWS, COLS, 0, 0))
        os.chdir(cwd)
        os.execvpe("bash", ["bash", "--norc", "--noprofile", "-i"], env)

    t0 = time.time()
    events = []
    seen = ""                        # output since the last match, ANSI stripped, for waits

    def pump(seconds: float) -> None:
        nonlocal seen
        end = time.time() + seconds
        while True:
            left = end - time.time()
            if left <= 0:
                return
            r, _, _ = select.select([fd], [], [], min(left, 0.05))
            if r:
                try:
                    data = os.read(fd, 65536)
                except OSError:
                    return
                if not data:
                    return
                events.append([round(time.time() - t0, 4), "o", data.decode("utf-8", "replace")])
                seen += ANSI.sub(b"", data).replace(b"\r", b"").decode("utf-8", "replace")

    def wait_for(pattern: str, timeout: float) -> None:
        nonlocal seen
        rx = re.compile(pattern, re.M)
        end = time.time() + timeout
        while time.time() < end:
            pump(0.1)
            m = rx.search(seen)
            if m:
                seen = seen[m.end():]      # what came after the match belongs to the next wait
                return
        raise SystemExit(f"timed out waiting for {pattern!r}; tail: {seen[-300:]!r}")

    for step in STEPS:
        kind = step[0]
        if kind == "wait":
            print(f"{time.time() - t0:6.1f}s wait {step[1]!r}", flush=True)
            wait_for(step[1], step[2])
        elif kind == "pause":
            pump(step[1])
        elif kind == "type":
            for ch in step[1]:
                os.write(fd, ch.encode())
                pump(0.045 if ch != "\n" else 0.25)
    os.kill(pid, 9)                  # end on the scoreboard, not on an "exit"

    with open(out_path, "w") as f:
        f.write(json.dumps({"version": 2, "width": COLS, "height": ROWS,
                            "title": "ckad simulator"}) + "\n")
        for e in events:
            f.write(json.dumps(e) + "\n")
    print(f"{len(events)} events, {events[-1][0]:.0f}s")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
