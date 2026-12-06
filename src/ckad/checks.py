"""Check model: assertions over kubectl output.

A `verify:` entry is either a bare string (legacy) or a mapping with
expectations. Bare strings assert `rc == 0`, plus non-empty stdout when the
command is an output query (`-o name`, `-o jsonpath`, ...) -- otherwise
`kubectl get po -n missing-ns` exits 0 and the check passes vacuously.
"""

from __future__ import annotations

import re
import shlex
import time
from collections.abc import Callable, Collection, Iterable
from dataclasses import dataclass
from typing import Any

# stdout-producing forms where an empty result means "nothing matched"
QUERY_MARKERS = ("-o name", "-o jsonpath", "-o go-template", "-o custom-columns", "--no-headers")

SEPARATE_VALUE_FLAGS = {
    "-n", "--namespace", "-o", "--output", "-l", "--selector", "-c", "--container",
    "-f", "--filename", "--field-selector", "--template", "--for", "--timeout",
}

SPEC_KEYS = {
    "cmd", "rc", "equals", "contains", "not_contains", "matches", "not_empty",
    "empty", "count", "min_count", "timeout", "interval", "manual", "describe",
    "weight",
}

DEFAULT_TIMEOUT = 20.0
DEFAULT_INTERVAL = 1.0


class SpecError(ValueError):
    """Malformed check specification."""


def is_query(cmd: str) -> bool:
    return any(m in cmd for m in QUERY_MARKERS)


def names_a_resource(cmd: str) -> bool:
    """True for `kubectl get po web`, false for `kubectl get po`.

    A read of a named resource exits non-zero when it is missing, so asserting
    the exit code alone is meaningful. A list exits 0 even when empty.
    """
    try:
        tokens = shlex.split(cmd, comments=True)
    except ValueError:
        tokens = cmd.split()
    positional, skip = [], False
    for tok in tokens:
        if tok == "--":
            break
        if skip:
            skip = False
            continue
        if tok.startswith("-"):
            skip = "=" not in tok and tok in SEPARATE_VALUE_FLAGS
            continue
        positional.append(tok)
    return len(positional) >= 4        # kubectl <verb> <kind> <name>


@dataclass(frozen=True)
class Check:
    cmd: str
    rc: int | None = 0
    equals: str | None = None
    contains: str | None = None
    not_contains: str | None = None
    matches: str | None = None
    not_empty: bool = False
    empty: bool = False
    count: int | None = None
    min_count: int | None = None
    timeout: float = DEFAULT_TIMEOUT
    interval: float = DEFAULT_INTERVAL
    manual: bool = False
    describe: str | None = None
    weight: float = 1.0        # relative share of the task's marks

    @classmethod
    def from_spec(cls, spec: Any) -> Check:
        if isinstance(spec, str):
            cmd = spec.strip()
            if not cmd:
                raise SpecError("empty check command")
            if cmd.startswith("echo "):
                return cls(cmd=cmd, manual=True, rc=None)
            return cls(cmd=cmd, not_empty=is_query(cmd))
        if isinstance(spec, dict):
            unknown = set(spec) - SPEC_KEYS
            if unknown:
                raise SpecError(f"unknown check keys: {sorted(unknown)}")
            if not spec.get("cmd"):
                raise SpecError("check mapping requires 'cmd'")
            kwargs = {k: v for k, v in spec.items() if k in SPEC_KEYS}
            kwargs.setdefault("rc", 0)
            return cls(**kwargs)
        raise SpecError(f"check must be str or mapping, got {type(spec).__name__}")

    @property
    def assertions(self) -> list[str]:
        """Human-readable expectations, for reports and lint."""
        out = []
        if self.rc is not None:
            out.append(f"rc=={self.rc}")
        if self.equals is not None:
            out.append(f"stdout=={self.equals!r}")
        if self.contains is not None:
            out.append(f"contains {self.contains!r}")
        if self.not_contains is not None:
            out.append(f"not contains {self.not_contains!r}")
        if self.matches is not None:
            out.append(f"matches /{self.matches}/")
        if self.not_empty:
            out.append("stdout non-empty")
        if self.empty:
            out.append("stdout empty")
        if self.count is not None:
            out.append(f"{self.count} line(s)")
        if self.min_count is not None:
            out.append(f">={self.min_count} line(s)")
        return out

    @property
    def is_weak(self) -> bool:
        """True when the check could pass without the work being done.

        Only exit-code-only checks that do not name a resource qualify:
        `kubectl get po` exits 0 on an empty namespace, `kubectl get po web`
        does not.
        """
        if self.manual or self.assertions != ["rc==0"]:
            return False
        head = self.cmd.split()[0] if self.cmd.split() else ""
        if head not in ("kubectl", "k", "helm"):
            return False      # `test -f x`, `grep ...`: a non-zero exit is the assertion
        return not names_a_resource(self.cmd)

    def evaluate(self, stdout: str, rc: int) -> str | None:
        """Return None when satisfied, else the reason it failed."""
        if self.rc is not None and rc != self.rc:
            return f"rc={rc} (want {self.rc})"
        s = stdout.strip()
        if self.not_empty and not s:
            return "stdout empty (want non-empty)"
        if self.empty and s:
            return f"stdout non-empty: {s[:80]!r}"
        if self.equals is not None and s != str(self.equals).strip():
            return f"stdout {s[:80]!r} != {str(self.equals)!r}"
        if self.contains is not None and str(self.contains) not in stdout:
            return f"{str(self.contains)!r} not in stdout {s[:80]!r}"
        if self.not_contains is not None and str(self.not_contains) in stdout:
            return f"{str(self.not_contains)!r} unexpectedly in stdout"
        if self.matches is not None and not re.search(self.matches, stdout):
            return f"/{self.matches}/ does not match {s[:80]!r}"
        lines = [ln for ln in s.splitlines() if ln.strip()]
        if self.count is not None and len(lines) != self.count:
            return f"{len(lines)} line(s), want {self.count}"
        if self.min_count is not None and len(lines) < self.min_count:
            return f"{len(lines)} line(s), want >={self.min_count}"
        return None


