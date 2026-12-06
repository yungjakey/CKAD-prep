"""CKAD practice CLI.

Subcommands:
  run       interactive practice session
  agent     JSON protocol for programmatic drivers (see ckad.agent)
  validate  lint the exercise corpus, optionally replay it against a cluster
  doctor    check prerequisites and cluster health
  sessions / attach / kill / delete / list / results
"""

from __future__ import annotations

import argparse
import contextlib
import json
import signal
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from types import FrameType, TracebackType
from typing import Any

from ckad import agent as agent_mod
from ckad import checks as checks_mod
from ckad import cluster, mock, report, terminal
from ckad import session as sess
from ckad import validate as validate_mod
from ckad.exercises import (
    Action,
    Exercise,
    by_id,
    fzf_kill_picker,
    fzf_session_picker,
    get_domains,
    load_exercises,
    resolve_domain,
    select,
)
from ckad.harness import ExerciseRun, Harness

# -- input --

def read_action(actions: Iterator[str] | None, quiet: bool = False) -> Action:
    while True:
        if actions is not None:
            try:
                raw = next(actions)
            except StopIteration:
                return Action.QUIT
            if not quiet:
                print(f"  {report.D}> {raw}{report.R}")
        else:
            try:
                raw = input(f"  {report.D}> {report.R}")
            except EOFError:
                return Action.QUIT
        try:
            return Action.from_str(raw)
        except ValueError:
            print(f"  {report.D}unknown action {raw}: "
                  f"enter=verify h=hint s=solution n=skip q=quit{report.R}")


# -- interactive session --

def run_session(
    exercises: list[Exercise],
    sid: str,
    context: str,
    dry_run: bool = False,
    actions: Iterator[str] | None = None,
    keep: bool = False,
    use_terminal: bool = False,
) -> dict[str, Any]:
    total = len(exercises)
    harness = Harness(sid, context=context, dry_run=dry_run, keep_namespaces=keep)
    # `check` is a quick look while working, not a submission: no practice-sized waits
    quick = Harness(sid, context=context, dry_run=dry_run, keep_namespaces=keep, max_check_timeout=10)
    kubeconfig_path = sess.sessions_dir() / sid / "kubeconfig"

    print(f"\n{report.B}CKAD practice - {total} exercises{report.R}")
    print(f"{report.D}session {sid}   context {context}{report.R}")
    if dry_run:
        print(f"{report.YEL}dry run: no kubectl commands will execute{report.R}")
    if use_terminal:
        print(f"{report.D}each exercise opens a terminal (bash, k=kubectl) in its namespace;")
        print(f"commands there: {'  '.join(terminal.COMMANDS['practice'])}{report.R}")
    else:
        print(f"{report.D}enter=verify  c=check  h=hint  s=solution  n=skip  q=quit{report.R}")
    print(f"{report.D}target {report.fmt_time(330 * total)} (~5m30s per exercise){report.R}")
    if not dry_run and not use_terminal:
        print(f"\n{report.B}In your shell:{report.R} export KUBECONFIG={kubeconfig_path}")
        print(f"{report.D}that kubeconfig holds only {context} and is re-pointed at each "
              f"exercise namespace{report.R}")

    for i, ex in enumerate(exercises, 1):
        ns = harness.prepare(ex)
        if not dry_run:
            cluster.write_kubeconfig(context, kubeconfig_path, ns)

        workdir = sess.workdir_for(sid, ex.id)
        if not dry_run and ex.setup and not sess.setup_done(sess.load(sid), ex.id):
            with _run_context(harness, ex, context, ns, dry_run) as run:
                harness.setup(run)
            sess.note_setup(sid, ex.id)
        report.exercise_header(ex, i, total, ns, workdir if ex.setup else None,
                               show_task=not use_terminal)
        hints_shown = 0
        t0 = time.monotonic()
        showed_solution = False

        while True:
            if use_terminal:
                move = terminal.spawn(
                    workdir, sess.sessions_dir() / sid / "term" / ex.id, mode="practice",
                    label=f"{i}/{total} {ex.id}", task="\n".join([ex.task, "", *report.quick_reference(ex.docs)]).rstrip(),
                    kubeconfig=kubeconfig_path)
                picked = TERMINAL_ACTIONS.get(move.action)
                if picked is None:
                    print(f"  {report.D}left the terminal without a command: "
                          f"type submit, skip or quit there{report.R}")
                    continue
                action = picked
            else:
                action = read_action(actions)

            if action is Action.QUIT:
                sess.append_trace(sid, {"event": "quit", "exercise": ex.id})
                report.summary(sess.load(sid), sess.score(sess.load(sid)))
                sys.exit(0)

            if action is Action.HINT:
                if not ex.hints:
                    ref = report.quick_reference(ex.docs)
                    print(f"  {report.D}no hints for this exercise"
                          f"{'; the docs to read:' if ref else ''}{report.R}")
                    for u in ex.docs:
                        print(f"  {report.D}  {u}{report.R}")
                elif hints_shown < len(ex.hints):
                    report.hints([ex.hints[hints_shown]])
                    hints_shown += 1
                    sess.note_hint(sid, ex.id)
                else:
                    print(f"  {report.D}no further hints{report.R}")
                continue

            if action is Action.SOLUTION:
                report.solution(ex)
                showed_solution = True
                sess.note_solution(sid, ex.id)
                continue

            if action is Action.SKIP:
                elapsed = time.monotonic() - t0
                sess.record(sid, ex.id, False, elapsed, [], solution_shown=showed_solution)
                sess.append_trace(sid, {"event": "skip", "exercise": ex.id})
                print(f"  {report.D}skipped{report.R}")
                break

            if action is Action.CHECK:
                print(f"  {report.D}checking...{report.R}")
                with _run_context(quick, ex, context, ns, dry_run) as run:
                    passed, results = quick.verify(run)
                report.check_results(passed, results)
                continue

            # ENTER -> verify
            print(f"  {report.D}verifying...{report.R}")
            with _run_context(harness, ex, context, ns, dry_run) as run:
                passed, results = harness.verify(run)
            elapsed = time.monotonic() - t0
            report.check_results(passed, results)
            sess.record(sid, ex.id, passed, elapsed,
                        [r.to_dict() for r in results], solution_shown=showed_solution)
            sess.append_trace(sid, {"event": "verify", "exercise": ex.id, "passed": passed})
            if not passed and actions is None and not showed_solution:
                report.solution(ex)
            break

        with _run_context(harness, ex, context, ns, dry_run) as run:
            harness.teardown(run)

    sess.complete(sid)
    session = sess.load(sid)
    report.summary(session, sess.score(session))
    return session


