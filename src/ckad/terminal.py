"""An exam-style terminal: one shell per task, steered by a few shell functions.

The CKAD is sat in a terminal, not behind a prompt. Each task opens a clean
bash in the task's working directory, with `k` aliased to kubectl and its
completion, as on the exam hosts. Shell functions (`submit`, `skip`, ...) write
the candidate's next move to a control file and leave the shell; ckad reads it,
does the bookkeeping, and opens the next shell.
"""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from ckad import cluster

# the shell functions each mode offers, in the order the banner lists them
COMMANDS = {
    "practice": ("task", "check", "submit", "hint", "solution", "skip", "quit"),
    "mock": ("task", "tasks", "submit", "flag", "skip", "goto", "quit"),
}

HELP = {
    "task": "show the task again",
    "tasks": "list every task and its state",
    "check": "run the checks now, keep working",
    "submit": "done, move on",
    "hint": "next hint",
    "solution": "show the solution (marks it assisted)",
    "skip": "give up on this task",
    "flag": "move on, come back later",
    "goto": "goto N: jump to task N",
    "quit": "end the session",
}

_RC = r"""
# ckad exam terminal. Your ~/.bashrc is left out on purpose: exam hosts are plain.
alias k=kubectl
if [ "${BASH_VERSINFO[0]:-0}" -ge 4 ] && command -v kubectl >/dev/null 2>&1; then
  source <(kubectl completion bash) 2>/dev/null && complete -o default -F __start_kubectl k
fi
export HISTFILE="$CKAD_DIR/history" HISTSIZE=5000
shopt -s histappend 2>/dev/null
# exec, not exit: an interactive bash prints "exit" when it leaves through the builtin
_ckad() { printf '%s\n' "$*" > "$CKAD_CTL"; history -a 2>/dev/null; exec true; }
task() { cat "$CKAD_DIR/task.txt"; }
tasks() { cat "$CKAD_DIR/tasks.txt" 2>/dev/null || echo "one task in this session"; }
_ckad_prompt() {
  history -a 2>/dev/null
  local left=""
  if [ -n "$CKAD_DEADLINE" ]; then
    local s=$(( CKAD_DEADLINE - $(date +%s) ))
    if [ "$s" -le 0 ]; then echo "time is up"; _ckad timeout; fi
    left=" $(printf '%d:%02d:%02d' $((s / 3600)) $((s % 3600 / 60)) $((s % 60))) left"
  fi
  PS1="[$CKAD_LABEL${CKAD_LOCATION:+ @$CKAD_LOCATION}$left] \W \$ "
}
PROMPT_COMMAND=_ckad_prompt
if [ -n "$CKAD_HOST" ]; then
  CKAD_LOCATION=base
  ssh() {
    if [ "$CKAD_LOCATION" != base ]; then
      printf '%s\n' 'Return to base with exit before switching hosts.' >&2
      return 1
    fi
    if [ "$#" -ne 1 ] || [ "$1" != "$CKAD_HOST" ]; then
      printf 'Use ssh %s to enter the task host.\n' "$CKAD_HOST" >&2
      return 1
    fi
    CKAD_LOCATION=$CKAD_HOST
  }
  exit() {
    if [ "$CKAD_LOCATION" = base ]; then builtin exit "$@"; fi
    CKAD_LOCATION=base
  }
fi
"""


@dataclass(frozen=True)
class Move:
    """What the candidate asked for when they left the shell."""

    action: str          # one of COMMANDS[mode], "timeout", or "" (left without a command)
    arg: str = ""


def rcfile(mode: str) -> str:
    funcs = "".join(
        f"{name}() {{ _ckad {name} \"$@\"; }}\n"
        for name in COMMANDS[mode] if name not in ("task", "tasks")
    )
    banner = "  ".join(COMMANDS[mode])
    return _RC + funcs + f'echo; echo "commands: {banner}   (help: ckad-help)"\n' + (
        "ckad-help() {\n" + "".join(
            f"  echo '  {name:9s} {HELP[name]}'\n" for name in COMMANDS[mode]) + "}\n"
    ) + "echo; task\n"


def tasks_table(rows: list[tuple[int, str, str]], current: int) -> str:
    """`tasks` output: number, state, title; the current task is marked."""
    out = []
    for n, state, title in rows:
        mark = ">" if n == current else " "
        short = title if len(title) <= 70 else title[:67] + "..."
        out.append(f"{mark} {n:2d}  {state:9s} {short}")
    return "\n".join(out) + "\n"


def bash() -> str:
    return os.environ.get("CKAD_SHELL") or shutil.which("bash") or "/bin/bash"


def bash_major() -> int:
    """Major version of the terminal's bash; completion needs 4 or newer."""
    try:
        out = subprocess.run([bash(), "-c", "echo ${BASH_VERSINFO[0]}"], capture_output=True,
                             text=True, timeout=5, check=False).stdout.strip()
        return int(out or 0)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return 0


def spawn(
    workdir: Path,
    state_dir: Path,
    *,
    mode: str,
    label: str,
    task: str,
    kubeconfig: Path,
    tasks: str | None = None,
    deadline: float | None = None,
    stdin: IO[str] | int | None = None,
    host: str | None = None,
    alerts: list[int] | None = None,
) -> Move:
    """Open the terminal for one task and wait until the candidate leaves it.

    With a `deadline` (epoch seconds) the prompt counts down, and the shell is
    ended when the time is up even if a command is still running.
    """
    import time

    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "task.txt").write_text(task.rstrip() + "\n")
    if tasks is not None:
        (state_dir / "tasks.txt").write_text(tasks)
    ctl = state_dir / "ctl"
    ctl.unlink(missing_ok=True)
    rc = state_dir / "bashrc"
    rc.write_text(rcfile(mode))
    env = {
        **cluster.shell_env(kubeconfig, workdir),
        "CKAD_CTL": str(ctl),
        "CKAD_DIR": str(state_dir),
        "CKAD_LABEL": label,
        "CKAD_HOST": host or "",
        "CKAD_DEADLINE": str(int(deadline)) if deadline else "",
        "BASH_SILENCE_DEPRECATION_WARNING": "1",   # macOS /bin/bash nags about zsh
    }
    # Ctrl-C belongs to the shell. A no-op handler (not SIG_IGN, which the child
    # would inherit and could not undo) keeps it from ending ckad meanwhile.
    previous = signal.signal(signal.SIGINT, lambda *_: None)
    try:
        proc = subprocess.Popen(
            [bash(), "--noprofile", "--rcfile", str(rc), "-i"],
            cwd=workdir, env=env, stdin=stdin,
        )
        try:
            while alerts and deadline is not None:
                minutes = alerts[0]
                try:
                    proc.wait(timeout=max(0.0, deadline - time.time() - minutes * 60))
                except subprocess.TimeoutExpired:
                    alerts.pop(0)
                    print(f"\n{minutes} minutes remaining", file=sys.stderr, flush=True)
                else:
                    break
            timeout = None if deadline is None else max(0.0, deadline - time.time())
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
            return Move("timeout")
    finally:
        signal.signal(signal.SIGINT, previous)
    if not ctl.exists():
        return Move("")
    action, _, arg = ctl.read_text().strip().partition(" ")
    return Move(action, arg.strip())
