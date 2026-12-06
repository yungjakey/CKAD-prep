"""The drivable runner: set up a namespace, let a solver act, score it, tear down.

A *solver* is anything that attempts an exercise. `SolutionSolver` replays the
exercise's own canned commands (used to validate the corpus); `ScriptSolver`
runs commands supplied from outside (used by an agent); `NoopSolver` does
nothing (a negative control -- if checks still pass, the checks are vacuous).
"""

from __future__ import annotations

import os
import re
import subprocess
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Protocol

from ckad import cluster
from ckad import session as sess
from ckad.checks import CheckResult, run_checks
from ckad.exercises import Exercise

# commands a replay can never complete
INTERACTIVE_BINARIES = ("vim", "vi ", "nano", "less ", "watch ", "ssh ")
# namespaces no exercise may delete, whatever its cleanup block says
PROTECTED_NAMESPACES = {"default", "kube-system", "kube-public", "kube-node-lease", "ingress-nginx"}

DEFAULT_CMD_TIMEOUT = 60.0

# The corpus is written the way the exam is sat: `k` aliased to kubectl. An
# alias is a shell interactive feature, so define it as a function instead.
SHELL_PREAMBLE = 'k() { kubectl "$@"; }\n'
ASSIGNS_VARIABLE = re.compile(r"^\s*(export\s+)?\w+=")


def sanitize(cmd: str) -> str:
    """Make a hand-written solution line safe to replay non-interactively."""
    cmd = re.sub(r"(?<=\s)-it(?=\s|$)", "-i", cmd)
    cmd = re.sub(r"(?<=\s)--tty(?:=true)?(?=\s|$)", "", cmd)
    cmd = re.sub(r"(?<=\s)-ti(?=\s|$)", "-i", cmd)
    return cmd.strip()


def is_runnable(cmd: str) -> bool:
    c = cmd.strip()
    if not c or c.startswith("#"):
        return False
    return not c.startswith(INTERACTIVE_BINARIES)


def guards_protected_namespace(cmd: str) -> str | None:
    """Return the protected namespace a delete command would destroy, if any."""
    if "delete" not in cmd:
        return None
    if "--all-namespaces" in cmd or " -A " in f" {cmd} ":
        return "--all-namespaces"
    m = re.search(r"delete\s+(?:ns|namespace|namespaces)\s+([\w\-,\s]+)", cmd)
    if not m:
        return None
    for name in re.split(r"[,\s]+", m.group(1).strip()):
        if name in PROTECTED_NAMESPACES:
            return name
    return None


# commands that only make sense inside a container shell, or to a human
CLUSTER_COMMANDS = ("kubectl", "k", "helm", "docker", "curl", "wget", "sleep",
                    "true", "false", "echo", "cat", "sed", "awk", "grep", "diff",
                    "test", "ls", "rm", "mkdir", "printf", "touch", "base64",
                    "ssh-keygen", "openssl", "jq")
SHELL_CONSTRUCT = re.compile(r"^(export\s|for\s|while\s|if\s|do\s|done|fi|\w+=)")
# an interactive shell is the last thing on the line; `-- /bin/sh -c "cmd"` is not
SHELL_SESSION = re.compile(r"exec\s+.*--\s*(/bin/)?(sh|bash|zsh)\s*$")
WRITES_MANIFEST = re.compile(r">\s*\S+\.ya?ml\b")
# `apply -k` and `kubectl kustomize` consume a directory of manifests the same
# way `apply -f` consumes a file.
APPLIES_MANIFEST = re.compile(
    r"(create|apply|replace)\s+(-f|--filename|-k|--kustomize)|kubectl\s+kustomize")


def needs_human(ex: Exercise) -> str | None:
    """Why this exercise's solution cannot be replayed by a machine, if so.

    Many CKAD solutions are written for a person: they dump a manifest to a file
    for the candidate to edit, or drop into a shell inside a container. Such an
    exercise is not *broken* when its replay fails -- it is simply not
    auto-solvable, which is a different thing to report.
    """
    written: list[str] = []
    for raw in ex.solution:
        cmd = raw.strip()
        if not cmd or cmd.startswith("#"):
            continue
        if not is_runnable(cmd):
            return f"needs a tty: {cmd[:60]}"
        if SHELL_SESSION.search(cmd):
            return "opens a shell inside a container"
        head = cmd.split()[0]
        is_shell = bool(SHELL_CONSTRUCT.match(cmd))
        if head not in CLUSTER_COMMANDS and not is_shell:
            return f"not a runnable command -- prose or captured output?: {cmd[:60]}"
        m = WRITES_MANIFEST.search(cmd)
        if m:
            written.append(m.group(0).lstrip("> ").strip())
    if not written:
        return None
    if any(APPLIES_MANIFEST.search(c) for c in ex.solution):
        return None
    # Some tasks ask only for the YAML ("no need to create the pod"). When the
    # checks read the file the solution wrote, the file is the deliverable.
    checks = " ".join(str(v) for v in ex.verify)
    if all(name in checks for name in written):
        return None
    return "writes a manifest the candidate is expected to edit by hand"