TERMINAL_ACTIONS = {
    "submit": Action.ENTER, "check": Action.CHECK, "hint": Action.HINT,
    "solution": Action.SOLUTION, "skip": Action.SKIP, "quit": Action.QUIT,
}


def wants_terminal(args: argparse.Namespace) -> bool:
    """The exam-style terminal, unless scripted, asked not to, or not on a tty."""
    return (getattr(args, "actions", None) is None and not getattr(args, "prompt", False)
            and not getattr(args, "json", False) and not getattr(args, "dry_run", False)
            and sys.stdin.isatty() and sys.stdout.isatty())


class _run_context:
    """Open a namespaced run for one operation (verify or teardown)."""

    def __init__(self, harness: Harness, ex: Exercise, context: str, ns: str, dry_run: bool) -> None:
        self.harness, self.ex, self.context, self.ns, self.dry_run = harness, ex, context, ns, dry_run
        self._cm: contextlib.AbstractContextManager[Path] | None = None

    def __enter__(self) -> ExerciseRun:
        if self.dry_run:
            return self.harness.make_run(self.ex)
        self._cm = cluster.sandbox_kubeconfig(self.context, self.ns)
        return self.harness.make_run(self.ex, kubeconfig=self._cm.__enter__())

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> bool | None:
        if self._cm is not None:
            return self._cm.__exit__(exc_type, exc, tb)
        return False


# -- commands --

