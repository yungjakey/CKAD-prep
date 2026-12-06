"""Terminal rendering. Every function here is print-only."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ckad.mock import AREAS, PASS_MARK, area_of

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

    from ckad.checks import CheckResult
    from ckad.exercises import Exercise
    from ckad.mock import Result, Task
    from ckad.validate import Finding

_NO_COLOR = bool(os.environ.get("NO_COLOR")) or not sys.stdout.isatty()


def _c(code: str) -> str:
    return "" if _NO_COLOR else code


R = _c("\033[0m")
B = _c("\033[1m")
D = _c("\033[2m")
RED = _c("\033[1;31m")
GRN = _c("\033[1;32m")
YEL = _c("\033[1;33m")
CYN = _c("\033[1;36m")
WHT = _c("\033[1;37m")

PASS = f"{GRN}PASS{R}"
FAIL = f"{RED}FAIL{R}"


def fmt_time(s: float) -> str:
    m, sec = divmod(int(s), 60)
    return f"{m:02d}:{sec:02d}"


def fmt_path(path: Path) -> str:
    try:
        rel = path.relative_to(Path.home())
    except ValueError:
        return str(path)
    return "~" if rel == Path(".") else f"~/{rel}"


def rule(title: str = "", width: int = 64) -> None:
    if title:
        print(f"\n{B}{CYN}{'=' * width}{R}")
        print(f"{B}{CYN}  {title}{R}")
        print(f"{B}{CYN}{'=' * width}{R}")
    else:
        print(f"{CYN}{'-' * width}{R}")


def quick_reference(docs: Sequence[str]) -> list[str]:
    """The exam's Quick Reference box, as plain lines."""
    return ["Quick Reference:", *(f"  {u}" for u in docs)] if docs else []


def exercise_header(
    ex: Exercise, index: int, total: int, ns: str, workdir: Path | None = None, show_task: bool = True,
) -> None:
    name, weight = AREAS[area_of(ex)]
    rule(f"Exercise {index}/{total}   {D}{name} ({weight}%){R}")
    if show_task:
        print(f"\n{B}{WHT}{ex.task}{R}\n")
    print(f"{D}  namespace: {ns}{R}")
    if workdir:
        print(f"{D}  files for this exercise are in: {fmt_path(workdir)}{R}")
    if show_task:
        for line in quick_reference(ex.docs):
            print(f"{D}  {line}{R}")


def hints(items: list[str]) -> None:
    for h in items:
        print(f"  {D}hint: {h}{R}")


def solution(ex: Exercise) -> None:
    print(f"\n{B}{GRN}--- solution ---{R}")
    for cmd in ex.solution:
        print(f"  {GRN}{cmd}{R}")
    print(f"{GRN}---{R}\n")


def check_results(passed: bool, results: Iterable[CheckResult]) -> None:
    print(f"\n  {PASS if passed else FAIL}")
    for r in results:
        if r.ok and r.status == "pass":
            print(f"    {GRN}ok{R}   {D}{r.check.cmd}{R}")
        elif r.status == "manual":
            print(f"    {YEL}man{R}  {D}{r.check.cmd}{R}")
        elif r.status == "dry-run":
            print(f"    {D}dry  {r.check.cmd}{R}")
        else:
            print(f"    {RED}bad{R}  {r.check.cmd}")
            print(f"         {D}expected {', '.join(r.check.assertions) or 'success'}{R}")
            print(f"         {RED}{r.reason}{R}")
            if r.output:
                print(f"         {D}{r.output.splitlines()[0][:100] if r.output.splitlines() else ''}{R}")


def summary(session: dict[str, Any], score: Mapping[str, int | float]) -> None:
    rule(f"Session {session['id']}   {score['passed']}/{score['total']} passed   {fmt_time(score['elapsed'])}")
    for e in session["exercises"]:
        mark = {"passed": f"{GRN}+{R}", "failed": f"{RED}-{R}"}.get(e["result"], f"{D}.{R}")
        extras = []
        if e.get("attempts", 0) > 1:
            extras.append(f"{e['attempts']} attempts")
        if e.get("hints_used"):
            extras.append(f"{e['hints_used']} hints")
        if e.get("solution_shown"):
            extras.append("solution shown")
        tail = f"  {D}({', '.join(extras)}){R}" if extras else ""
        print(f"  {mark} {e['id']:34s} {fmt_time(e.get('elapsed', 0)):>6s}{tail}")
    print(f"\n  {B}pass rate {score['pass_rate'] * 100:.0f}%{R}   "
          f"{D}{score['pending']} pending{R}\n")


