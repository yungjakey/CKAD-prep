"""Mock exam: a timed, weighted, unaided run at the corpus.

Unlike practice, a mock scores the way the exam does. Tasks are drawn in
proportion to the published domain weights, each task carries that weight,
and the result is a weighted percentage against a pass mark -- not a count of
exercises. Solutions and hints are unavailable while the clock runs; you find
out what you got wrong at the end, as you would in the real thing.
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass, field
from typing import Any

from ckad.exercises import Exercise, load_exercises

# CNCF publishes the CKAD as 2 hours and a 66% pass mark.
DEFAULT_DURATION = 120 * 60
DEFAULT_TASKS = 16
PASS_MARK = 66.0

# The current CKAD curriculum, from
# training.linuxfoundation.org/certification/certified-kubernetes-application-developer-ckad/
# The exercise corpus is tagged with the PRE-2021 domains (core_concepts,
# pod_design, ...), which carry different weights and omit Helm, Kustomize and
# CRDs entirely. A mock has to be weighted by the curriculum actually examined.
AREAS = {
    "design_build": ("Application Design and Build", 20),
    "deployment": ("Application Deployment", 20),
    "observability_maintenance": ("Application Observability and Maintenance", 15),
    "environment_config_security": ("Application Environment, Configuration and Security", 25),
    "services_networking": ("Services and Networking", 20),
}

# Most legacy domains map cleanly onto one curriculum area.
LEGACY_AREA = {
    "core_concepts": "design_build",
    "multi_container_pods": "design_build",
    "state_persistence": "design_build",        # "utilize persistent and ephemeral volumes"
    "configuration": "environment_config_security",
    "observability": "observability_maintenance",
    "services_networking": "services_networking",
    "helm": "deployment",                        # "use the Helm package manager"
    "crd": "environment_config_security",        # "resources that extend Kubernetes"
    "pod_design": "design_build",                # split further below
    "kustomize": "deployment",                   # named in the curriculum
}

# pod_design straddles two areas: jobs and labels are design, rollouts are deployment.
DEPLOYMENT_MARKERS = (
    "deployment", "rollout", "rollback", "replicas", "scale", "autoscale", "hpa",
    "revision", "canary", "blue/green", "kustomize",
)


def area_of(exercise: Exercise) -> str:
    """Which curriculum area an exercise belongs to."""
    explicit = getattr(exercise, "area", None)
    if explicit:
        return str(explicit)
    if exercise.domain == "pod_design":
        blob = f"{exercise.task} {' '.join(str(s) for s in exercise.solution)}".lower()
        if any(m in blob for m in DEPLOYMENT_MARKERS):
            return "deployment"
    return LEGACY_AREA.get(exercise.domain, "design_build")


@dataclass
class Task:
    exercise: Exercise
    weight: float                  # share of the total score, in percent
    area: str = "design_build"     # curriculum area it is scored under
    passed: bool | None = None
    credit: float = 0.0            # fraction of the task's marks earned, [0, 1]
    elapsed: float = 0.0
    checks: list[dict[str, Any]] = field(default_factory=list)

    @property
    def earned(self) -> float:
        return self.weight * self.credit

    def to_dict(self) -> dict[str, Any]:
        return {
            "exercise": self.exercise.id,
            "domain": self.exercise.domain,
            "area": self.area,
            "weight": round(self.weight, 2),
            "passed": self.passed,
            "credit": round(self.credit, 3),
            "earned": round(self.earned, 2),
            "elapsed": round(self.elapsed, 1),
        }


def domain_weights(exercises: list[Exercise]) -> dict[str, int]:
    """Legacy per-domain weights, kept for reporting on the old taxonomy."""
    weights: dict[str, int] = {}
    for e in exercises:
        weights.setdefault(e.domain, e.weight)
    return {d: w for d, w in weights.items() if w > 0}


def area_weights() -> dict[str, int]:
    return {key: weight for key, (_, weight) in AREAS.items()}


def compose(
    count: int = DEFAULT_TASKS,
    seed: int | None = None,
    exercises: list[Exercise] | None = None,
) -> list[Task]:
    """Draw `count` scoreable tasks in proportion to exam weight.

    Only scoreable exercises can appear: a mock has to produce a score, and an
    exercise that leaves nothing to inspect cannot contribute one.
    """
    pool = [e for e in (exercises if exercises is not None else load_exercises()) if e.scoreable]
    weights = area_weights()
    if not pool:
        return []

    rng = random.Random(seed)
    by_domain: dict[str, list[Exercise]] = {}
    for e in pool:
        by_domain.setdefault(area_of(e), []).append(e)

    total_weight = sum(weights[d] for d in by_domain)
    # allocate task slots by weight, then fix up rounding
    quota = {d: count * weights[d] / total_weight for d in by_domain}
    slots = {d: min(int(quota[d]), len(by_domain[d])) for d in by_domain}
    remainder = sorted(by_domain, key=lambda d: quota[d] - slots[d], reverse=True)
    i = 0
    while sum(slots.values()) < count and i < len(remainder) * 4:
        d = remainder[i % len(remainder)]
        if slots[d] < len(by_domain[d]):
            slots[d] += 1
        i += 1

    chosen: list[Exercise] = []
    for d, n in slots.items():
        chosen.extend(rng.sample(by_domain[d], n))
    rng.shuffle(chosen)
    chosen = chosen[:count]

    # each task is worth its domain's share, split evenly within the domain
    picked_per_area: dict[str, int] = {}
    for e in chosen:
        picked_per_area[area_of(e)] = picked_per_area.get(area_of(e), 0) + 1
    picked_weight = sum(weights[a] for a in picked_per_area)
    return [
        Task(exercise=e, area=area_of(e),
             weight=100.0 * weights[area_of(e)] / picked_weight / picked_per_area[area_of(e)])
        for e in chosen
    ]


@dataclass
class Result:
    tasks: list[Task]
    duration: float
    elapsed: float
    ran_out_of_time: bool = False

    @property
    def score(self) -> float:
        """Weighted percentage, with credit for partly-correct tasks.

        The exam marks per requirement, so a task that satisfies three of four
        checks is worth three quarters of its weight rather than nothing.
        """
        return round(sum(t.earned for t in self.tasks), 1)

    @property
    def strict_score(self) -> float:
        """What the score would be if every task were all-or-nothing."""
        return round(sum(t.weight for t in self.tasks if t.passed), 1)

    @property
    def passed(self) -> bool:
        return self.score >= PASS_MARK

    @property
    def attempted(self) -> int:
        return sum(1 for t in self.tasks if t.passed is not None)

    def by_domain(self) -> dict[str, dict[str, float]]:
        """Score per curriculum area, named as the curriculum names them."""
        out: dict[str, dict[str, float]] = {}
        for t in self.tasks:
            label = AREAS.get(t.area, (t.area, 0))[0]
            row = out.setdefault(label, {"earned": 0.0, "available": 0.0, "tasks": 0})
            row["available"] += t.weight
            row["tasks"] += 1
            row["earned"] += t.earned
        for row in out.values():
            row["earned"] = round(row["earned"], 1)
            row["available"] = round(row["available"], 1)
        return out

    def to_dict(self) -> dict[str, Any]:
        return {
            "score": self.score,
            "strict_score": self.strict_score,
            "pass_mark": PASS_MARK,
            "passed": self.passed,
            "tasks": len(self.tasks),
            "attempted": self.attempted,
            "elapsed": round(self.elapsed, 1),
            "duration": self.duration,
            "ran_out_of_time": self.ran_out_of_time,
            "by_domain": self.by_domain(),
            "detail": [t.to_dict() for t in self.tasks],
        }


def remaining(started: float, duration: float, overhead: float = 0.0) -> float:
    """Time left on the candidate's clock.

    `overhead` is time the harness spent building fixtures and tearing them
    down. Setting up a deployment rollout can take a minute, and that is not
    the candidate's to pay for, so it does not count against the exam.
    """
    return max(0.0, duration - (time.monotonic() - started - overhead))