@dataclass
class CommandResult:
    cmd: str
    rc: int
    stdout: str = ""
    stderr: str = ""
    skipped: str | None = None

    def to_dict(self) -> dict[str, str | int]:
        d: dict[str, str | int] = {"cmd": self.cmd, "rc": self.rc,
                                    "stdout": self.stdout[:400], "stderr": self.stderr[:400]}
        if self.skipped:
            d["skipped"] = self.skipped
        return d


SETTLE = 45   # seconds setup may take to converge before a baseline is taken


@dataclass
class ExerciseRun:
    """Everything a solver needs to work on one exercise."""
    exercise: Exercise
    session_id: str
    namespace: str
    context: str
    kubeconfig: Path | None
    workdir: Path | None = None
    index: int = 1
    total: int = 1
    dry_run: bool = False

    @property
    def env(self) -> dict[str, str]:
        if self.kubeconfig is not None:
            return cluster.shell_env(self.kubeconfig, self.workdir)
        return {**os.environ, "KUBECONFIG": os.devnull}

    def shell(self, cmd: str, timeout: float = DEFAULT_CMD_TIMEOUT) -> tuple[str, str, int]:
        if self.dry_run:
            return "", "", 0
        try:
            r = subprocess.run(
                cmd, shell=True, capture_output=True, text=True, check=False,
                timeout=timeout, env=self.env, stdin=subprocess.DEVNULL, errors="replace",
                cwd=str(self.workdir) if self.workdir else None,
            )
            return r.stdout.strip(), r.stderr.strip(), r.returncode
        except subprocess.TimeoutExpired:
            return "", f"timeout after {timeout:g}s", 124

    def to_dict(self) -> dict[str, Any]:
        return {
            "exercise": self.exercise.id,
            "domain": self.exercise.domain,
            "task": self.exercise.task,
            "namespace": self.namespace,
            "context": self.context,
            "kubeconfig": str(self.kubeconfig) if self.kubeconfig else None,
            "workdir": str(self.workdir) if self.workdir else None,
            "index": self.index,
            "total": self.total,
        }


@dataclass
class Attempt:
    exercise_id: str
    domain: str
    solver: str
    passed: bool
    checks: list[CheckResult] = field(default_factory=list)
    commands: list[CommandResult] = field(default_factory=list)
    elapsed: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "exercise": self.exercise_id,
            "domain": self.domain,
            "solver": self.solver,
            "passed": self.passed,
            "elapsed": round(self.elapsed, 2),
            "error": self.error,
            "commands": [c.to_dict() for c in self.commands],
            "checks": [c.to_dict() for c in self.checks],
        }


# -- solvers --

class Solver(Protocol):
    name: str

    def solve(self, run: ExerciseRun) -> list[CommandResult]: ...


class NoopSolver:
    """Attempts nothing. Any exercise that still passes has vacuous checks."""
    name = "noop"

    def solve(self, run: ExerciseRun) -> list[CommandResult]:
        return []


class SolutionSolver:
    """Replay the exercise's canned solution.

    Solution blocks in the corpus often list *alternatives* rather than a
    sequence, so a failing line is recorded and execution continues -- the
    checks decide the verdict, not the exit codes.
    """
    name = "solution"

    def __init__(self, timeout: float = DEFAULT_CMD_TIMEOUT) -> None:
        self.timeout = timeout

    def solve(self, run: ExerciseRun) -> list[CommandResult]:
        runnable = [raw for raw in run.exercise.solution if is_runnable(raw)]
        if any(ASSIGNS_VARIABLE.match(raw) for raw in runnable):
            # A variable set on one line is used on the next, so the block has
            # to share one shell rather than a subprocess per line.
            script = SHELL_PREAMBLE + "\n".join(sanitize(raw) for raw in runnable)
            stdout, stderr, rc = run.shell(script, self.timeout * 2)
            return [CommandResult("<solution block>", rc, stdout, stderr)]

        out = []
        for raw in run.exercise.solution:
            if not is_runnable(raw):
                out.append(CommandResult(raw, 0, skipped="interactive"))
                continue
            cmd = sanitize(raw)
            stdout, stderr, rc = run.shell(SHELL_PREAMBLE + cmd, self.timeout)
            out.append(CommandResult(cmd, rc, stdout, stderr))
        return out


class ScriptSolver:
    """Run an explicit list of commands -- how an external agent submits work."""
    name = "script"

    def __init__(self, commands: list[str], timeout: float = DEFAULT_CMD_TIMEOUT, name: str = "script") -> None:
        self.commands = commands
        self.timeout = timeout
        self.name = name

    def solve(self, run: ExerciseRun) -> list[CommandResult]:
        out = []
        for raw in self.commands:
            guard = guards_protected_namespace(raw)
            if guard:
                out.append(CommandResult(raw, 1, skipped=f"blocked: targets {guard}"))
                continue
            stdout, stderr, rc = run.shell(sanitize(raw), self.timeout)
            out.append(CommandResult(raw, rc, stdout, stderr))
        return out


# -- harness --