def session_table(sessions: list[dict[str, Any]]) -> None:
    from ckad.session import progress
    from ckad.session import score as score_of
    if not sessions:
        print(f"{D}No sessions.{R}")
        return
    headers = ("ID", "MODE", "DOMAIN", "PROGRESS", "SCORE", "STATUS")
    rows = []
    for s in sessions:
        done, total = progress(s)
        sc = score_of(s)
        rows.append((s["id"], s.get("mode") or "-", s.get("domain") or "all",
                     f"{done}/{total}", f"{sc['passed']}/{total}", s["status"]))
    widths = [max(len(h), *(len(r[i]) for r in rows)) for i, h in enumerate(headers)]
    header = " ".join(h.ljust(w) for h, w in zip(headers, widths, strict=True))
    print(f"\n{B}{header}{R}")
    print("-" * len(header))
    for r in rows:
        print(" ".join(c.ljust(w) for c, w in zip(r, widths, strict=True)).rstrip())
    print()


def lint_findings(findings: Sequence[Finding]) -> None:
    if not findings:
        print(f"{GRN}No lint findings.{R}")
        return
    errors = [f for f in findings if f.level == "error"]
    warns = [f for f in findings if f.level == "warn"]
    for f in errors:
        print(f"  {RED}{f.rule}{R} {f.exercise}: {f.message}")
    for f in warns:
        print(f"  {YEL}{f.rule}{R} {f.exercise}: {f.message}")
    print(f"\n  {B}{len(errors)} error(s), {len(warns)} warning(s){R}\n")


def validation_summary(summary_: dict[str, Any]) -> None:
    rule("Corpus validation")
    counts = [("sound", GRN), ("broken", RED), ("vacuous", YEL), ("manual", CYN),
              ("unscoreable", D), ("unsound", RED), ("errored", RED)]
    for key, colour in counts:
        n = summary_.get(key, 0)
        if n:
            print(f"  {colour}{key:9s}{R} {n}")
    print(f"  {D}{'total':9s} {summary_['total']}{R}\n")
    for r in summary_["results"]:
        if r["status"] == "sound":
            continue
        colour = {"vacuous": YEL, "manual": CYN}.get(r["status"], RED)
        print(f"  {colour}{r['status']:8s}{R} {r['exercise']}"
              f"{D + '  ' + r['manual_reason'] if r.get('manual_reason') else ''}{R}")
        if r["error"]:
            print(f"      {D}{r['error'][:120]}{R}")
        for c in r["failed_checks"][:3]:
            print(f"      {D}{c['cmd'][:80]}{R}")
            print(f"      {D}-> {c['reason']}{R}")
    print()


# -- mock exam --

def mock_intro(
    tasks: Sequence[Task], duration: float, kubeconfig: Path, pinned: bool = False, in_terminal: bool = False,
) -> None:
    rule(f"CKAD mock exam   {len(tasks)} tasks   {fmt_time(duration)}")
    print(f"\n  {B}Pass mark {PASS_MARK:.0f}%{R}. Tasks are weighted by exam domain, so they")
    print("  are not worth the same. You are not told whether a task passed")
    print("  until the exam ends.\n")
    if in_terminal:
        print("  Each task opens a terminal: bash, k=kubectl, completion. Tasks can be")
        print("  answered in any order; every task you opened is graded when the exam ends.")
        print(f"  {D}commands: task  tasks  submit  flag  skip  goto N  quit{R}")
        if not pinned:
            print(f"  {D}the kubeconfig is not pointed at the task's namespace: use -n{R}")
        print()
        return
    print(f"  {B}In your shell:{R} export KUBECONFIG={fmt_path(kubeconfig)}")
    if pinned:
        print(f"  {D}re-pointed at each task's namespace as you go{R}\n")
    else:
        print(f"  {D}as in the exam, it is not pointed at the task's namespace:")
        print(f"  each task names one, use -n or set it yourself{R}\n")
    print(f"  {D}enter=submit and move on   n=skip   q=end the exam{R}")
    print(f"  {D}no hints, no solutions until the end{R}\n")