def cmd_run(args: argparse.Namespace) -> int:
    try:
        domain = resolve_domain(args.domain)
    except ValueError as e:
        print(f"{report.RED}{e}{report.R}")
        return 2

    context = "dry-run"
    if not args.dry_run:
        try:
            context = cluster.require_context(args.context)
        except cluster.ClusterError as e:
            print(f"{report.RED}{e}{report.R}")
            return 2

    exercises = load_exercises(domain=domain)
    if args.review:
        failed = {e["id"] for s in sess.list_all() for e in s["exercises"] if e["result"] == "failed"}
        if not failed:
            print(f"{report.GRN}Nothing to review.{report.R}")
            return 0
        exercises = [e for e in exercises if e.id in failed]
    ids = getattr(args, "ids", None)
    if ids:
        wanted = [i.strip() for i in ids.split(",") if i.strip()]
        known = {e.id: e for e in exercises}
        exercises = [known[i] for i in wanted if i in known]
    if not exercises:
        print(f"{report.RED}No exercises matched.{report.R}")
        return 1

    if not ids:
        exercises = select(exercises, count=args.count, seed=args.seed)
    sid = sess.new_id()
    sess.create(sid, domain, [e.id for e in exercises], mode="interactive",
                context=context, seed=args.seed)
    sess.set_current(sid)

    def on_sigint(sig: int, frame: FrameType | None) -> None:
        print(f"\n{report.YEL}interrupted{report.R}")
        s = sess.load(sid)
        report.summary(s, sess.score(s))
        print(f"{report.D}resume: ckad attach {sid}   clean up: ckad kill {sid}{report.R}")
        sys.exit(0)

    signal.signal(signal.SIGINT, on_sigint)
    actions = iter(args.actions.split(",")) if args.actions else None
    run_session(exercises, sid, context, dry_run=args.dry_run, actions=actions, keep=args.keep,
                use_terminal=wants_terminal(args))
    return 0


def cmd_mock(args: argparse.Namespace) -> int:
    """A timed, weighted, unaided run: the closest this gets to the real exam."""
    try:
        context = cluster.require_context(args.context)
    except cluster.ClusterError as e:
        print(f"{report.RED}{e}{report.R}")
        return 2

    tasks = mock.compose(count=args.count, seed=args.seed)
    if not tasks:
        print(f"{report.RED}No scoreable exercises to build an exam from.{report.R}")
        return 1

    use_terminal = wants_terminal(args)
    if args.host_workflow and not use_terminal:
        print(f"{report.RED}--host-workflow requires the mock terminal.{report.R}")
        return 2
    duration = args.duration * 60
    sid = sess.new_id("mock-")
    sess.create(sid, None, [t.exercise.id for t in tasks], mode="mock",
                context=context, seed=args.seed)
    sess.set_current(sid)
    # Submitting means "I am done with this task". A pod may still be coming up,
    # so some waiting is fair, but an exam must not stall for a practice-sized
    # retry window on every check of every unsolved task.
    harness = Harness(sid, context=context, max_check_timeout=args.check_timeout)
    kubeconfig_path = sess.sessions_dir() / sid / "kubeconfig"

    if not args.json:
        report.mock_intro(tasks, duration, kubeconfig_path, args.pin_namespace, use_terminal)
    actions = iter(args.actions.split(",")) if args.actions else None
    if actions is None:
        with contextlib.suppress(EOFError):
            input(f"  {report.D}press enter to start{report.R}")
    if use_terminal:
        return mock_in_terminal(args, tasks, harness, sid, context, duration, kubeconfig_path)

    started = time.monotonic()
    overhead = 0.0       # time the harness spends on fixtures, not the candidate
    ran_out = False

    for i, task in enumerate(tasks, 1):
        left = mock.remaining(started, duration, overhead)
        if left <= 0:
            ran_out = True
            break

        ex = task.exercise
        fixture_t0 = time.monotonic()
        ns = harness.prepare(ex)
        # The exam names the namespace and marks work in the wrong one as wrong,
        # so by default the candidate's kubeconfig is not pointed at it.
        cluster.write_kubeconfig(context, kubeconfig_path, ns if args.pin_namespace else None)
        with _run_context(harness, ex, context, ns, False) as run:
            harness.setup(run)
            baseline = harness.baseline(run)
        overhead += time.monotonic() - fixture_t0
        left = mock.remaining(started, duration, overhead)
        if not args.json:
            report.mock_task(task, i, len(tasks), ns, left,
                             sess.workdir_for(sid, ex.id) if ex.setup else None)

        t0 = time.monotonic()
        while True:
            action = read_action(actions, quiet=args.json)
            if action is Action.QUIT:
                task.elapsed = time.monotonic() - t0
                break
            if action in (Action.HINT, Action.SOLUTION):
                if not args.json:
                    print(f"  {report.D}not during the exam{report.R}")
                continue
            break

        task.elapsed = time.monotonic() - t0
        if action is Action.QUIT:
            break
        if action is Action.SKIP:
            sess.record(sid, ex.id, False, task.elapsed, [])
            fixture_t0 = time.monotonic()
            with _run_context(harness, ex, context, ns, False) as run:
                harness.teardown(run)
            overhead += time.monotonic() - fixture_t0
            continue

        # grading is not the candidate's time either
        fixture_t0 = time.monotonic()
        with _run_context(harness, ex, context, ns, False) as run:
            passed, results = harness.verify(run)
        overhead += time.monotonic() - fixture_t0
        task.passed = passed
        task.credit = checks_mod.partial_score(results, baseline)
        task.checks = [r.to_dict() for r in results]
        sess.record(sid, ex.id, passed, task.elapsed, task.checks)
        if not args.json:
            print(f"  {report.D}submitted{report.R}")
        fixture_t0 = time.monotonic()
        with _run_context(harness, ex, context, ns, False) as run:
            harness.teardown(run)
        overhead += time.monotonic() - fixture_t0

        if mock.remaining(started, duration, overhead) <= 0:
            ran_out = True
            break

    result = mock.Result(tasks=tasks, duration=duration,
                         elapsed=time.monotonic() - started - overhead,
                         ran_out_of_time=ran_out)
    sess.complete(sid)
    sess.append_trace(sid, {"event": "mock", **result.to_dict()})

    if args.json:
        print(json.dumps(result.to_dict(), indent=2))
    else:
        report.mock_result(result)
        if not args.no_review:
            report.mock_review(result)
        print(f"  {report.D}session {sid}   clean up: ckad kill {sid}{report.R}\n")
    return 0 if result.passed else 1


