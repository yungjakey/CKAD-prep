"""Machine interface: a JSON, one-shot-per-call protocol for driving a session.

Every command prints a single JSON object to stdout and nothing else, so an
agent can parse it without screen-scraping. Exit codes: 0 success/pass,
1 failure (check failed, session finished with failures), 2 usage or setup error.

    ckad agent start -n 5 -d configuration
    ckad agent task
    ckad agent exec -- kubectl create cm foo --from-literal=a=b
    ckad agent submit
    ckad agent report

The exercise namespace persists across calls and is torn down only when the
exercise is passed, skipped, or the session ends.
"""

from __future__ import annotations

import argparse
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from ckad import cluster
from ckad import session as sess
from ckad.exercises import Exercise, by_id, load_exercises, resolve_domain, select
from ckad.harness import ExerciseRun, Harness, ScriptSolver, SolutionSolver

EXIT_OK = 0
EXIT_FAIL = 1
EXIT_ERROR = 2


def emit(obj: dict[str, Any], code: int = EXIT_OK) -> int:
    print(json.dumps(obj, indent=2, default=str))
    return code


def fail(message: str, **extra: Any) -> int:
    return emit({"ok": False, "error": message, **extra}, EXIT_ERROR)


# -- session resolution --

def resolve_session(sid: str | None) -> dict[str, Any]:
    return sess.resolve(sid)


def current_exercise(session: dict[str, Any]) -> tuple[dict[str, Any], Exercise]:
    entry = sess.current_entry(session)
    if entry is None:
        raise LookupError("session has no exercises left")
    ex = by_id().get(entry["id"])
    if ex is None:
        raise LookupError(f"exercise {entry['id']!r} is no longer in the corpus")
    return entry, ex


@contextmanager
def open_run(session: dict[str, Any], ex: Exercise, entry: dict[str, Any]) -> Iterator[ExerciseRun]:
    """Namespace-scoped run context that does NOT tear down on exit."""
    ctx = session.get("context") or cluster.target_context()
    harness = Harness(session["id"], context=ctx)
    harness.prepare(ex)
    with cluster.sandbox_kubeconfig(ctx, entry["namespace"]) as kubeconfig:
        idx = session.get("current", 0) + 1
        run = harness.make_run(ex, idx, len(session["exercises"]), kubeconfig)
        if not entry.get("setup_done"):
            harness.setup(run)
            sess.note_setup(session["id"], ex.id)
            entry["setup_done"] = True
        yield run


def teardown_exercise(session: dict[str, Any], ex: Exercise, entry: dict[str, Any]) -> None:
    ctx = session.get("context") or cluster.target_context()
    harness = Harness(session["id"], context=ctx)
    try:
        with cluster.sandbox_kubeconfig(ctx, entry["namespace"]) as kubeconfig:
            harness.teardown(harness.make_run(ex, kubeconfig=kubeconfig))
    except cluster.ClusterError:
        pass


def task_payload(session: dict[str, Any], entry: dict[str, Any], ex: Exercise) -> dict[str, Any]:
    done, total = sess.progress(session)
    return {
        "ok": True,
        "session": session["id"],
        "context": session.get("context"),
        "index": session.get("current", 0) + 1,
        "total": total,
        "completed": done,
        "namespace": entry["namespace"],
        "workdir": str(sess.workdir_for(session["id"], ex.id)),
        "attempts": entry.get("attempts", 0),
        "exercise": ex.public(),
        "howto": {
            "exec": f"ckad agent exec -s {session['id']} -- <command>",
            "submit": f"ckad agent submit -s {session['id']}",
            "note": "exec runs inside the exercise namespace; plain `kubectl get po` is already scoped",
        },
    }


# -- commands --

def cmd_start(args: argparse.Namespace) -> int:
    try:
        ctx = cluster.require_context(args.context)
    except cluster.ClusterError as e:
        return fail(str(e))
    try:
        domain = resolve_domain(args.domain)
    except ValueError as e:
        return fail(str(e))

    exercises = load_exercises(domain=domain)
    if args.ids:
        wanted = [i.strip() for i in args.ids.split(",") if i.strip()]
        exercises = [e for e in exercises if e.id in wanted]
    elif not args.all:
        exercises = select(exercises, count=args.count, seed=args.seed)
    if not exercises:
        return fail("no exercises matched", domain=domain, ids=args.ids)

    sid = sess.new_id("agent-")
    sess.create(sid, domain, [e.id for e in exercises],
                mode="agent", context=ctx, seed=args.seed)
    sess.set_current(sid)
    sess.append_trace(sid, {"event": "start", "count": len(exercises), "context": ctx})
    return emit({
        "ok": True,
        "session": sid,
        "context": ctx,
        "cluster": cluster.inspect(ctx).to_dict(),
        "domain": domain,
        "count": len(exercises),
        "exercises": [e.id for e in exercises],
        "next": f"ckad agent task -s {sid}",
    })