@dataclass
class CheckResult:
    check: Check
    status: str            # pass | fail | manual | dry-run
    output: str = ""
    reason: str | None = None
    attempts: int = 0
    elapsed: float = 0.0

    @property
    def ok(self) -> bool:
        return self.status in ("pass", "manual", "dry-run")

    def to_dict(self) -> dict[str, Any]:
        return {
            "cmd": self.check.cmd,
            "status": self.status,
            "expect": self.check.assertions,
            "output": self.output[:400],
            "reason": self.reason,
            "attempts": self.attempts,
            "elapsed": round(self.elapsed, 2),
        }


# shell callable: (cmd, timeout) -> (stdout, stderr, rc)
Shell = Callable[[str, float], "tuple[str, str, int]"]


# A named object that does not exist when the candidate submits rarely appears
# by itself; only controller-made ones (Endpoints, a Job's pods) lag a little.
NOT_FOUND_GRACE = 10.0


def run_check(check: Check, shell: Shell, dry_run: bool = False, retry: bool = True) -> CheckResult:
    """Evaluate one check, retrying until its deadline (k8s is eventually consistent)."""
    if check.manual:
        return CheckResult(check, "manual", output=check.cmd)
    if dry_run:
        return CheckResult(check, "dry-run", output="(not executed)")

    t0 = time.monotonic()
    deadline = t0 + (check.timeout if retry else 0)
    attempts = 0
    reason: str | None = "not run"
    stdout = ""
    while True:
        attempts += 1
        stdout, stderr, rc = shell(check.cmd, max(5.0, check.interval + 10))
        reason = check.evaluate(stdout, rc)
        if reason is None:
            return CheckResult(check, "pass", stdout, None, attempts, time.monotonic() - t0)
        if "(NotFound)" in stderr:
            deadline = min(deadline, t0 + NOT_FOUND_GRACE)
        if time.monotonic() >= deadline:
            detail = stdout or stderr
            return CheckResult(check, "fail", detail, reason, attempts, time.monotonic() - t0)
        time.sleep(check.interval)


def run_checks(
    checks: Iterable[Check], shell: Shell, dry_run: bool = False, retry: bool = True
) -> tuple[bool, list[CheckResult]]:
    results = [run_check(c, shell, dry_run=dry_run, retry=retry) for c in checks]
    return all(r.ok for r in results), results


def partial_score(results: list[CheckResult], baseline: Collection[int] = ()) -> float:
    """Fraction of a task's marks earned, in [0, 1].

    The exam awards credit per requirement rather than all-or-nothing, so a
    task that is three-quarters right is worth three-quarters. Checks that were
    not executed (manual, dry-run) carry no marks either way: scoring them as
    earned would inflate, scoring them as lost would penalise the candidate for
    a check the harness declined to run.

    `baseline` holds the indices of checks that already passed right after
    setup. In a partly right task, passing them again is no work, so they earn
    nothing; failing them means the candidate broke something, which still
    costs marks. A task that passes every check is fully right either way.
    """
    executed = [r for r in results if r.status in ("pass", "fail")]
    if not executed:
        return 1.0 if all(r.ok for r in results) else 0.0
    if all(r.status == "pass" for r in executed):
        return 1.0
    graded = [
        r for i, r in enumerate(results)
        if r.status in ("pass", "fail") and not (i in baseline and r.status == "pass")
    ]
    total = sum(r.check.weight for r in graded)
    if total <= 0:
        return 0.0
    earned = sum(r.check.weight for r in graded if r.status == "pass")
    return earned / total