def next_open(state: list[str], i: int) -> int:
    """The next task after `i` still to answer (pending or flagged), wrapping; -1 if none."""
    n = len(state)
    for k in list(range(i + 1, n)) + list(range(0, i + 1)):
        if state[k] in ("pending", "flagged"):
            return k
    return -1


def mock_in_terminal(
    args: argparse.Namespace,
    tasks: list[mock.Task],
    harness: Harness,
    sid: str,
    context: str,
    duration: float,
    kubeconfig_path: Path,
) -> int:
    """The mock as the exam runs it: any order, flag and return, graded at the end.

    Tasks are set up when first opened; that time is not the candidate's and
    pushes the deadline out. Every opened task is graded when the exam ends,
    whatever was pressed: the exam marks the cluster, not the buttons.
    """
    n = len(tasks)
    state = ["pending"] * n
    opened: dict[int, tuple[str, set[int]]] = {}       # index -> (namespace, baseline)
    deadline = time.time() + duration
    alerts = [minutes for minutes in (30, 15, 5) if minutes * 60 <= duration]
    started = time.monotonic()
    overhead = 0.0
    ran_out = False
    i = 0
    while i >= 0:
        if time.time() >= deadline:
            ran_out = True
            break
        task = tasks[i]
        ex = task.exercise
        if i not in opened:
            t0 = time.monotonic()
            ns = harness.prepare(ex)
            with _run_context(harness, ex, context, ns, False) as run:
                harness.setup(run)
                opened[i] = (ns, harness.baseline(run))
            spent = time.monotonic() - t0
            overhead += spent
            deadline += spent
        ns = opened[i][0]
        cluster.write_kubeconfig(context, kubeconfig_path, ns if args.pin_namespace else None)
        rows = [(k + 1, state[k], t.exercise.title or t.exercise.task[:60]) for k, t in enumerate(tasks)]
        t0 = time.monotonic()
        host = f"worker-{i + 1}" if args.host_workflow else None
        task_text = report.mock_task_text(task, i + 1, n, ns,
                                          sess.workdir_for(sid, ex.id) if ex.setup else None)
        if host:
            task_text = f"From base, run ssh {host}. Run exit to return to base.\n\n{task_text}"
        move = terminal.spawn(
            sess.workdir_for(sid, ex.id), sess.sessions_dir() / sid / "term" / ex.id,
            mode="mock", label=f"task {i + 1}/{n}",
            task=task_text, kubeconfig=kubeconfig_path, tasks=terminal.tasks_table(rows, i + 1),
            deadline=deadline, host=host, alerts=alerts)
        task.elapsed += time.monotonic() - t0
        if move.action in ("submit", "flag", "skip"):
            state[i] = {"submit": "answered", "flag": "flagged", "skip": "skipped"}[move.action]
            nxt = next_open(state, i)
            if nxt < 0:
                with contextlib.suppress(EOFError):
                    if input(f"  {report.B}every task answered. End the exam? [y/N]{report.R} ")\
                            .strip().lower() == "y":
                        break
                print(f"  {report.D}staying on task {i + 1}; use goto N to revisit, quit to end{report.R}")
                continue
            i = nxt
        elif move.action == "goto":
            k = int(move.arg) - 1 if move.arg.isdigit() else -1
            if 0 <= k < n:
                i = k
            else:
                print(f"  {report.D}no task {move.arg!r}: there are {n}{report.R}")
        elif move.action == "timeout":
            ran_out = True
            break
        elif move.action == "quit":
            break
        else:
            print(f"  {report.D}left the terminal without a command: "
                  f"type submit, flag, skip, goto N or quit there{report.R}")

    elapsed = time.monotonic() - started - overhead
    print(f"\n  {report.D}grading {len(opened)} task(s)...{report.R}")
    for k, (ns, baseline) in opened.items():
        task = tasks[k]
        with _run_context(harness, task.exercise, context, ns, False) as run:
            passed, results = harness.verify(run)
            harness.teardown(run)
        task.passed = passed
        task.credit = checks_mod.partial_score(results, baseline)
        task.checks = [r.to_dict() for r in results]
        sess.record(sid, task.exercise.id, passed, task.elapsed, task.checks)
    result = mock.Result(tasks=tasks, duration=duration, elapsed=elapsed, ran_out_of_time=ran_out)
    sess.complete(sid)
    sess.append_trace(sid, {"event": "mock", **result.to_dict()})
    report.mock_result(result)
    if not args.no_review:
        report.mock_review(result)
    print(f"  {report.D}session {sid}{report.R}\n")
    return 0 if result.passed else 1