class Harness:
    """Owns namespace lifecycle and scoring for one session."""

    def __init__(
        self,
        session_id: str,
        context: str | None = None,
        dry_run: bool = False,
        retry: bool = True,
        keep_namespaces: bool = False,
        ns_suffix: str = "",
        max_check_timeout: float | None = None,
    ) -> None:
        self.session_id = session_id
        self.dry_run = dry_run
        self.retry = retry
        self.keep_namespaces = keep_namespaces
        self.ns_suffix = ns_suffix
        self.max_check_timeout = max_check_timeout
        self.context = context or cluster.target_context()

    # -- lifecycle --

    def namespace(self, ex: Exercise) -> str:
        return sess.namespace_for(self.session_id, ex.id, self.ns_suffix)

    def make_run(self, ex: Exercise, index: int = 1, total: int = 1, kubeconfig: Path | None = None) -> ExerciseRun:
        return ExerciseRun(
            exercise=ex,
            session_id=self.session_id,
            namespace=self.namespace(ex),
            context=self.context,
            kubeconfig=kubeconfig,
            workdir=sess.workdir_for(self.session_id, ex.id),
            index=index,
            total=total,
            dry_run=self.dry_run,
        )

    def prepare(self, ex: Exercise) -> str:
        ns = self.namespace(ex)
        if not self.dry_run:
            cluster.ensure_namespace(self.context, ns, sess.ns_labels(self.session_id, ex.id))
        return ns

    def setup(self, run: ExerciseRun) -> list[CommandResult]:
        """Run the exercise's prerequisites (files to read, fixtures to create).

        Setup commands must be idempotent: they run again whenever the exercise
        is reopened.
        """
        out = []
        for raw in run.exercise.setup:
            if not is_runnable(raw) or guards_protected_namespace(raw):
                continue
            stdout, stderr, rc = run.shell(sanitize(raw), 60)
            out.append(CommandResult(raw, rc, stdout, stderr))
        return out

    def teardown(self, run: ExerciseRun) -> None:
        """Delete the session namespace, then run the exercise's own cleanup.

        The exercise's cleanup matters because many exercises create their own
        namespaces (`mynamespace`, `myns`, ...) outside the session namespace.
        Anything aimed at a protected namespace is dropped.
        """
        if self.dry_run or self.keep_namespaces:
            return
        for raw in run.exercise.cleanup:
            if not is_runnable(raw) or raw.startswith("echo "):
                continue
            if guards_protected_namespace(raw):
                continue
            run.shell(sanitize(raw), 45)
        cluster.delete_namespaces(self.context, [run.namespace])

    # -- scoring --

    def verify(self, run: ExerciseRun) -> tuple[bool, list[CheckResult]]:
        if not run.exercise.scoreable:
            return True, []              # nothing to assert; not counted as a win
        checks = run.exercise.checks     # Exercise.checks thaws mapping specs
        if not checks:
            return False, []
        if self.max_check_timeout is not None:
            # Practice wants a generous wait for a pod to come up; a sweep does
            # not, because most failures there are permanent, and every failing
            # check would otherwise burn its full window.
            checks = [
                replace(c, timeout=min(c.timeout, self.max_check_timeout)) for c in checks
            ]
        return run_checks(checks, run.shell, dry_run=self.dry_run, retry=self.retry)

    def baseline(self, run: ExerciseRun) -> set[int]:
        """Indices of checks that already pass before the candidate does anything.

        Setup has to settle first: a check like "4 replicas ready" fails the
        instant setup returns and passes a minute later with nobody touching
        anything, which would pay the candidate for the cluster converging.
        """
        if self.dry_run or not run.exercise.scoreable:
            return set()
        if run.exercise.setup:
            for kind, cond in (("deployment", "Available"), ("pod", "Ready")):
                run.shell(f"kubectl wait --for=condition={cond} {kind} --all --timeout={SETTLE}s",
                          SETTLE + 5)
        _, results = run_checks(run.exercise.checks, run.shell, retry=False)
        return {i for i, r in enumerate(results) if r.status == "pass"}

    def run_exercise(self, ex: Exercise, solver: Solver, index: int = 1, total: int = 1) -> Attempt:
        """Full cycle: namespace -> solver -> checks -> teardown."""
        t0 = time.monotonic()
        self.prepare(ex)
        attempt = Attempt(exercise_id=ex.id, domain=ex.domain, solver=solver.name, passed=False)
        try:
            ctxmgr = (
                _null_context()
                if self.dry_run
                else cluster.sandbox_kubeconfig(self.context, self.namespace(ex))
            )
            with ctxmgr as kubeconfig:
                run = self.make_run(ex, index, total, kubeconfig)
                self.setup(run)
                attempt.commands = solver.solve(run)
                attempt.passed, attempt.checks = self.verify(run)
                self.teardown(run)
        except cluster.ClusterError as e:
            attempt.error = str(e)
        attempt.elapsed = time.monotonic() - t0
        return attempt


class _null_context:
    def __enter__(self) -> None:
        return None

    def __exit__(self, *exc: object) -> None:
        return None