def cmd_task(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    if session["status"] != "active":
        return emit({"ok": True, "session": session["id"], "status": session["status"],
                     "score": sess.score(session), "exercise": None})
    entry, ex = current_exercise(session)
    payload = task_payload(session, entry, ex)
    if args.hints and ex.hints:
        sess.note_hint(session["id"], ex.id)
    else:
        payload["exercise"]["hints"] = []
        payload["exercise"]["hints_available"] = len(ex.hints)
    return emit(payload)


def cmd_exec(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    entry, ex = current_exercise(session)
    argv = list(args.command)
    if argv and argv[0] == "--":      # argparse.REMAINDER keeps the separator
        argv = argv[1:]
    command = " ".join(argv).strip()
    if not command:
        return fail("no command given")

    t0 = time.monotonic()
    with open_run(session, ex, entry) as run:
        results = ScriptSolver([command], timeout=args.timeout, name="agent").solve(run)
    r = results[0]
    sess.append_trace(session["id"], {
        "event": "exec", "exercise": ex.id, "cmd": command, "rc": r.rc,
    })
    return emit({
        "ok": r.rc == 0,
        "session": session["id"],
        "exercise": ex.id,
        "namespace": entry["namespace"],
        "cmd": r.cmd,
        "rc": r.rc,
        "stdout": r.stdout,
        "stderr": r.stderr,
        "skipped": r.skipped,
        "elapsed": round(time.monotonic() - t0, 2),
    }, EXIT_OK if r.rc == 0 else EXIT_FAIL)


def cmd_submit(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    entry, ex = current_exercise(session)
    ctx = session.get("context") or cluster.target_context()
    harness = Harness(session["id"], context=ctx, retry=not args.no_retry)

    t0 = time.monotonic()
    commands = []
    with open_run(session, ex, entry) as run:
        if args.cmd:
            commands = [c.to_dict() for c in ScriptSolver(args.cmd, name="agent").solve(run)]
        passed, checks = harness.verify(run)
    elapsed = time.monotonic() - t0
    check_dicts = [c.to_dict() for c in checks]

    if passed or not args.retry_on_fail:
        sess.record(session["id"], ex.id, passed, elapsed, check_dicts,
                    solution_shown=entry.get("solution_shown", False))
        teardown_exercise(session, ex, entry)
    else:
        sess.note_attempt(session["id"], ex.id, elapsed, check_dicts)

    sess.append_trace(session["id"], {"event": "submit", "exercise": ex.id, "passed": passed})
    session = sess.load(session["id"])
    remaining = [e for e in session["exercises"] if e["result"] is None]
    if not remaining and session["status"] == "active":
        sess.complete(session["id"])
        session = sess.load(session["id"])

    return emit({
        "ok": passed,
        "session": session["id"],
        "exercise": ex.id,
        "passed": passed,
        "elapsed": round(elapsed, 2),
        "commands": commands,
        "checks": check_dicts,
        "failed": [c for c in check_dicts if c["status"] == "fail"],
        "score": sess.score(session),
        "status": session["status"],
        "next": f"ckad agent task -s {session['id']}" if remaining else "session complete",
    }, EXIT_OK if passed else EXIT_FAIL)


def cmd_skip(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    entry, ex = current_exercise(session)
    sess.record(session["id"], ex.id, False, 0.0, [])
    sess.append_trace(session["id"], {"event": "skip", "exercise": ex.id})
    teardown_exercise(session, ex, entry)
    session = sess.load(session["id"])
    if not [e for e in session["exercises"] if e["result"] is None]:
        sess.complete(session["id"])
        session = sess.load(session["id"])
    return emit({"ok": True, "session": session["id"], "skipped": ex.id,
                 "score": sess.score(session), "status": session["status"]})


def cmd_hint(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    entry, ex = current_exercise(session)
    used = entry.get("hints_used", 0)
    hints = list(ex.hints)
    if used >= len(hints):
        return emit({"ok": False, "exercise": ex.id, "hint": None,
                     "message": "no further hints", "hints_total": len(hints)})
    sess.note_hint(session["id"], ex.id)
    return emit({"ok": True, "exercise": ex.id, "hint": hints[used],
                 "hint_index": used + 1, "hints_total": len(hints)})


def cmd_solution(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    entry, ex = current_exercise(session)
    sess.note_solution(session["id"], ex.id)
    sess.append_trace(session["id"], {"event": "solution", "exercise": ex.id})
    payload = {"ok": True, "exercise": ex.id, "solution": list(ex.solution),
               "note": "this exercise is now marked as assisted"}
    if args.apply:
        with open_run(session, ex, entry) as run:
            payload["applied"] = [c.to_dict() for c in SolutionSolver().solve(run)]
    return emit(payload)


def cmd_status(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    entry = sess.current_entry(session)
    return emit({
        "ok": True,
        "session": session["id"],
        "status": session["status"],
        "mode": session.get("mode"),
        "context": session.get("context"),
        "current": entry["id"] if entry else None,
        "score": sess.score(session),
        "exercises": [
            {k: e.get(k) for k in ("id", "result", "elapsed", "attempts", "hints_used", "solution_shown")}
            for e in session["exercises"]
        ],
    })


def cmd_report(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    score = sess.score(session)
    failed = [e for e in session["exercises"] if e["result"] == "failed"]
    return emit({
        "ok": score["failed"] == 0 and score["pending"] == 0,
        "session": session["id"],
        "status": session["status"],
        "score": score,
        "failed_exercises": [
            {"id": e["id"], "attempts": e.get("attempts", 0),
             "failed_checks": [c for c in e.get("checks", []) if c.get("status") == "fail"]}
            for e in failed
        ],
        "trace": session.get("trace", []) if args.trace else None,
    }, EXIT_OK if score["failed"] == 0 else EXIT_FAIL)


def cmd_end(args: argparse.Namespace) -> int:
    session = resolve_session(args.session)
    names = sess.kill(session["id"])
    return emit({"ok": True, "session": session["id"], "status": "killed",
                 "namespaces_deleted": names, "score": sess.score(sess.load(session["id"]))})


# -- parser --

def build_parser(sub: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    p = sub.add_parser("agent", help="JSON protocol for driving a session programmatically")
    a = p.add_subparsers(dest="agent_command", required=True)

    def with_session(sp: argparse.ArgumentParser) -> argparse.ArgumentParser:
        sp.add_argument("-s", "--session", default=None, help="session id (default: latest active)")
        return sp

    st = a.add_parser("start", help="create a session")
    st.add_argument("-n", "--count", type=int, default=5)
    st.add_argument("-d", "--domain", default=None)
    st.add_argument("--ids", default=None, help="comma-separated exercise ids")
    st.add_argument("--all", action="store_true", help="every matching exercise")
    st.add_argument("--seed", type=int, default=None)
    st.set_defaults(func=cmd_start)   # --context comes from the top-level parser

    tk = with_session(a.add_parser("task", help="show the current exercise"))
    tk.add_argument("--hints", action="store_true", help="include hints (counts against you)")
    tk.set_defaults(func=cmd_task)

    ex = with_session(a.add_parser("exec", help="run a command in the exercise namespace"))
    ex.add_argument("--timeout", type=float, default=60.0)
    ex.add_argument("command", nargs=argparse.REMAINDER)
    ex.set_defaults(func=cmd_exec)

    sb = with_session(a.add_parser("submit", help="run the checks and score the exercise"))
    sb.add_argument("--cmd", action="append", default=[], help="command to run before verifying (repeatable)")
    sb.add_argument("--no-retry", action="store_true", help="fail fast instead of waiting for readiness")
    sb.add_argument("--retry-on-fail", action="store_true",
                    help="on failure keep the exercise open for another attempt")
    sb.set_defaults(func=cmd_submit)

    with_session(a.add_parser("skip", help="give up on the current exercise")).set_defaults(func=cmd_skip)
    with_session(a.add_parser("hint", help="reveal the next hint")).set_defaults(func=cmd_hint)

    so = with_session(a.add_parser("solution", help="reveal the solution"))
    so.add_argument("--apply", action="store_true", help="also execute it")
    so.set_defaults(func=cmd_solution)

    with_session(a.add_parser("status", help="session state")).set_defaults(func=cmd_status)

    rp = with_session(a.add_parser("report", help="final report"))
    rp.add_argument("--trace", action="store_true")
    rp.set_defaults(func=cmd_report)

    with_session(a.add_parser("end", help="kill the session and its namespaces")).set_defaults(func=cmd_end)


def dispatch(args: argparse.Namespace) -> int:
    try:
        return int(args.func(args))
    except (FileNotFoundError, LookupError) as e:
        return fail(str(e))
    except cluster.ClusterError as e:
        return fail(str(e))
    except KeyboardInterrupt:
        return fail("interrupted")
