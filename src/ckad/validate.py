"""Corpus validation: static lint, plus live replay against a real cluster.

Live replay runs each exercise twice:

  noop      -- attempt nothing. Checks MUST fail. If they pass, the checks are
               vacuous and the exercise cannot detect a wrong answer.
  solution  -- replay the canned solution. Checks MUST pass. If they fail, the
               exercise is broken (or its checks are wrong).

An exercise is only sound when both controls land the right way round.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from ckad import cluster
from ckad import session as sess
from ckad.checks import SpecError
from ckad.exercises import Exercise, load_exercises
from ckad.harness import (
    Harness,
    NoopSolver,
    SolutionSolver,
    guards_protected_namespace,
    is_runnable,
    needs_human,
)

# lint rule ids
E_NO_VERIFY = "E001"
E_BAD_SPEC = "E002"
E_PROTECTED_CLEANUP = "E003"
E_DUP_ID = "E004"
W_WEAK_CHECK = "W010"
W_NO_SOLUTION = "W011"
W_INTERACTIVE = "W012"
W_HARDCODED_NS = "W013"
W_NODE_SPECIFIC = "W014"
W_NO_CLEANUP = "W015"
W_NOT_REPLAYABLE = "W016"
W_MISSING_FILE = "W017"

NS_FLAG = re.compile(r"(?:^|\s)(?:-n|--namespace)[=\s]+([\w-]+)")
# a local file the command reads: --from-file=x, --from-env-file=x, -f x.yaml
READS_FILE = re.compile(r"--from(?:-env)?-file[=\s]+(\S+)|(?:^|\s)-f\s+(\S+\.ya?ml)")
CREATES_FILE = re.compile(r">\s*(\S+)")
# tools that write their output to a path given with -f / -out
WRITES_VIA_FLAG = re.compile(r"(?:ssh-keygen|openssl)\b.*?-(?:f|out)\s+(\S+)")
NODE_REFS = ("node01", "controlplane", "node-1", "worker-1")


@dataclass
class Finding:
    rule: str
    level: str          # error | warn
    exercise: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {"rule": self.rule, "level": self.level,
                "exercise": self.exercise, "message": self.message}

    def __str__(self) -> str:
        return f"{self.level.upper():5s} {self.rule} {self.exercise}: {self.message}"


CREATES_NS = re.compile(r"create\s+(?:ns|namespace)\s+(\S+)")


def _namespaces_created(ex: Exercise) -> set[str]:
    """Namespaces the exercise makes itself: a check may legitimately name those."""
    return {m.group(1).strip("'\"")
            for cmd in (*ex.setup, *ex.solution)
            for m in [CREATES_NS.search(str(cmd))] if m}


def _files_read(commands: Iterable[str]) -> set[str]:
    out: set[str] = set()
    for cmd in commands:
        for m in READS_FILE.finditer(str(cmd)):
            name = m.group(1) or m.group(2)
            if not name:
                continue
            if m.group(2) and not str(cmd).lstrip().startswith(("kubectl", "k ", "helm")):
                continue      # `test -f x.yaml` is not a manifest being applied
            name = name.strip("'\"")
            # --from-file=KEY=path names the key as well as the file
            if "=" in name:
                name = name.rsplit("=", 1)[1]
            if name and not name.startswith(("$", "<", "/dev/")):
                out.add(name)
    return out


def lint_exercise(ex: Exercise) -> list[Finding]:
    out: list[Finding] = []

    if not ex.scoreable:
        return out                     # declared unscoreable: nothing else to check
    if not ex.verify:
        out.append(Finding(E_NO_VERIFY, "error", ex.id, "no verify block: nothing can be scored"))
    else:
        try:
            checks = ex.checks
        except SpecError as e:
            out.append(Finding(E_BAD_SPEC, "error", ex.id, str(e)))
            checks = []
        for c in checks:
            if c.is_weak:
                out.append(Finding(
                    W_WEAK_CHECK, "warn", ex.id,
                    f"exit-code-only check can pass vacuously: {c.cmd}",
                ))
            ns = NS_FLAG.search(c.cmd)
            if ns and ns.group(1) not in _namespaces_created(ex):
                out.append(Finding(
                    W_HARDCODED_NS, "warn", ex.id,
                    f"check pinned to namespace {ns.group(1)!r}; it escapes session isolation",
                ))

    if not ex.solution:
        out.append(Finding(W_NO_SOLUTION, "warn", ex.id, "no solution: cannot be replayed or revealed"))
    for cmd in ex.solution:
        if not cmd.strip() or cmd.strip().startswith("#"):
            continue                       # an explanatory comment, not a step
        if not is_runnable(cmd):
            out.append(Finding(W_INTERACTIVE, "warn", ex.id, f"solution needs a human/tty: {cmd[:70]}"))

    for cmd in ex.cleanup:
        target = guards_protected_namespace(cmd)
        if target:
            out.append(Finding(
                E_PROTECTED_CLEANUP, "error", ex.id,
                f"cleanup would delete protected namespace {target!r}: {cmd[:70]}",
            ))
    if not ex.cleanup:
        out.append(Finding(W_NO_CLEANUP, "warn", ex.id, "no cleanup block"))

    wanted = _files_read(ex.solution) | _files_read(str(v) for v in ex.verify)
    created = {m.group(1) for c in (*ex.solution, *ex.setup)
               for m in [CREATES_FILE.search(c)] if m}
    created |= {m.group(1) for c in (*ex.solution, *ex.setup)
                for m in [WRITES_VIA_FLAG.search(c)] if m}
    for name in sorted(wanted - created - {"-"}):
        out.append(Finding(
            W_MISSING_FILE, "warn", ex.id,
            f"reads local file {name!r} that the exercise never creates",
        ))

    reason = needs_human(ex)
    if reason:
        out.append(Finding(W_NOT_REPLAYABLE, "warn", ex.id, f"solution cannot be replayed: {reason}"))

    blob = " ".join((ex.task, *ex.solution, *(str(v) for v in ex.verify)))
    for ref in NODE_REFS:
        if ref in blob:
            out.append(Finding(
                W_NODE_SPECIFIC, "warn", ex.id,
                f"assumes a node named {ref!r}; kind names nodes differently",
            ))
            break
    return out


def lint(exercises: Iterable[Exercise] | None = None) -> list[Finding]:
    exs = list(exercises) if exercises is not None else load_exercises()
    findings: list[Finding] = []
    seen: dict[str, int] = {}
    for ex in exs:
        seen[ex.id] = seen.get(ex.id, 0) + 1
        findings.extend(lint_exercise(ex))
    for eid, n in seen.items():
        if n > 1:
            findings.append(Finding(E_DUP_ID, "error", eid, f"duplicate exercise id ({n} copies)"))
    return findings


# -- live replay --

@dataclass
class Verdict:
    exercise: str
    domain: str
    status: str                       # sound | broken | vacuous | unsound | error
    solution_passed: bool | None = None
    noop_passed: bool | None = None
    elapsed: float = 0.0
    failed_checks: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    manual_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exercise": self.exercise,
            "domain": self.domain,
            "status": self.status,
            "solution_passed": self.solution_passed,
            "noop_passed": self.noop_passed,
            "elapsed": round(self.elapsed, 1),
            "failed_checks": self.failed_checks,
            "error": self.error,
            "manual_reason": self.manual_reason,
        }


def classify(solution_passed: bool | None, noop_passed: bool | None) -> str:
    if solution_passed is None:
        return "error"
    if noop_passed is None:                      # control skipped
        return "sound" if solution_passed else "broken"
    if solution_passed and not noop_passed:
        return "sound"
    if solution_passed and noop_passed:
        return "vacuous"                          # passes without doing the work
    if not solution_passed and not noop_passed:
        return "broken"                           # the canned solution does not satisfy its own checks
    return "unsound"                              # fails when solved, passes when not: checks are inverted


def _control_harness(harness: Harness) -> Harness:
    """A harness for the noop control run.

    Retries are off (nothing was created, so waiting cannot change the verdict)
    and it uses its own namespace, so tearing the control down cannot collide
    with the solution run that follows.
    """
    return type(harness)(
        harness.session_id, context=harness.context, dry_run=harness.dry_run,
        retry=False, keep_namespaces=harness.keep_namespaces, ns_suffix="ctl",
        max_check_timeout=harness.max_check_timeout,
    )


def replay(
    ex: Exercise,
    harness: Harness,
    control: bool = True,
    index: int = 1,
    total: int = 1,
) -> Verdict:
    v = Verdict(exercise=ex.id, domain=ex.domain, status="error")
    if not ex.scoreable:
        # a task that changes no cluster state -- reading, describing, following
        # logs -- cannot be graded by inspecting the cluster afterwards
        v.status = "unscoreable"
        v.manual_reason = "changes no cluster state; the candidate self-assesses"
        return v
    try:
        noop_passed = None
        if control:
            # Nothing was created, so a failing check can never become true:
            # retrying the control would only burn each check's full timeout.
            noop = _control_harness(harness).run_exercise(ex, NoopSolver(), index, total)
            noop_passed = noop.passed
            v.elapsed += noop.elapsed
            if noop.error:
                v.error = noop.error

        attempt = harness.run_exercise(ex, SolutionSolver(), index, total)
        v.elapsed += attempt.elapsed
        v.solution_passed = attempt.passed
        v.noop_passed = noop_passed
        v.error = v.error or attempt.error
        v.failed_checks = [c.to_dict() for c in attempt.checks if not c.ok]
        v.status = "error" if attempt.error else classify(attempt.passed, noop_passed)
        if v.status == "broken":
            # a solution written for a person is not a broken exercise
            v.manual_reason = needs_human(ex)
            if v.manual_reason:
                v.status = "manual"
    except Exception as e:                        # a broken exercise must not abort the sweep
        v.error = f"{type(e).__name__}: {e}"
        v.status = "error"
    return v


DEFAULT_CHECK_TIMEOUT = 15.0


def replay_all(
    exercises: list[Exercise],
    context: str,
    control: bool = True,
    dry_run: bool = False,
    session_id: str | None = None,
    on_result: Callable[[Verdict], object] | None = None,
    max_check_timeout: float | None = DEFAULT_CHECK_TIMEOUT,
) -> list[Verdict]:
    sid = session_id or sess.new_id("validate-")
    harness = Harness(sid, context=context, dry_run=dry_run,
                      max_check_timeout=max_check_timeout)
    out = []
    for i, ex in enumerate(exercises, 1):
        v = replay(ex, harness, control=control, index=i, total=len(exercises))
        out.append(v)
        if on_result:
            on_result(v)
    cluster.delete_namespaces(context, cluster.session_namespaces(context, sid))
    return out


def healthy(summary: dict[str, Any]) -> bool:
    """True when nothing is wrong. `unscoreable` and `manual` are declared, not defects."""
    return all(summary[k] == 0 for k in ("broken", "vacuous", "unsound", "errored"))


def summarize(verdicts: list[Verdict], findings: list[Finding] | None = None) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for v in verdicts:
        counts[v.status] = counts.get(v.status, 0) + 1
    out = {
        "total": len(verdicts),
        "sound": counts.get("sound", 0),
        "broken": counts.get("broken", 0),
        "vacuous": counts.get("vacuous", 0),
        "manual": counts.get("manual", 0),
        "unscoreable": counts.get("unscoreable", 0),
        "unsound": counts.get("unsound", 0),
        "errored": counts.get("error", 0),
        "results": [v.to_dict() for v in verdicts],
    }
    if findings is not None:
        out["lint"] = {
            "errors": sum(1 for f in findings if f.level == "error"),
            "warnings": sum(1 for f in findings if f.level == "warn"),
            "findings": [f.to_dict() for f in findings],
        }
    return out
