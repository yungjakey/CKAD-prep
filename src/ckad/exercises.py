"""Exercise corpus: loading, filtering, weighted selection."""

from __future__ import annotations

import random
import shutil
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from enum import Enum
from functools import cache
from importlib import resources
from pathlib import Path
from typing import Any

import yaml

from ckad.checks import Check, SpecError
from ckad.session import progress as session_progress  # re-exported for the pickers

EXERCISES_DIR = Path(str(resources.files("ckad") / "exercises"))
# Quick Reference links per exercise, as the exam shows them: kubernetes.io and helm.sh only
DOCS_FILE = Path(str(resources.files("ckad") / "docs.yaml"))
REQUIRED_KEYS = {"id", "domain", "domain_name", "title"}
KNOWN_KEYS = REQUIRED_KEYS | {"weight", "task", "hints", "setup", "solution", "verify", "cleanup", "scoreable"}


class Action(Enum):
    ENTER = "enter"
    SOLUTION = "solution"
    SKIP = "skip"
    HINT = "hint"
    CHECK = "check"
    QUIT = "quit"

    @classmethod
    def from_str(cls, s: str) -> Action:
        s = s.strip().lower()
        if s in ("", "enter"):
            return cls.ENTER
        if s in ("s", "solution"):
            return cls.SOLUTION
        if s in ("n", "skip"):
            return cls.SKIP
        if s in ("h", "hint"):
            return cls.HINT
        if s in ("q", "quit"):
            return cls.QUIT
        if s in ("c", "check"):
            return cls.CHECK
        raise ValueError(f"unknown action: {s!r}")


@dataclass(frozen=True)
class Exercise:
    id: str
    domain: str
    domain_name: str
    weight: int
    title: str
    task: str
    hints: tuple[str, ...] = ()
    setup: tuple[str, ...] = ()
    solution: tuple[str, ...] = ()
    verify: tuple[Any, ...] = ()
    cleanup: tuple[str, ...] = ()
    scoreable: bool = True
    docs: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Exercise:
        missing = REQUIRED_KEYS - set(d)
        if missing:
            raise SpecError(f"exercise missing keys {sorted(missing)}: {d.get('id', d)!r}")
        return cls(
            id=d["id"],
            domain=d["domain"],
            domain_name=d["domain_name"],
            weight=d.get("weight", 0),
            title=d["title"],
            task=d.get("task", d["title"]),
            hints=tuple(d.get("hints") or ()),
            setup=tuple(d.get("setup") or ()),
            solution=tuple(d.get("solution") or ()),
            verify=tuple(_freeze(v) for v in (d.get("verify") or ())),
            cleanup=tuple(d.get("cleanup") or ()),
            scoreable=d.get("scoreable", True),
        )

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["verify"] = [dict(v) if isinstance(v, tuple) and v and isinstance(v[0], tuple) else v
                       for v in self.verify]
        return d

    @property
    def checks(self) -> list[Check]:
        """Parsed checks. Raises SpecError on a malformed verify block."""
        return [Check.from_spec(_thaw(spec)) for spec in self.verify]

    def public(self) -> dict[str, Any]:
        """What a candidate may see -- deliberately no solution."""
        return {
            "id": self.id,
            "domain": self.domain,
            "domain_name": self.domain_name,
            "weight": self.weight,
            "title": self.title,
            "task": self.task,
            "hints": list(self.hints),
            "check_count": len(self.verify),
            "has_setup": bool(self.setup),
            "scoreable": self.scoreable,
            "docs": list(self.docs),
        }


def _freeze(spec: Any) -> Any:
    """Make dict specs hashable so Exercise stays frozen/comparable."""
    if isinstance(spec, dict):
        return tuple(sorted(spec.items()))
    return spec


def _thaw(spec: Any) -> Any:
    if isinstance(spec, tuple):
        return dict(spec)
    return spec


# -- loading --

@cache
def _read_docs() -> dict[str, list[str]]:
    if not DOCS_FILE.exists():
        return {}
    with open(DOCS_FILE) as f:
        return yaml.safe_load(f) or {}


def _read_yaml(path: Path) -> list[dict[str, Any]]:
    with open(path) as f:
        data = yaml.safe_load(f)
    return data or []