def cmd_attach(args: argparse.Namespace) -> int:
    session = sess.load(args.session_id)
    if session["status"] != "active":
        print(f"{report.RED}session {args.session_id} is {session['status']}{report.R}")
        return 1
    remaining = [e["id"] for e in session["exercises"] if e["result"] is None]
    if not remaining:
        report.summary(session, sess.score(session))
        return 0
    catalog = by_id()
    exercises = [catalog[i] for i in remaining if i in catalog]
    context = session.get("context") or cluster.require_context(args.context)
    actions = iter(args.actions.split(",")) if args.actions else None
    run_session(exercises, session["id"], context, dry_run=args.dry_run, actions=actions,
                use_terminal=wants_terminal(args))
    return 0


def cmd_validate(args: argparse.Namespace) -> int:
    try:
        domain = resolve_domain(args.domain)
    except ValueError as e:
        print(f"{report.RED}{e}{report.R}")
        return 2

    exercises = load_exercises(domain=domain)
    if args.ids:
        wanted = {i.strip() for i in args.ids.split(",")}
        exercises = [e for e in exercises if e.id in wanted]
    if args.limit:
        exercises = exercises[: args.limit]
    if not exercises:
        print(f"{report.RED}No exercises matched.{report.R}")
        return 1

    findings = validate_mod.lint(exercises)

    if not args.live:
        if args.json:
            print(json.dumps({"lint": [f.to_dict() for f in findings]}, indent=2))
        else:
            report.lint_findings(findings)
        return 1 if any(f.level == "error" for f in findings) else 0

    try:
        context = cluster.require_context(args.context)
    except cluster.ClusterError as e:
        print(f"{report.RED}{e}{report.R}")
        return 2

    def progress_line(v: validate_mod.Verdict) -> None:
        if args.jsonl:
            print(json.dumps(v.to_dict()), flush=True)    # survives a run that dies halfway
            return
        if args.json:
            return
        mark = {"sound": report.GRN + "sound" + report.R}.get(
            v.status, report.RED + v.status + report.R)
        print(f"  {mark:20s} {v.exercise}  {report.D}{v.elapsed:.0f}s{report.R}", flush=True)

    if not args.json and not args.jsonl:
        print(f"{report.D}replaying {len(exercises)} exercise(s) on {context}"
              f"{' with noop control' if not args.no_control else ''}...{report.R}")

    verdicts = validate_mod.replay_all(
        exercises, context, control=not args.no_control, on_result=progress_line,
        max_check_timeout=args.timeout,
    )
    summary = validate_mod.summarize(verdicts, findings)
    if args.jsonl:
        print(json.dumps({k: v for k, v in summary.items() if k != "results"}))
    elif args.json:
        print(json.dumps(summary, indent=2))
    else:
        report.validation_summary(summary)
        report.lint_findings(findings)
    return 0 if validate_mod.healthy(summary) else 1