def mock_task_text(task: Task, index: int, total: int, ns: str, workdir: Path | None = None) -> str:
    """The task as the terminal shows it (plain text, no colour)."""
    lines = [f"Task {index}/{total}  {AREAS[task.area][0]}  worth {task.weight:.1f}%", "",
             task.exercise.task, "", f"namespace: {ns}"]
    if workdir:
        lines.append(f"files:     {fmt_path(workdir)}")
    ref = quick_reference(task.exercise.docs)
    return "\n".join([*lines, *([""] + ref if ref else [])])


def mock_task(task: Task, index: int, total: int, ns: str, left: float, workdir: Path | None = None) -> None:
    rule(f"Task {index}/{total}   {D}{AREAS[task.area][0]} · worth {task.weight:.1f}%{R}")
    print(f"\n{B}{WHT}{task.exercise.task}{R}\n")
    print(f"  {B}namespace: {ns}{R}")
    if workdir:
        print(f"{D}  files:     {fmt_path(workdir)}{R}")
    for line in quick_reference(task.exercise.docs):
        print(f"{D}  {line}{R}")
    warn = RED if left < 600 else (YEL if left < 1800 else D)
    print(f"{warn}  time left: {fmt_time(left)}{R}")


def mock_result(result: Result) -> None:
    verdict = f"{GRN}PASS{R}" if result.passed else f"{RED}FAIL{R}"
    rule(f"Result   {result.score:.1f}%   pass mark {PASS_MARK:.0f}%")
    print(f"\n  {B}{verdict}{R}   {result.score:.1f}%   "
          f"{result.attempted}/{len(result.tasks)} attempted   {fmt_time(result.elapsed)}")
    if result.strict_score != result.score:
        print(f"  {D}{result.strict_score:.1f}% if tasks were all-or-nothing; "
              f"the exam marks per requirement{R}")
    if result.ran_out_of_time:
        print(f"  {RED}time expired{R}")

    rows = sorted(result.by_domain().items(), key=lambda kv: -kv[1]["available"])
    dw = max(len("domain"), *(len(domain) for domain, _ in rows))
    print(f"\n  {B}{'domain':{dw}s} {'earned':>8s} {'of':>6s} {'tasks':>6s}{R}")
    for domain, row in rows:
        colour = GRN if row["earned"] == row["available"] else (RED if row["earned"] == 0 else YEL)
        print(f"  {domain:{dw}s} {colour}{row['earned']:7.1f}%{R} "
              f"{row['available']:5.1f}% {row['tasks']:6d}")

    print(f"\n  {B}tasks{R}")
    for i, t in enumerate(result.tasks, 1):
        mark = f"{D}.{R}" if t.passed is None else (f"{GRN}+{R}" if t.passed else f"{RED}-{R}")
        if t.passed is False and t.credit > 0:
            mark = f"{YEL}~{R}"          # partly right
        print(f"  {mark} {i:2d}. {t.exercise.id:28s} "
              f"{t.earned:5.1f}/{t.weight:<5.1f}%  {fmt_time(t.elapsed):>6s}")
    print()


def mock_review(result: Result) -> None:
    failed = [t for t in result.tasks if not t.passed]
    if not failed:
        print(f"  {GRN}Everything passed.{R}\n")
        return
    rule("Review")
    for t in failed:
        print(f"\n{B}{WHT}{t.exercise.id}{R}  {D}{t.weight:.1f}%{R}")
        print(f"  {t.exercise.task}\n")
        for c in t.checks:
            if c.get("status") == "fail":
                print(f"    {RED}{c['cmd']}{R}")
                print(f"      {D}expected {', '.join(c['expect'])}{R}")
                print(f"      {D}{c['reason']}{R}")
        if t.exercise.solution:
            print(f"  {GRN}solution:{R}")
            for cmd in t.exercise.solution:
                for line in str(cmd).splitlines():
                    print(f"    {GRN}{line}{R}")
    print()