def load_exercises(domain: str | None = None, ids: Iterable[str] | None = None) -> list[Exercise]:
    exercises: list[Exercise] = []
    for yml in sorted(EXERCISES_DIR.glob("*.yaml")):
        if yml.name == "index.yaml":
            continue
        exercises.extend(Exercise.from_dict(d) for d in _read_yaml(yml))
    docs = _read_docs()
    exercises = [replace(e, docs=tuple(docs[e.id])) if e.id in docs else e for e in exercises]
    if domain:
        exercises = [e for e in exercises if e.domain == domain]
    if ids is not None:
        wanted = set(ids)
        exercises = [e for e in exercises if e.id in wanted]
    return exercises


def by_id() -> dict[str, Exercise]:
    return {e.id: e for e in load_exercises()}


def get_domains() -> list[str]:
    return [y.stem for y in sorted(EXERCISES_DIR.glob("*.yaml")) if y.name != "index.yaml"]


def domain_weights() -> dict[str, int]:
    weights: dict[str, int] = {}
    for e in load_exercises():
        weights.setdefault(e.domain, e.weight)
    return weights


def resolve_domain(name: str | None) -> str | None:
    """Accept a prefix ('config') for a full domain name ('configuration')."""
    if not name:
        return None
    domains = get_domains()
    if name in domains:
        return name
    matches = [d for d in domains if d.startswith(name)]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"unknown domain {name!r}. Known: {', '.join(domains)}")
    raise ValueError(f"ambiguous domain {name!r}: {', '.join(matches)}")


# -- selection --

def select(exercises: list[Exercise], count: int = 10, seed: int | None = None) -> list[Exercise]:
    """Pick `count` exercises, distributed by CKAD domain weight.

    Uses a local RNG so a seeded selection is reproducible without perturbing
    the caller's global random state.
    """
    if count >= len(exercises):
        return exercises[:]
    rng = random.Random(seed)

    by_domain: dict[str, list[Exercise]] = {}
    for ex in exercises:
        by_domain.setdefault(ex.domain, []).append(ex)

    total_weight = sum(exs[0].weight or 1 for exs in by_domain.values())
    selected: list[Exercise] = []
    for dom_exs in sorted(by_domain.values(), key=lambda exs: exs[0].domain):
        w = dom_exs[0].weight or 1
        n = min(max(1, round(count * w / total_weight)), len(dom_exs))
        selected.extend(rng.sample(dom_exs, n))

    if len(selected) > count:
        selected = rng.sample(selected, count)
    elif len(selected) < count:
        chosen = {e.id for e in selected}
        remaining = [e for e in exercises if e.id not in chosen]
        selected.extend(rng.sample(remaining, min(count - len(selected), len(remaining))))

    rng.shuffle(selected)
    return selected[:count]


# -- shell helper (non-namespaced; harness owns namespaced execution) --

def run(cmd: str, timeout: int = 30) -> tuple[str, str, int]:
    try:
        r = subprocess.run(cmd, shell=True, capture_output=True, text=True,
                           timeout=timeout, check=False, stdin=subprocess.DEVNULL, errors="replace")
        return r.stdout.strip(), r.stderr.strip(), r.returncode
    except subprocess.TimeoutExpired:
        return "", f"timeout {timeout}s", -1


# -- fzf pickers --

def has_fzf() -> bool:
    return shutil.which("fzf") is not None


def _fzf(lines: list[str], prompt: str, header: str | None = None) -> str | None:
    if not has_fzf():
        print("fzf not found. Install: brew install fzf", file=sys.stderr)
        return None
    args = ["fzf", "--prompt", prompt, "--reverse", "--height", "40%", "--border"]
    if header:
        args += ["--header", header]
    proc = subprocess.run(args, input="\n".join(lines), capture_output=True, text=True, check=False)
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    return proc.stdout.strip().split()[0]


def fzf_session_picker(sessions: list[dict[str, Any]] | None = None, header: str | None = None) -> str | None:
    from ckad import session as sess
    sessions = sess.list_all() if sessions is None else sessions
    if not sessions:
        print("No sessions.", file=sys.stderr)
        return None
    lines = []
    for s in sessions:
        done, total = session_progress(s)
        lines.append(f"{s['id']:22s} {(s.get('domain') or 'all'):20s} {done}/{total:<6} {s['status']}")
    return _fzf(lines, "sessions> ", header)


def fzf_kill_picker() -> str | None:
    from ckad import session as sess
    active = [s for s in sess.list_all() if s["status"] == "active"]
    if not active:
        print("No active sessions.", file=sys.stderr)
        return None
    return fzf_session_picker(active, header="Select a session (deletes its k8s namespaces)")


def fzf_exercise_picker(session: dict[str, Any]) -> str | None:
    lines = [f"{e['id']:35s} {e['result'] or 'pending'}" for e in session["exercises"]]
    return _fzf(lines, "exercises> ")