def cmd_doctor(args: argparse.Namespace) -> int:
    ok = True
    print(f"\n{report.B}Prerequisites{report.R}")
    import shutil as _sh
    for tool, required in (("kubectl", True), ("kind", True), ("helm", False), ("fzf", False)):
        found = _sh.which(tool)
        mark = f"{report.GRN}ok{report.R}" if found else (
            f"{report.RED}missing{report.R}" if required else f"{report.YEL}optional{report.R}")
        print(f"  {mark:20s} {tool:8s} {report.D}{found or ''}{report.R}")
        ok = ok and (bool(found) or not required)
    runtime = _sh.which("podman") or _sh.which("docker")
    mark = f"{report.GRN}ok{report.R}" if runtime else f"{report.YEL}optional{report.R}"
    print(f"  {mark:20s} {'runtime':8s} {report.D}{runtime or 'podman or docker: image build exercises'}{report.R}")
    major = terminal.bash_major()
    mark = f"{report.GRN}ok{report.R}" if major >= 4 else f"{report.YEL}old{report.R}"
    note = "" if major >= 4 else "bash < 4: no k completion; brew install bash, or set CKAD_SHELL"
    print(f"  {mark:20s} {'bash':8s} {report.D}{terminal.bash()} {note}{report.R}")

    print(f"\n{report.B}Cluster{report.R}")
    print(f"  {report.D}kubeconfig: {cluster.base_kubeconfig()}{report.R}")
    try:
        context = cluster.require_context(args.context)
    except cluster.ClusterError as e:
        print(f"  {report.RED}fail{report.R}  {e}")
        print(f"\n  {report.D}fix: make cluster (creates it, or restarts stopped nodes){report.R}\n")
        return 1

    info = cluster.inspect(context)
    print(f"  {report.GRN}ok{report.R}    context {context} ({info.server_version})")
    print(f"  {report.D}nodes: {', '.join(info.nodes) or 'none'}{report.R}")
    for name, present, hint in (
        ("metrics-server", info.has_metrics, "kubectl top will not work"),
        ("ingress-nginx", info.has_ingress, "ingress exercises will not work"),
    ):
        mark = f"{report.GRN}ok{report.R}" if present else f"{report.YEL}absent{report.R}"
        print(f"  {mark:20s} {name} {report.D}{'' if present else hint}{report.R}")

    current = cluster.current_context()
    if current != context:
        print(f"\n  {report.D}note: your shell's current context is {current!r}; "
              f"sessions run against {context} regardless{report.R}")

    print(f"\n{report.B}Corpus{report.R}")
    exercises = load_exercises()
    findings = validate_mod.lint(exercises)
    errors = sum(1 for f in findings if f.level == "error")
    warns = len(findings) - errors
    print(f"  {len(exercises)} exercises across {len(get_domains())} domains")
    print(f"  {report.RED if errors else report.GRN}{errors} lint error(s){report.R}, "
          f"{report.YEL}{warns} warning(s){report.R}  {report.D}(ckad validate){report.R}\n")
    return 0 if ok and errors == 0 else 1


def cmd_sessions(args: argparse.Namespace) -> int:
    sid = fzf_session_picker()
    if not sid:
        return 0
    session = sess.load(sid)
    report.summary(session, sess.score(session))
    if session["status"] == "active":
        print(f"  {report.D}resume: ckad attach {sid}{report.R}\n")
    return 0


def cmd_kill(args: argparse.Namespace) -> int:
    sid = args.session_id or fzf_kill_picker()
    if not sid:
        return 0
    names = sess.kill(sid)
    print(f"{report.GRN}killed {sid}{report.R} {report.D}({len(names)} namespace(s) deleted){report.R}")
    return 0


def cmd_gc(args: argparse.Namespace) -> int:
    """Kill abandoned sessions so their namespaces stop piling up."""
    old = sess.stale(args.days)
    if not old:
        print(f"{report.D}no active session idle for more than {args.days:g} day(s){report.R}")
        return 0
    for s in old:
        if args.dry_run:
            print(f"  would kill {s['id']}  {report.D}(last touched {s.get('updated')}){report.R}")
            continue
        try:
            names = sess.kill(s["id"])
        except cluster.ClusterError as e:      # cluster gone: the namespaces went with it
            s["status"] = "killed"
            sess.save(s)
            names = []
            print(f"  {report.D}{s['id']}: {e}{report.R}")
        print(f"  killed {s['id']}  {report.D}({len(names)} namespace(s)){report.R}")
    return 0


def cmd_delete(args: argparse.Namespace) -> int:
    sid = args.session_id or fzf_session_picker()
    if not sid:
        return 0
    if not args.yes:
        try:
            if input(f"Delete session {sid} and all its data? [y/N] ").strip().lower() not in ("y", "yes"):
                return 0
        except EOFError:
            return 0
    sess.delete(sid)
    print(f"{report.GRN}deleted {sid}{report.R}")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    if args.target == "sessions":
        report.session_table(sess.list_all())
        return 0
    try:
        domain = resolve_domain(args.domain)
    except ValueError as e:
        print(f"{report.RED}{e}{report.R}")
        return 2
    exercises = load_exercises(domain=domain)
    if args.json:
        print(json.dumps([e.public() for e in exercises], indent=2))
        return 0
    current = None
    for ex in exercises:
        if ex.domain != current:
            current = ex.domain
            count = sum(1 for x in exercises if x.domain == current)
            print(f"\n  {report.CYN}{ex.domain_name}{report.R} "
                  f"{report.D}({ex.weight}%, {count} exercises){report.R}")
        print(f"    {ex.id:30s} {ex.title[:70]}")
    print(f"\n  {report.B}{len(exercises)} exercises{report.R}\n")
    return 0


def cmd_results(args: argparse.Namespace) -> int:
    sid = args.session_id or sess.get_current()
    if not sid:
        others = sess.list_all()
        if not others:
            print(f"{report.D}No sessions.{report.R}")
            return 0
        sid = others[0]["id"]
    session = sess.load(sid)
    if args.json:
        print(json.dumps({"session": session, "score": sess.score(session)}, indent=2))
    else:
        report.summary(session, sess.score(session))
    return 0


# -- parser --

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ckad", description="CKAD practice and exercise-corpus testing")
    p.add_argument("--context", default=None, help=f"kube context (default ${{CKAD_CONTEXT}} or {cluster.DEFAULT_CONTEXT})")
    sub = p.add_subparsers(dest="command")

    r = sub.add_parser("run", help="interactive practice session")
    r.add_argument("-n", "--count", type=int, default=10)
    r.add_argument("-d", "--domain", default=None)
    r.add_argument("--ids", default=None, help="comma-separated exercise ids, in this order")
    r.add_argument("--review", action="store_true", help="redo previously failed exercises")
    r.add_argument("--seed", type=int, default=None)
    r.add_argument("--dry-run", action="store_true")
    r.add_argument("--keep", action="store_true", help="do not delete namespaces after each exercise")
    r.add_argument("--actions", default=None, help="comma-separated actions to inject (scripted runs)")
    r.add_argument("--prompt", action="store_true", help="answer at a prompt instead of in a terminal")
    r.set_defaults(func=cmd_run)

    a = sub.add_parser("attach", aliases=["a"], help="resume a session")
    a.add_argument("session_id")
    a.add_argument("--dry-run", action="store_true")
    a.add_argument("--actions", default=None)
    a.add_argument("--prompt", action="store_true", help="answer at a prompt instead of in a terminal")
    a.set_defaults(func=cmd_attach)

    m = sub.add_parser("mock", help="timed, weighted mock exam")
    m.add_argument("-n", "--count", type=int, default=mock.DEFAULT_TASKS)
    m.add_argument("--duration", type=int, default=mock.DEFAULT_DURATION // 60,
                   help="minutes (default 120, as in the real exam)")
    m.add_argument("--seed", type=int, default=None)
    m.add_argument("--json", action="store_true")
    m.add_argument("--no-review", action="store_true", help="skip the solutions at the end")
    m.add_argument("--check-timeout", type=float, default=30.0,
                   help="seconds a check may wait for readiness on submit (default 30)")
    m.add_argument("--pin-namespace", action="store_true",
                   help="point your kubeconfig at each task's namespace (the exam does not)")
    m.add_argument("--host-workflow", action="store_true",
                   help="practice switching between base and task hosts in the terminal")
    m.add_argument("--actions", default=None, help="scripted actions (for testing)")
    m.add_argument("--prompt", action="store_true", help="answer at a prompt instead of in a terminal")
    m.set_defaults(func=cmd_mock)

    v = sub.add_parser("validate", help="lint the corpus; --live replays it on a cluster")
    v.add_argument("-d", "--domain", default=None)
    v.add_argument("--ids", default=None, help="comma-separated exercise ids")
    v.add_argument("--limit", type=int, default=None)
    v.add_argument("--live", action="store_true", help="replay solutions against the cluster")
    v.add_argument("--no-control", action="store_true", help="skip the noop control run")
    v.add_argument("--json", action="store_true")
    v.add_argument("--jsonl", action="store_true", help="one JSON line per exercise as it finishes, then a summary")
    v.add_argument("--timeout", type=float, default=validate_mod.DEFAULT_CHECK_TIMEOUT,
                   help="cap each check's retry window (seconds); exercises may ask for more")
    v.set_defaults(func=cmd_validate)

    sub.add_parser("doctor", help="check prerequisites and cluster").set_defaults(func=cmd_doctor)
    sub.add_parser("sessions", aliases=["ss"], help="pick a session (fzf)").set_defaults(func=cmd_sessions)

    k = sub.add_parser("kill", aliases=["k"], help="delete a session's namespaces")
    k.add_argument("session_id", nargs="?")
    k.set_defaults(func=cmd_kill)

    g = sub.add_parser("gc", help="kill active sessions idle for days")
    g.add_argument("--days", type=float, default=2.0)
    g.add_argument("--dry-run", action="store_true")
    g.set_defaults(func=cmd_gc)

    d = sub.add_parser("delete", aliases=["rm"], help="delete session data")
    d.add_argument("session_id", nargs="?")
    d.add_argument("-y", "--yes", action="store_true")
    d.set_defaults(func=cmd_delete)

    ls = sub.add_parser("list", aliases=["ls"], help="list sessions or exercises")
    ls.add_argument("target", nargs="?", default="sessions", choices=["sessions", "exercises"])
    ls.add_argument("-d", "--domain", default=None)
    ls.add_argument("--json", action="store_true")
    ls.set_defaults(func=cmd_list)

    res = sub.add_parser("results", aliases=["r"], help="show session results")
    res.add_argument("session_id", nargs="?")
    res.add_argument("--json", action="store_true")
    res.set_defaults(func=cmd_results)

    agent_mod.build_parser(sub)
    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.command is None:
        args = parser.parse_args(["run"])
    if args.command == "agent":
        sys.exit(agent_mod.dispatch(args))
    try:
        sys.exit(args.func(args) or 0)
    except FileNotFoundError as e:
        print(f"{report.RED}{e}{report.R}")
        sys.exit(2)
    except cluster.ClusterError as e:
        print(f"{report.RED}{e}{report.R}")
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
